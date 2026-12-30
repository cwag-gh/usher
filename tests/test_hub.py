from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest

from usher import git
from usher.agent import AgentError, Image, PermissionAsk, SessionListener, TurnResult
from usher.cards import Action, CardError, CardState, Kind, Permission, RunState, Status
from usher.config import ProjectConfig, load_config
from usher.db import Store
from usher.hub import (
    EMPTY_REPLY,
    IDLE_COMPACT_AFTER,
    LOST,
    MERGE_RULE,
    MERGED_MARK,
    Allowed,
    Hub,
    HubError,
    is_merge_and_close,
    merged_mark,
    stopped_body,
    task_slug,
)
from usher.tokens import LastCall

from conftest import (
    Clock,
    Handler,
    Paused,
    ScriptedAgent,
    asks,
    card_row,
    commit,
    fake_gh,
    git_out,
    make_origin,
    make_repo,
    project_row,
    raises,
    reports_later,
    run_git,
    starts_agents,
    until,
    waits,
)

pytestmark = pytest.mark.anyio


def restart(
    store: Store, projects: list[ProjectConfig], running_on: Iterable[Path] = ()
) -> tuple[Hub, ScriptedAgent]:
    """A new hub on the same database. `running_on`: the folders whose
    sessions went on meanwhile, as their relays keep them."""
    agent = ScriptedAgent()
    agent.running_on = set(running_on)
    hub = Hub(store, agent, [p.name for p in projects], clock=Clock(2_000_000.0))
    hub.recover()
    return hub, agent


def open_cards(hub: Hub, project: str, kind: Kind | None = None) -> list[int]:
    return [c.id for c in hub.store.open_cards(project) if kind is None or c.kind is kind]


def text_of(path: Path) -> str:
    return path.read_text()


async def test_instruction_starts_a_session_and_raises_a_reply_card(
    hub: Hub, agent: ScriptedAgent
) -> None:
    hub.send("alpha", "  build it  ")
    assert project_row(hub.store, "alpha").state is RunState.WORKING
    await hub.drain()

    card = hub.next_card()
    assert card is not None
    assert (card.project, card.kind, card.body) == ("alpha", Kind.REPLY, "echo: build it")
    p = project_row(hub.store, "alpha")
    assert p.state is RunState.IDLE
    assert p.session_id is not None
    assert p.last_instruction == "build it"
    [sent] = agent.sent
    assert (sent.spec.resume, sent.spec.model, sent.prompt) == (None, "test-model", "build it")


async def test_reply_goes_to_the_same_live_session(hub: Hub, agent: ScriptedAgent) -> None:
    hub.send("alpha", "first")
    await hub.drain()
    card = hub.next_card()
    assert card is not None
    session_id = project_row(hub.store, "alpha").session_id

    hub.act(card.id, Action.REPLY, "second")
    await hub.drain()

    assert len(agent.sessions) == 1
    assert [s.prompt for s in agent.sent] == ["first", "second"]
    assert project_row(hub.store, "alpha").session_id == session_id
    answered = card_row(hub.store, card.id)
    assert (answered.state, answered.answer) == (CardState.ANSWERED, "second")
    nxt = hub.next_card()
    assert nxt is not None
    assert nxt.body == "echo: second"


async def test_two_projects_work_at_once(hub: Hub, agent: ScriptedAgent) -> None:
    release = asyncio.Event()
    agent.then(waits(release)).then(waits(release))
    hub.send("alpha", "a")
    hub.send("beta", "b")
    await until(lambda: len(agent.sent) == 2)
    assert {v.project.name: v.status for v in hub.overview()} == {
        "alpha": Status.WORKING,
        "beta": Status.WORKING,
    }
    release.set()
    await hub.drain()
    assert [c.project for c in hub.queue()] == ["beta", "alpha"]  # beta has the higher weight


async def test_a_message_to_a_working_session_is_held_until_its_turn_ends(
    hub: Hub, agent: ScriptedAgent, store: Store
) -> None:
    """Sent while its turn runs, a message waits in the hub; when the turn
    ends, what waits goes together, oldest first, before a card asks you for
    it. The turn's reply is kept, answered by what was held."""
    release = asyncio.Event()
    agent.then(waits(release))
    shot = Image("image/png", b"png")
    assert hub.send("alpha", "a") is False
    await until(lambda: agent.sent)
    assert hub.send("alpha", "b") is True
    assert hub.send("alpha", "and c", [shot]) is True
    assert [q.text for q in hub.held("alpha")] == ["b", "and c"]
    assert hub.held("beta") == []
    assert [s.prompt for s in agent.sent] == ["a"]
    assert project_row(store, "alpha").last_instruction == "a"  # what the session has

    release.set()
    await hub.drain()
    assert agent.sent[-1].prompt == f"b{MERGE_RULE}and c"
    assert agent.sent[-1].images == (shot,)
    assert hub.held("alpha") == []
    answered = [c for c in store.old_cards() if c.state is CardState.ANSWERED]
    assert [(c.body, c.answer) for c in answered] == [("done: a", f"b{MERGE_RULE}and c [1 image]")]
    assert [c.body for c in hub.queue()] == [f"echo: b{MERGE_RULE}and c"]
    types = [e.type for e in store.events("alpha")]
    assert types.count("message_queued") == 2 and types.count("queued_sent") == 1


async def test_a_held_message_can_be_taken_back(hub: Hub, agent: ScriptedAgent) -> None:
    release = asyncio.Event()
    agent.then(waits(release))
    hub.send("alpha", "a")
    hub.send("alpha", "b")
    [held] = hub.held("alpha")
    assert hub.take_back(held.id).text == "b"
    with pytest.raises(HubError, match="not held any more"):
        hub.take_back(held.id)
    release.set()
    await hub.drain()
    assert [s.prompt for s in agent.sent] == ["a"]  # nothing more went
    [card] = hub.queue()
    assert card.body == "done: a"


async def test_what_is_held_after_a_failed_turn_goes_with_the_next_message(
    hub: Hub, agent: ScriptedAgent
) -> None:
    """A turn that ends in an error leaves what is held where it is, for you
    to see first: it goes with the next message, or by itself on request."""
    release = asyncio.Event()

    async def fails(prompt: str, listener: SessionListener) -> str:
        await release.wait()
        raise AgentError("overloaded")

    agent.then(fails)
    hub.send("alpha", "a")
    await until(lambda: agent.sent)
    hub.send("alpha", "b")
    release.set()
    await hub.drain()
    assert [s.prompt for s in agent.sent] == ["a"]
    assert [q.text for q in hub.held("alpha")] == ["b"]
    hub.send("alpha", "try again")
    await hub.drain()
    assert agent.sent[-1].prompt == f"b{MERGE_RULE}try again"

    with pytest.raises(HubError, match="Nothing is held"):
        hub.send_held("alpha")


async def test_stop_ends_the_turn_with_a_card_and_what_is_held_waits(
    hub: Hub, agent: ScriptedAgent, store: Store
) -> None:
    """Stop, when the work goes the wrong way: the turn ends where it is, a
    card says so with what the agent had said, and the session waits. A
    message held for it is not sent: it waits, until your reply takes it."""
    release = asyncio.Event()
    agent.then(waits(release))
    agent.said_before_stop = "I'll rewrite the parser in Rust first."
    hub.send("alpha", "fix the parser")
    await until(lambda: agent.sent)
    hub.send("alpha", "and the docs")
    assert hub.can_stop("alpha") and not hub.can_stop("beta")

    await hub.stop("alpha")
    await hub.drain()
    [card] = hub.queue()
    assert card.body == (
        "**You stopped this session.**\n\n"
        "Before the stop it had said:\n\n> I'll rewrite the parser in Rust first.\n\n"
        "1 message queued for it waits: it goes with your reply, unless you take it "
        "back on its row on the overview.\n\n"
        "Reply to tell it what to do instead."
    )
    p = project_row(store, "alpha")
    assert p.state is RunState.IDLE and not hub.is_working("alpha")
    assert not hub.can_stop("alpha") and not hub.is_stopping("alpha")
    assert [s.prompt for s in agent.sent] == ["fix the parser"]
    assert [q.text for q in hub.held("alpha")] == ["and the docs"]
    [stop] = [e for e in store.events("alpha") if e.type == "turn_stopped"]
    assert stop.payload == {"by": "you"}
    [ended] = [e for e in store.events("alpha") if e.type == "turn_ended"]
    assert ended.payload["stopped"] is True

    hub.act(card.id, Action.REPLY, "keep it in Python")
    await hub.drain()
    assert agent.sent[-1].prompt == f"and the docs{MERGE_RULE}keep it in Python"
    assert hub.held("alpha") == []


async def test_stop_refuses_a_session_not_at_work(hub: Hub, agent: ScriptedAgent) -> None:
    with pytest.raises(HubError, match="alpha is not working, so there is nothing to stop"):
        await hub.stop("alpha")
    hub.send("alpha", "a")
    await hub.drain()
    with pytest.raises(HubError, match="not working"):
        await hub.stop("alpha")
    assert agent.stops == []
    assert not [e for e in hub.store.events("alpha") if e.type == "turn_stopped"]


async def test_stopping_background_work_brings_its_card_now(
    hub: Hub, agent: ScriptedAgent, store: Store
) -> None:
    """Its turn over, its background agents at work, the project shows what
    it said as progress, with no card. Stopped, the card comes at once, with
    that, from the usher agent if it asked."""
    agent.then(starts_agents("Two reviewers are reading the diff.", asyncio.Event(), "done"))
    hub.send("alpha", "review it")
    await until(lambda: project_row(store, "alpha").progress is not None)
    assert hub.can_stop("alpha")
    await hub.stop("alpha", by="usher")
    [card] = hub.queue()
    assert card.body.startswith(
        "**The usher agent stopped this session.**\n\n"
        "Before the stop it had said:\n\n> Two reviewers are reading the diff."
    )
    p = project_row(store, "alpha")
    assert (p.state, p.progress) == (RunState.IDLE, None)


async def test_a_session_that_cannot_be_stopped_says_why(hub: Hub, agent: ScriptedAgent) -> None:
    agent.then(waits(asyncio.Event()))
    hub.send("alpha", "a")
    await until(lambda: agent.sent)
    agent.stoppable = False  # its session went away meanwhile
    with pytest.raises(HubError, match="not running here"):
        await hub.stop("alpha")
    assert hub.is_working("alpha") and not hub.is_stopping("alpha")


def test_a_stopped_card_says_who_and_what_waits() -> None:
    assert stopped_body("", None, closing=True, held=2) == (
        "**This session was stopped.**\n\n"
        '"Merge and close" was stopped with it, so the task is kept.\n\n'
        "2 messages queued for it wait: they go with your reply, unless you take them "
        "back on its row on the overview.\n\n"
        "Reply to tell it what to do instead."
    )


def compacting(
    store: Store, agent: ScriptedAgent, projects: list[ProjectConfig], call: LastCall
) -> Hub:
    """A hub that compacts idle sessions, whose sessions' latest call is
    `call`, as their transcripts would say."""
    names = [p.name for p in projects]
    h = Hub(store, agent, names, clock=Clock(), idle_compaction=True, last_call=lambda _: call)
    h.recover()
    return h


# A long conversation whose cache is an hour old less ten minutes: due now.
LONG = LastCall(1_000_000.0 - IDLE_COMPACT_AFTER, 900_000, True)


def compactions(store: Store, project: str) -> list[dict[str, object]]:
    return [e.payload for e in store.events(project) if e.type == "session_compacted"]


async def test_an_idle_session_with_a_long_conversation_is_compacted(
    store: Store, agent: ScriptedAgent, projects: list[ProjectConfig]
) -> None:
    """Before its cache expires, as Claude Code does in a terminal. Its card
    stays as it was, and nothing about it shows as work."""
    hub = compacting(store, agent, projects, LONG)
    hub.send("alpha", "go")
    await hub.drain()
    await until(lambda: compactions(store, "alpha"))
    assert agent.compactions == [projects[0].path]
    assert compactions(store, "alpha") == [{"before": 900_000, "after": 40_000, "failed": False}]
    assert [c.body for c in hub.queue()] == ["echo: go"]
    assert project_row(store, "alpha").state is RunState.IDLE
    assert not hub.is_working("alpha")
    await hub.shutdown()


@pytest.mark.parametrize(
    "call",
    [
        LastCall(LONG.at, 150_000, True),  # short enough
        LastCall(LONG.at, 900_000, False),  # its cache lasts 5 minutes: gone already
        LastCall(1_000_000.0 - 3600, 900_000, True),  # its hour is up
    ],
)
async def test_a_session_is_not_compacted_when_it_would_not_help(
    store: Store, agent: ScriptedAgent, projects: list[ProjectConfig], call: LastCall
) -> None:
    hub = compacting(store, agent, projects, call)
    hub.send("alpha", "go")
    await hub.drain()
    await asyncio.sleep(0.05)
    assert agent.compactions == []
    await hub.shutdown()


async def test_no_compaction_when_it_is_off(hub: Hub, agent: ScriptedAgent) -> None:
    hub.send("alpha", "go")
    await hub.drain()
    await asyncio.sleep(0.05)
    assert agent.compactions == []


async def test_a_message_sent_while_it_compacts_waits_for_the_end(
    store: Store, agent: ScriptedAgent, projects: list[ProjectConfig]
) -> None:
    """A reply to its card is held, as while a turn runs, and goes when
    the compaction is done."""
    agent.compact_gate = asyncio.Event()
    hub = compacting(store, agent, projects, LONG)
    hub.send("alpha", "go")
    await hub.drain()
    await until(lambda: agent.compactions)
    assert hub.is_working("alpha")
    [view] = [v for v in hub.overview() if v.project.name == "alpha"]
    assert view.busy and view.doing.startswith("compacting its conversation")
    [card] = hub.queue()
    hub.act(card.id, Action.REPLY, "next step")
    assert [q.text for q in hub.held("alpha")] == ["next step"]
    agent.compact_gate.set()
    await until(lambda: len(agent.sent) == 2)
    assert agent.sent[-1].prompt == "next step"
    await hub.shutdown()


async def test_a_session_out_of_date_as_it_compacts_starts_again_after(
    store: Store, agent: ScriptedAgent, projects: list[ProjectConfig]
) -> None:
    """Not at its next turn's end: the session is at rest again once the
    compaction is done."""
    agent.compact_gate = asyncio.Event()
    hub = compacting(store, agent, projects, LONG)
    hub.send("alpha", "go")
    await hub.drain()
    await until(lambda: agent.compactions)
    agent.old_prompt = {projects[0].path}  # as a new model set for it would be
    await asyncio.sleep(0.01)
    assert agent.restarted == []  # it would cut the compaction short
    agent.compact_gate.set()
    await until(lambda: agent.restarted)
    assert agent.restarted == [(projects[0].path, "Usher's prompt")]
    await hub.shutdown()


async def test_a_new_message_stops_the_wait_to_compact(
    store: Store, agent: ScriptedAgent, projects: list[ProjectConfig]
) -> None:
    """Set for 50 minutes after its last call; a message before then is
    activity, and the next turn's end sets it again."""
    hub = compacting(store, agent, projects, LastCall(1_000_000.0, 900_000, True))
    hub.send("alpha", "go")
    await hub.drain()
    timers = hub._idle_timers  # pyright: ignore[reportPrivateUsage]
    await until(lambda: "alpha" in timers)
    hub.send("alpha", "more")
    assert "alpha" not in timers
    await hub.drain()
    await until(lambda: "alpha" in timers)
    await hub.shutdown()
    assert timers == {}
    assert agent.compactions == []


async def test_merge_and_close_is_not_held(hub: Hub, agent: ScriptedAgent) -> None:
    release = asyncio.Event()
    agent.then(waits(release))
    hub.send("alpha", "a")
    with pytest.raises(HubError, match="when its turn ends"):
        hub.send("alpha", "merge and close")
    release.set()
    await hub.drain()


def restarts(store: Store, project: str) -> list[dict[str, object]]:
    return [e.payload for e in store.events(project) if e.type == "session_restarted"]


async def test_a_session_on_an_old_prompt_starts_again_when_its_turn_ends(
    hub: Hub, agent: ScriptedAgent, store: Store, projects: list[ProjectConfig]
) -> None:
    """Its `claude` started before Usher's prompt changed: once its turn is
    over, it starts again, resuming its conversation, so the next message
    meets the current prompt. Its card stays as it was, and the event says
    why."""
    alpha = projects[0].path
    agent.old_prompt = {alpha}
    hub.send("alpha", "go")
    await hub.drain()
    await until(lambda: agent.refreshes)
    assert agent.refreshes == [alpha]
    assert restarts(store, "alpha") == [{"why": "Usher's prompt"}]
    assert [c.body for c in hub.queue()] == ["echo: go"]
    assert project_row(store, "alpha").state is RunState.IDLE

    hub.send("alpha", "again")  # its prompt is the current one now
    await hub.drain()
    await asyncio.sleep(0.01)
    assert agent.refreshes == [alpha]
    assert len(restarts(store, "alpha")) == 1
    await hub.shutdown()


async def test_a_session_on_another_model_starts_again_as_it_is_taken_up(
    store: Store, agent: ScriptedAgent, projects: list[ProjectConfig]
) -> None:
    """The case of 2026-12-23: usher.toml set a repo's model to "opus" and the
    hub started again, but the repo's session stayed on the model its relay's
    `claude` was started with. Taken up at rest, it starts again on its
    project's model now, by the same check as for an old prompt; a task that
    had the repo's model follows it."""
    hub = Hub(store, agent, [p.name for p in projects], clock=Clock())
    hub.recover()
    hub.send("alpha", "go")
    await hub.drain()
    await hub.shutdown()

    alpha = projects[0].path
    moved = [replace(projects[0], model="opus"), projects[1]]
    store.sync_projects(moved)  # as the next hub reads usher.toml
    hub2, agent2 = restart(store, moved, running_on=[alpha])
    agent2.spawned_on = {alpha: "test-model"}  # what its relay's `claude` was started on
    await hub2.reattach()
    await until(lambda: agent2.restarted)
    assert agent2.restarted == [(alpha, "the model")]
    session = next(s for s in agent2.sessions if s.spec.cwd == alpha)
    assert session.spec.model == "opus"
    assert restarts(store, "alpha") == [{"why": "the model"}]
    await hub2.shutdown()


async def test_the_user_restarts_a_session_only_while_it_is_idle(
    hub: Hub, agent: ScriptedAgent, store: Store, projects: list[ProjectConfig]
) -> None:
    """ "restart" on a row: a fresh `claude`, resuming the conversation, with
    nothing out of date. Refused with no `claude` running, and while
    anything is under way."""
    with pytest.raises(HubError, match="has no claude running"):
        await hub.restart("alpha")
    gate = asyncio.Event()
    agent.then(waits(gate))
    hub.send("alpha", "go")
    await until(lambda: agent.sent)
    with pytest.raises(HubError, match="is not idle"):
        await hub.restart("alpha")
    gate.set()
    await hub.drain()
    said = await hub.restart("alpha")
    assert said == "Restarting alpha: its conversation goes on in a new claude, on test-model."
    assert agent.restarted == [(projects[0].path, "asked")]
    assert restarts(store, "alpha") == [{"why": "asked", "by": "you"}]
    await hub.shutdown()


async def test_a_model_is_set_for_a_repo_and_its_tasks_or_for_a_task_alone(
    hub: Hub, agent: ScriptedAgent, store: Store, projects: list[ProjectConfig], config_path: Path
) -> None:
    """As the usher agent sets it when asked: a repo's in usher.toml, with its
    tasks on its old model following it, and its running session started
    again on it at rest; a task's for itself; and a task may start on one."""
    make_repo(hub.project("alpha").path)
    hub.send("alpha", "go")
    await hub.drain()
    task = await hub.start_task("alpha", "fix the login bug")
    own = await hub.start_task("alpha", "try the new model", model="fable")
    await hub.drain()
    assert (hub.project(task).model, hub.project(own).model) == ("test-model", "fable")

    said = hub.set_model("alpha", "sonnet")
    assert said.startswith("alpha is on sonnet now (in usher.toml), and its tasks on test-model")
    assert 'name = "alpha"\nmodel = "sonnet"\n' in text_of(config_path)
    assert [hub.project(n).model for n in ("alpha", task, own)] == ["sonnet", "sonnet", "fable"]
    await until(lambda: len(agent.restarted) == 2)
    assert sorted(why for _, why in agent.restarted) == ["the model", "the model"]
    assert [e.payload for e in store.events_of("model_set")] == [
        {"model": "sonnet", "was": "test-model"}
    ]
    assert hub.set_model("alpha", "sonnet") == "alpha is on sonnet already."
    hub.set_model(task, "opus")  # the task alone, not usher.toml
    assert hub.project(task).model == "opus" and "opus" not in text_of(config_path)
    with pytest.raises(HubError, match="is not a model"):
        hub.set_model("alpha", "a model, please")
    await hub.shutdown()


async def test_a_session_started_again_for_a_new_prompt_is_still_compacted(
    store: Store, agent: ScriptedAgent, projects: list[ProjectConfig]
) -> None:
    """The CLI sends the conversation's recorded system prompt after the
    restart, so its cache is still warm; and the compaction is what records
    the new prompt (docs/sdk-notes.md, Step 2 note 22)."""
    hub = compacting(store, agent, projects, LONG)
    agent.old_prompt = {projects[0].path}
    hub.send("alpha", "go")
    await hub.drain()
    await until(lambda: agent.refreshes and agent.compactions)
    await hub.shutdown()


async def test_a_session_on_an_old_prompt_waits_for_its_work_to_end(
    hub: Hub, agent: ScriptedAgent, store: Store, projects: list[ProjectConfig]
) -> None:
    """Not while its background work runs, nor before what was held for it
    has gone and been answered."""
    alpha = projects[0].path
    agent.old_prompt = {alpha}
    release = asyncio.Event()
    agent.then(starts_agents("Started a reviewer.", release, "Reviewed."))
    hub.send("alpha", "review it")
    await hub.drain()
    await asyncio.sleep(0.01)
    assert agent.refreshes == []  # paused: its reviewer is at work

    release.set()
    await until(lambda: agent.refreshes)  # its work over, with its card
    assert hub.next_card() is not None

    agent.old_prompt = {alpha}  # as if the prompt changed again
    replied = asyncio.Event()
    agent.then(waits(replied))
    hub.send("alpha", "fix both")
    assert hub.send("alpha", "and add a test")  # held while it works
    replied.set()
    await hub.drain()
    await until(lambda: len(agent.refreshes) == 2)
    assert [s.prompt for s in agent.sent] == ["review it", "fix both", "and add a test"]
    types = [e.type for e in store.events("alpha")]
    last_turn = len(types) - 1 - types[::-1].index("turn_ended")
    last_restart = len(types) - 1 - types[::-1].index("session_restarted")
    assert last_restart > last_turn  # not before the held message was answered
    await hub.shutdown()


async def test_a_message_sent_as_an_old_prompt_is_found_goes_first(
    hub: Hub, agent: ScriptedAgent, projects: list[ProjectConfig]
) -> None:
    """Sent while the session is being looked at: it is not cut short, and
    the session starts again only once that turn is over."""
    alpha = projects[0].path
    agent.old_prompt = {alpha}
    agent.refresh_gate = asyncio.Event()
    hub.send("alpha", "go")
    await hub.drain()
    release = asyncio.Event()
    agent.then(waits(release))
    hub.send("alpha", "next")
    await until(lambda: len(agent.sent) == 2)
    agent.refresh_gate.set()
    await asyncio.sleep(0.01)
    assert agent.refreshes == []  # a turn of yours is under way
    release.set()
    await hub.drain()
    await until(lambda: agent.refreshes)
    assert [c.body for c in hub.queue()] == ["done: next"]
    await hub.shutdown()


async def test_sessions_kept_through_an_update_start_again_with_the_new_prompt(
    hub: Hub, agent: ScriptedAgent, store: Store, projects: list[ProjectConfig]
) -> None:
    """An update swaps the hub while sessions run on in their relays, each
    with the prompt its `claude` started with. One at rest starts again as
    it is taken up; one at work, once its turn ends."""
    hub.send("alpha", "go")
    await hub.drain()
    agent.then(waits(asyncio.Event()))
    hub.send("beta", "build it")
    await until(lambda: len(agent.sent) == 2)
    await hub.shutdown()

    alpha, beta = (p.path for p in projects)
    hub2, agent2 = restart(store, projects, running_on=[alpha, beta])
    agent2.old_prompt = {alpha, beta}
    await hub2.reattach()
    await until(lambda: agent2.refreshes)
    await asyncio.sleep(0.01)
    assert agent2.refreshes == [alpha]  # beta's turn runs on

    session = next(s for s in agent2.sessions if s.spec.cwd == beta)
    await session.listener.turn_ended(TurnResult(session.session_id, "Built.", False))
    await until(lambda: len(agent2.refreshes) == 2)
    assert agent2.refreshes == [alpha, beta]
    await hub2.shutdown()


async def test_held_messages_outlast_a_restart(
    hub: Hub, agent: ScriptedAgent, store: Store, projects: list[ProjectConfig]
) -> None:
    """Held in the database: a session whose turn ran on through a restart
    gets them when it ends."""
    agent.then(waits(asyncio.Event()))
    hub.send("alpha", "a")
    await until(lambda: agent.sent)
    hub.send("alpha", "b")
    await hub.shutdown()

    hub2, agent2 = restart(store, projects, running_on=[projects[0].path])
    await hub2.reattach()
    assert [q.text for q in hub2.held("alpha")] == ["b"]
    [session] = agent2.sessions
    await session.listener.turn_ended(TurnResult(session.session_id, "done: a", False))
    await hub2.drain()
    assert [s.prompt for s in agent2.sent] == ["b"]
    assert hub2.held("alpha") == []


async def test_a_working_row_says_what_its_session_is_doing(hub: Hub, agent: ScriptedAgent) -> None:
    """The tool call a session started last shows on its row while the turn
    runs, and goes when it ends."""
    release = asyncio.Event()

    async def runs_tests(prompt: str, listener: SessionListener) -> str:
        await listener.activity("Read: hub.py")
        await listener.activity("")  # its text, or a tool's result: still the same call
        await listener.activity("Bash: Run the test suite")
        await release.wait()
        return "done"

    agent.then(runs_tests)
    hub.send("alpha", "test it")
    rows = lambda: {v.project.name: v for v in hub.overview()}  # noqa: E731
    await until(lambda: rows()["alpha"].doing == "Bash: Run the test suite")
    assert rows()["beta"].doing == ""
    release.set()
    await hub.drain()
    assert rows()["alpha"].doing == ""
    assert rows()["alpha"].status is Status.WAITING


async def test_empty_instruction_and_unknown_project_are_refused(hub: Hub) -> None:
    with pytest.raises(HubError, match="Write an instruction"):
        hub.send("alpha", "   ")
    with pytest.raises(HubError, match="no project"):
        hub.send("nope", "hi")


async def test_instruction_from_overview_answers_the_open_reply_card(hub: Hub) -> None:
    hub.send("alpha", "first")
    await hub.drain()
    [old] = open_cards(hub, "alpha")
    hub.send("alpha", "something else")
    card = card_row(hub.store, old)
    assert (card.state, card.answer) == (CardState.ANSWERED, "something else")
    await hub.drain()
    assert len(open_cards(hub, "alpha")) == 1


async def test_skip_sends_the_card_to_the_back(hub: Hub) -> None:
    hub.send("alpha", "a")
    hub.send("beta", "b")
    await hub.drain()
    first = hub.next_card()
    assert first is not None
    assert first.project == "beta"
    hub.act(first.id, Action.SKIP)
    assert [c.project for c in hub.queue()] == ["alpha", "beta"]


async def test_close_removes_the_card_without_a_turn(hub: Hub, agent: ScriptedAgent) -> None:
    hub.send("alpha", "a")
    await hub.drain()
    [card_id] = open_cards(hub, "alpha")
    hub.act(card_id, Action.CLOSE)
    assert hub.next_card() is None
    assert len(agent.sent) == 1
    with pytest.raises(CardError):
        hub.act(card_id, Action.REPLY, "too late")


async def test_closing_the_last_card_clears_the_projects_row(
    hub: Hub, agent: ScriptedAgent
) -> None:
    hub.send("alpha", "fix the login bug")
    await hub.drain()
    before = project_row(hub.store, "alpha")
    assert before.title == "Titled: fix the login bug"
    [card_id] = open_cards(hub, "alpha")
    hub.act(card_id, Action.CLOSE)

    p = project_row(hub.store, "alpha")
    assert (p.title, p.last_instruction, p.progress) == (None, None, None)
    assert p.session_id == before.session_id  # the conversation is kept
    assert hub.store.events("alpha")[-1].payload == {"title": "Titled: fix the login bug"}
    [row] = [r for r in hub.overview() if r.project.name == "alpha"]
    assert (row.status, row.waiting) == (Status.IDLE, 0)

    # The next message goes to the same session, and its title comes from it alone.
    hub.send("alpha", "add CSV export")
    await hub.drain()
    assert len(agent.sessions) == 1
    assert project_row(hub.store, "alpha").session_id == before.session_id
    assert agent.title_requests[-1] == (["add CSV export"], None)
    assert project_row(hub.store, "alpha").title == "Titled: add CSV export"


async def test_overview_rows_say_when_their_work_started_and_where_their_cards_wait(
    hub: Hub,
) -> None:
    def sent_at(project: str) -> list[float]:
        return [e.at for e in hub.store.events(project) if e.type == "instruction_sent"]

    hub.send("alpha", "first")
    await hub.drain()
    hub.send("beta", "second")
    await hub.drain()
    rows = {r.project.name: r for r in hub.overview()}
    [alpha_card] = hub.store.open_cards("alpha")
    assert rows["alpha"].started_at == sent_at("alpha")[0]
    assert rows["alpha"].oldest_at == alpha_card.created_at
    assert not rows["alpha"].asks
    # beta weighs more, so its card comes first.
    assert (rows["beta"].place, rows["alpha"].place) == (0, 1)

    # A permission card says so; one set aside with "not now" leaves the queue.
    perm = hub.store.add_card("alpha", Kind.PERMISSION, json.dumps({"tool_name": "Bash"}), 5e6)
    assert next(r for r in hub.overview() if r.project.name == "alpha").asks
    hub.snooze(perm, 60)
    hub.snooze(alpha_card.id, 60)
    alpha = next(r for r in hub.overview() if r.project.name == "alpha")
    assert (alpha.asks, alpha.oldest_at, alpha.place) == (False, None, None)

    # A second message keeps the start; closing the last card ends the work,
    # and the next message starts it again.
    hub.send("beta", "more")
    await hub.drain()
    assert (
        next(r for r in hub.overview() if r.project.name == "beta").started_at == sent_at("beta")[0]
    )
    [beta_card] = open_cards(hub, "beta")
    hub.act(beta_card, Action.CLOSE)
    assert next(r for r in hub.overview() if r.project.name == "beta").started_at is None
    hub.send("beta", "again")
    await hub.drain()
    assert (
        next(r for r in hub.overview() if r.project.name == "beta").started_at
        == sent_at("beta")[-1]
    )

    # A task's work started when the task did.
    make_repo(hub.project("alpha").path)
    name = await hub.start_task("alpha", "fix the login bug")
    await hub.drain()
    [started] = [e.at for e in hub.store.events(name) if e.type == "task_started"]
    assert next(r for r in hub.overview() if r.project.name == name).started_at == started


async def test_closing_a_tasks_last_card_finishes_it_once_its_work_is_merged(
    hub: Hub,
) -> None:
    repo = make_repo(hub.project("alpha").path)
    name = await hub.start_task("alpha", "fix the login bug")
    await hub.drain()
    task = project_row(hub.store, name)
    (task.path / "fix.txt").write_text("fixed\n")
    run_git(task.path, "add", ".")
    run_git(task.path, "commit", "-qm", "fix")

    # Not merged yet: the row leaves the overview, the worktree and branch stay.
    [card_id] = open_cards(hub, name)
    hub.act(card_id, Action.CLOSE)
    await hub.drain()
    rows = {r.project.name: r.show for r in hub.overview()}
    assert name not in rows  # its cards are among the old ones now
    assert rows["alpha"] == "compact"  # the repo stays, to send it work
    assert task.path.exists() and name in hub.names
    assert hub.store.events(name)[-1].payload == {
        "reason": "fix-login-bug is not merged into main yet."
    }

    # Merged: closing its next card removes the worktree and the branch.
    run_git(repo, "merge", "-q", "fix-login-bug")
    hub.send(name, "anything else?")
    await hub.drain()
    [card_id] = open_cards(hub, name)
    hub.act(card_id, Action.CLOSE)
    await hub.drain()
    assert not task.path.exists()
    assert name not in hub.names
    assert not await git.branch_exists(repo, "fix-login-bug")
    assert (repo / "fix.txt").read_text() == "fixed\n"  # the work is on main


def shown(hub: Hub) -> dict[str, str]:
    """How the overview page shows each project: "row" or "compact"."""
    return {v.project.name: v.show for v in hub.overview()}


async def test_a_repos_own_row_stays_beside_its_tasks_rows(hub: Hub, agent: ScriptedAgent) -> None:
    """As usher's: the repo's own session idle, its work done in tasks. Its
    row stays on the overview, compact, while a task works or has a card:
    its box is the way to start work in the repo's own folder."""
    make_repo(hub.project("alpha").path)
    assert shown(hub) == {"alpha": "compact", "beta": "compact"}

    release = asyncio.Event()
    agent.then(waits(release))
    name = await hub.start_task("alpha", "fix the login bug")
    await until(lambda: len(agent.sent) == 1)
    assert shown(hub) == {"alpha": "compact", "beta": "compact", name: "row"}
    release.set()
    await hub.drain()
    assert shown(hub) == {"alpha": "compact", "beta": "compact", name: "row"}  # its card

    # Its work closed: the repo's own row, as it was.
    [card] = open_cards(hub, name)
    hub.act(card, Action.CLOSE)
    await hub.drain()
    assert shown(hub) == {"alpha": "compact", "beta": "compact"}


async def test_a_repos_own_row_shows_in_full_while_its_session_works_or_has_a_card(
    hub: Hub, agent: ScriptedAgent
) -> None:
    """As webapp's: the work done in the repo's own session. Its row is in
    full while the session works, has failed, is paused or has a card, set
    aside or not, alongside its tasks' rows; idle with nothing, it is compact,
    tasks or not."""
    release = asyncio.Event()
    agent.then(waits(release))
    hub.send("alpha", "route the alarm sounds through timers")
    await until(lambda: len(agent.sent) == 1)
    assert shown(hub)["alpha"] == "row"  # working
    release.set()
    await hub.drain()
    [card] = open_cards(hub, "alpha")
    assert shown(hub)["alpha"] == "row"  # its card waits
    hub.snooze(card, 60)
    assert shown(hub)["alpha"] == "row"  # set aside, but still its card
    hub.act(card, Action.CLOSE)
    assert shown(hub)["alpha"] == "compact"
    hub.store.set_state("alpha", RunState.ERROR)
    assert shown(hub)["alpha"] == "row"
    hub.store.set_state("alpha", RunState.IDLE)
    hub.store.set_progress("alpha", "Reviewers are running.")  # paused
    assert shown(hub)["alpha"] == "row"
    hub.store.set_progress("alpha", None)

    # A task with a card beside the repo's own card: both rows.
    make_repo(hub.project("alpha").path)
    hub.send("alpha", "and the logs")
    await hub.drain()
    name = await hub.start_task("alpha", "review issue 411")
    await hub.drain()
    assert shown(hub) == {"alpha": "row", "beta": "compact", name: "row"}
    # The repo's card closed: one line, beside its task's row.
    [card] = open_cards(hub, "alpha")
    hub.act(card, Action.CLOSE)
    assert shown(hub) == {"alpha": "compact", "beta": "compact", name: "row"}


def merge_on_github(origin: Path, branch: str, squash: bool = False) -> None:
    """Merge `branch` into main as GitHub does for a pull request, with a merge
    commit or squashed, in a clone of its own: nothing is pulled here."""
    clone = origin.parent / "github"
    run_git(origin.parent, "clone", "-q", str(origin), str(clone))
    if squash:
        run_git(clone, "merge", "-q", "--squash", f"origin/{branch}")
        run_git(clone, "commit", "-qm", "Fix the login bug (#7)")
    else:
        run_git(clone, "merge", "-q", "--no-ff", "-m", "Merge pull request #7", f"origin/{branch}")
    run_git(clone, "push", "-q", "origin", "main")


def finished_as(hub: Hub, name: str) -> list[dict[str, object]]:
    return [e.payload for e in hub.store.events(name) if e.type == "task_finished"]


async def test_closing_a_task_merged_on_github_finishes_it(hub: Hub) -> None:
    """Its pull request merged with a merge commit and main not pulled here:
    a fetch finds the work in origin/main."""
    repo = make_repo(hub.project("alpha").path)
    origin = make_origin(repo)
    name = await hub.start_task("alpha", "fix the login bug")
    await hub.drain()
    task = project_row(hub.store, name)
    commit(task.path, "fix.txt", "fixed\n")
    run_git(task.path, "push", "-q", "-u", "origin", "fix-login-bug")
    merge_on_github(origin, "fix-login-bug")

    [card_id] = open_cards(hub, name)
    hub.act(card_id, Action.CLOSE)
    await hub.drain()
    assert not task.path.exists()
    assert not await git.branch_exists(repo, "fix-login-bug")
    assert finished_as(hub, name) == [{"branch": "fix-login-bug", "merged": "origin/main"}]
    assert not (repo / "fix.txt").exists()  # main here is as it was: pulling is yours


async def test_closing_a_task_whose_pull_request_was_squashed_finishes_it(
    hub: Hub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = fake_gh(tmp_path / "gh", monkeypatch)
    repo = make_repo(hub.project("alpha").path)
    origin = make_origin(repo)
    name = await hub.start_task("alpha", "fix the login bug")
    await hub.drain()
    task = project_row(hub.store, name)
    commit(task.path, "fix.txt", "fixed\n")
    run_git(task.path, "push", "-q", "-u", "origin", "fix-login-bug")
    head = git_out(task.path, "rev-parse", "HEAD")

    def github_says(state: str) -> None:
        pr = {"number": 7, "title": "Fix", "url": "https://x/7", "state": state, "headRefOid": head}
        (gh / "gh-pr.json").write_text(json.dumps(pr))

    async def close_its_card() -> None:
        if not open_cards(hub, name):
            hub.send(name, "anything else?")
            await hub.drain()
        [card_id] = open_cards(hub, name)
        hub.act(card_id, Action.CLOSE)
        await hub.drain()

    def kept_because() -> object:
        return [e.payload for e in hub.store.events(name) if e.type == "task_kept"][-1]["reason"]

    # Open on GitHub: kept.
    github_says("OPEN")
    await close_its_card()
    assert task.path.exists()
    assert kept_because() == "fix-login-bug is not merged into main yet."

    # Squashed into main: its commits are not main's, but every one of them
    # was in the merged pull request. Not with one made here since: kept.
    merge_on_github(origin, "fix-login-bug", squash=True)
    github_says("MERGED")
    commit(task.path, "later.txt", "not in the pull request\n")
    await close_its_card()
    assert task.path.exists()
    assert kept_because() == "fix-login-bug is not merged into main yet."

    run_git(task.path, "reset", "-q", "--hard", "HEAD~1")
    await close_its_card()
    assert not task.path.exists()
    assert not await git.branch_exists(repo, "fix-login-bug")
    assert finished_as(hub, name) == [{"branch": "fix-login-bug", "merged": "pull request #7"}]


async def test_rows_closed_before_closing_cleared_them_are_cleared_at_start(hub: Hub) -> None:
    hub.send("alpha", "fix the login bug")
    hub.send("beta", "add CSV export")
    await hub.drain()
    [alpha_card] = open_cards(hub, "alpha")
    # As an older hub left it: the card closed, the row not cleared.
    hub.store.finish_card(alpha_card, CardState.CLOSED, None, 1.0)
    hub.clear_closed_work()
    assert project_row(hub.store, "alpha").last_instruction is None
    assert project_row(hub.store, "beta").last_instruction == "add CSV export"  # still open


async def test_closing_an_error_card_clears_the_error(hub: Hub) -> None:
    hub._turn_ended("alpha", TurnResult(None, "API error", True, answered=False))  # pyright: ignore[reportPrivateUsage]
    assert project_row(hub.store, "alpha").state is RunState.ERROR
    [card_id] = open_cards(hub, "alpha")
    hub.act(card_id, Action.CLOSE)
    assert project_row(hub.store, "alpha").state is RunState.IDLE


async def test_closing_a_card_clears_nothing_while_work_goes_on(
    hub: Hub, agent: ScriptedAgent
) -> None:
    # A background agent's permission request still waits.
    hub.send("alpha", "review it")
    await hub.drain()
    request = asyncio.ensure_future(
        hub._ask_permission("alpha", PermissionAsk("Bash", {"command": "git push"}, ()))  # pyright: ignore[reportPrivateUsage]
    )
    await until(lambda: open_cards(hub, "alpha", Kind.PERMISSION))
    [reply] = open_cards(hub, "alpha", Kind.REPLY)
    hub.act(reply, Action.CLOSE)
    assert project_row(hub.store, "alpha").last_instruction == "review it"
    request.cancel()

    # The answer to a question asked while background work runs.
    hub._turn_ended(  # pyright: ignore[reportPrivateUsage]
        "beta", TurnResult(None, "Reviewers running.", False, answered=False, running=("a",))
    )

    async def halfway(prompt: str, listener: SessionListener) -> Paused:
        return Paused("Halfway through the review.", ("a",))

    agent.then(halfway)
    hub.send("beta", "how is it going?")
    await hub.drain()
    [card_id] = open_cards(hub, "beta")
    hub.act(card_id, Action.CLOSE)
    p = project_row(hub.store, "beta")
    assert (p.state, p.last_instruction) == (RunState.WORKING, "how is it going?")


async def test_a_title_written_after_the_close_is_dropped(hub: Hub, agent: ScriptedAgent) -> None:
    gate = agent.title_gate = asyncio.Event()
    hub.send("alpha", "fix the login bug")
    await until(lambda: agent.title_requests and open_cards(hub, "alpha"))
    [card_id] = open_cards(hub, "alpha")
    hub.act(card_id, Action.CLOSE)
    gate.set()
    await hub.drain()
    assert project_row(hub.store, "alpha").title is None


async def test_not_now_sets_a_card_aside_for_a_while(hub: Hub, store: Store) -> None:
    hub.send("alpha", "a")
    hub.send("beta", "b")
    await hub.drain()
    beta, alpha = [c.id for c in hub.queue()]  # beta outweighs alpha
    hub.act(beta, Action.SKIP)
    hub.snooze(beta, 60)  # skipped, then set aside: it comes back in its place
    assert [c.id for c in hub.queue()] == [alpha]
    assert [c.id for c in hub.parked()] == [beta]
    rows = {r.project.name: r for r in hub.overview()}
    assert (rows["beta"].waiting, rows["beta"].parked, rows["beta"].status) == (0, 1, Status.IDLE)
    cast(Clock, hub.clock).now += 3600
    assert [c.id for c in hub.queue()] == [beta, alpha]
    with pytest.raises(HubError, match="above 0"):
        hub.snooze(beta, 0)


async def test_a_card_set_aside_or_skipped_can_be_brought_back_now(hub: Hub, store: Store) -> None:
    def aside() -> list[tuple[int, str, float | None, int]]:
        return [(a.card.id, a.why, a.back_at, a.ahead) for a in hub.aside()]

    def brought_back() -> list[str]:
        return [e.type for e in store.events() if e.type in ("card_unsnoozed", "card_unskipped")]

    hub.send("alpha", "a")
    hub.send("beta", "b")
    await hub.drain()
    beta, alpha = [c.id for c in hub.queue()]  # beta outweighs alpha
    assert aside() == []

    # Skipped, beta comes up after alpha; brought back, it is first again.
    hub.act(beta, Action.SKIP)
    assert [c.id for c in hub.queue()] == [alpha, beta]
    assert aside() == [(beta, "skipped", None, 1)]
    [row] = [r for r in hub.overview() if r.project.name == "beta"]
    assert [a.card.id for a in row.aside] == [beta]
    hub.bring_back(beta)
    assert [c.id for c in hub.queue()] == [beta, alpha]
    assert card_row(store, beta).skipped_at is None
    assert (aside(), brought_back()) == ([], ["card_unskipped"])

    # A skipped card that would come up no sooner if brought back is not out
    # of its place: alpha comes after beta, skipped or not.
    hub.act(alpha, Action.SKIP)
    assert aside() == []
    hub.bring_back(alpha)  # no longer skipped, and where it was
    assert [c.id for c in hub.queue()] == [beta, alpha]
    assert card_row(store, alpha).skipped_at is None
    hub.bring_back(alpha)  # neither skipped nor set aside: nothing to do
    assert brought_back() == ["card_unskipped", "card_unskipped"]

    # Set aside with "not now", it is back at its time, or now when brought back.
    hub.snooze(beta, 60)
    [until] = [c.snoozed_until for c in hub.parked()]
    assert aside() == [(beta, "not now", until, 0)]
    hub.bring_back(beta)
    assert (hub.parked(), [c.id for c in hub.queue()]) == ([], [beta, alpha])
    assert brought_back()[-1] == "card_unsnoozed"

    # While another project is in focus, it is held, and not brought back
    # before the focus ends.
    focus = hub.set_focus("alpha", minutes=30)
    assert [c.id for c in hub.queue()] == [alpha]
    assert aside() == [(beta, "held", focus.until, 0)]
    with pytest.raises(HubError, match="held until the focus on alpha ends"):
        hub.bring_back(beta)
    hub.clear_focus()
    assert [c.id for c in hub.queue()] == [beta, alpha]
    assert aside() == []

    hub.act(beta, Action.CLOSE)
    with pytest.raises(HubError, match="not waiting any more"):
        hub.bring_back(beta)


async def test_a_focus_holds_the_other_projects_until_its_time_is_up(
    hub: Hub, store: Store
) -> None:
    hub.send("alpha", "a")
    hub.send("beta", "b")
    await hub.drain()
    beta, alpha = [c.id for c in hub.queue()]
    clock = cast(Clock, hub.clock)
    focus = hub.set_focus("alpha", by="usher", why="the login bug")
    assert hub.focus() == focus and focus.until - focus.since == 90 * 60  # unless you say
    assert [(q.card.id, q.reason) for q in hub.queued()] == [(alpha, "in focus")]
    assert {r.project.name: r.outside for r in hub.overview()} == {"alpha": False, "beta": True}
    assert hub.block_over() is None

    # A card that comes meanwhile is held; at the end it is the batch. One
    # that waited before the block is back too, but is no news.
    clock.now += 60
    came = store.add_card("beta", Kind.REPLY, "Done.", clock.now)
    assert [c.id for c in hub.queue()] == [alpha]
    clock.now += 90 * 60
    assert hub.focus() is None and beta in [c.id for c in hub.queue()]
    over = hub.block_over()
    assert over is not None and over.project == "alpha"
    assert [c.id for c in over.cards] == [came]

    # Given more time, the same block goes on; ended by hand, it is over.
    hub.extend_focus(30)
    again = hub.focus()
    assert again is not None and again.since == focus.since
    assert 0 <= clock.now + 30 * 60 - again.until < 5  # the clock ticks as it is read
    hub.clear_focus()
    assert hub.focus() is None and hub.block_over() is not None
    hub.see_block()
    assert hub.block_over() is None
    assert [e.type for e in store.events() if e.type.startswith("focus")] == [
        "focus_set",
        "focus_extended",
        "focus_cleared",
    ]


async def test_a_focus_covers_the_repo_and_has_an_end(hub: Hub, store: Store) -> None:
    make_repo(hub.project("alpha").path)
    task = await hub.start_task("alpha", "fix the login")
    await hub.drain()
    assert hub.set_focus(task, 30).project == "alpha"  # from a task, its repo's
    assert hub.in_focus(task) and hub.in_focus("alpha") and not hub.in_focus("beta")
    # Asked again for the same repo, it is the same block with another end.
    since = hub.set_focus("alpha", 45).since
    assert [e.type for e in store.events("alpha")][-1] == "focus_extended"
    cast(Clock, hub.clock).now += 60
    other = hub.set_focus("beta", 30)
    assert other.since > since and not hub.in_focus("alpha")
    for minutes in (0, 24 * 60):
        with pytest.raises(HubError, match="up to 4 hours"):
            hub.set_focus("beta", minutes)
    # A focus with no end, as the hub kept them before, is over.
    store.set_setting("focus", {"project": "alpha", "since": 1.0, "until": None, "by": "usher"})
    assert hub.focus() is None and hub.block_over() is None
    with pytest.raises(HubError, match="no focus to go on with"):
        hub.extend_focus(30)


async def test_it_says_how_long_a_repos_turns_usually_take(hub: Hub, store: Store) -> None:
    for i, minutes in enumerate((1, 2, 4, 8, 60)):
        at = 1000.0 + 10_000 * i
        store.log("alpha", "instruction_sent", {}, at)
        store.log("alpha", "card_created", {}, at + 60 * minutes)
        store.log("alpha", "card_created", {}, at + 60 * minutes + 5)  # no message before it
    low, high = hub.turn_range("alpha") or (0, 0)
    assert (low, high) == (1.5, 34.0)
    assert hub.turn_range("beta") is None  # too few to say


async def test_reply_needs_text(hub: Hub) -> None:
    hub.send("alpha", "a")
    await hub.drain()
    [card_id] = open_cards(hub, "alpha")
    with pytest.raises(HubError, match="Write a reply"):
        hub.act(card_id, Action.REPLY, " ")
    assert card_row(hub.store, card_id).state is CardState.OPEN


async def test_images_go_with_a_message_or_alone(hub: Hub, agent: ScriptedAgent) -> None:
    shot = Image("image/png", b"png")
    hub.send("alpha", "look at this", [shot])
    await hub.drain()
    assert (agent.sent[-1].prompt, agent.sent[-1].images) == ("look at this", (shot,))
    assert project_row(hub.store, "alpha").last_instruction == "look at this [1 image]"
    [card_id] = open_cards(hub, "alpha")
    hub.act(card_id, Action.REPLY, " ", [shot, shot])  # a reply of images alone
    await hub.drain()
    assert (agent.sent[-1].prompt, agent.sent[-1].images) == ("", (shot, shot))
    assert card_row(hub.store, card_id).answer == "[2 images]"


@pytest.mark.parametrize(
    ("action", "answer"),
    [
        (Action.ALLOW_ONCE, "allow-once"),
        (Action.DENY, "deny"),
    ],
)
async def test_permission_card_answers_reach_the_session(
    hub: Hub, agent: ScriptedAgent, action: Action, answer: str
) -> None:
    agent.then(asks("rm -rf build", rules=("Bash(rm -rf build)",)))
    hub.send("alpha", "clean up")
    await until(lambda: open_cards(hub, "alpha", Kind.PERMISSION))
    [card_id] = open_cards(hub, "alpha", Kind.PERMISSION)
    assert hub.is_waiting_for(card_id)
    assert hub.overview()[1].status is Status.WAITING  # alpha sorts after beta

    hub.act(card_id, action)
    await hub.drain()

    card = card_row(hub.store, card_id)
    assert (card.state, card.answer) == (CardState.ANSWERED, answer)
    reply = hub.next_card()
    assert reply is not None
    assert reply.body == f"permission: {answer}"


def allowed_events(hub: Hub) -> list[tuple[str | None, dict[str, object]]]:
    return [(e.project, e.payload) for e in hub.store.events_of("permission_allowed_by_rule")]


async def test_always_allow_in_this_repo_keeps_a_rule_for_the_repo_and_its_tasks(
    hub: Hub, agent: ScriptedAgent
) -> None:
    """The rule is saved as edited and the request allowed; from then on the
    repo's sessions, its tasks' included, are allowed what it covers with
    no card, and each such request is an event. Another repo still asks."""
    make_repo(hub.project("alpha").path)
    agent.then(asks("pytest -q tests", rules=("Bash(pytest:*)",)))
    hub.send("alpha", "test it")
    await until(lambda: open_cards(hub, "alpha", Kind.PERMISSION))
    [card_id] = open_cards(hub, "alpha", Kind.PERMISSION)
    assert hub.suggested_rules(card_row(hub.store, card_id)) == ["Bash(pytest:*)"]

    done = hub.allow_in_repo(card_id, "Bash(pytest:*)\n\n")
    assert done == Allowed("alpha", ("Bash(pytest:*)",), covers=True, others=0)
    await hub.drain()
    card = card_row(hub.store, card_id)
    assert (card.state, card.answer) == (CardState.ANSWERED, "allow-repo")
    assert [(r.repo, r.rule, r.card) for r in hub.store.rules("alpha")] == [
        ("alpha", "Bash(pytest:*)", card_id)
    ]
    assert [e.payload for e in hub.store.events_of("rule_added")] == [
        {"repo": "alpha", "rule": "Bash(pytest:*)"}
    ]
    reply = hub.next_card()
    assert reply is not None and reply.body == "permission: allow-repo"
    assert allowed_events(hub) == []  # that one was answered on its card

    # A task of alpha's: allowed, chained with a cd into its worktree and a filter.
    agent.then(asks("cd tests && pytest -x 2>&1 | tail -5"))
    name = await hub.start_task("alpha", "fix the login bug")
    await hub.drain()
    assert open_cards(hub, name, Kind.PERMISSION) == []
    [reply] = hub.store.open_cards(name)
    assert reply.body == "permission: allow-repo"
    assert allowed_events(hub) == [
        (
            name,
            {
                "repo": "alpha",
                "tool": "Bash",
                "asked": "cd tests && pytest -x 2>&1 | tail -5",
                "rules": ["Bash(pytest:*)"],
            },
        )
    ]

    # Not beta: its repo keeps no rules.
    agent.then(asks("pytest -q"))
    hub.send("beta", "test it")
    await until(lambda: open_cards(hub, "beta", Kind.PERMISSION))
    assert len(allowed_events(hub)) == 1
    hub.act(open_cards(hub, "beta", Kind.PERMISSION)[0], Action.DENY)
    await hub.drain()


async def test_a_rule_that_does_not_read_keeps_the_card_waiting(
    hub: Hub, agent: ScriptedAgent
) -> None:
    agent.then(asks("make deploy"))
    hub.send("alpha", "ship")
    await until(lambda: open_cards(hub, "alpha", Kind.PERMISSION))
    [card_id] = open_cards(hub, "alpha", Kind.PERMISSION)
    with pytest.raises(HubError, match="is not a rule"):
        hub.allow_in_repo(card_id, "Bash(make deploy")
    with pytest.raises(HubError, match="Write the rule"):
        hub.allow_in_repo(card_id, "  \n")
    with pytest.raises(HubError, match="Say which rule"):
        hub.act(card_id, Action.ALLOW_REPO)  # only with a rule
    assert hub.is_waiting_for(card_id)
    assert hub.store.rules("alpha") == []

    # Made narrower than the request: kept, and the request allowed this once.
    done = hub.allow_in_repo(card_id, "Bash(make test:*)")
    assert (done.rules, done.covers) == (("Bash(make test:*)",), False)
    await hub.drain()
    assert card_row(hub.store, card_id).answer == "allow-repo"


async def test_a_rule_kept_allows_the_other_questions_waiting_in_the_repo(
    hub: Hub, agent: ScriptedAgent
) -> None:
    """As a background agent's may be."""

    async def three(prompt: str, listener: SessionListener) -> str:
        commands = ("pytest -q", "pytest -x", "rm -rf build")
        answers = await asyncio.gather(
            *(listener.ask_permission(PermissionAsk("Bash", {"command": c}, ())) for c in commands)
        )
        return " ".join(a.value for a in answers)

    agent.then(three)
    hub.send("alpha", "go")
    await until(lambda: len(open_cards(hub, "alpha", Kind.PERMISSION)) == 3)
    first, second, third = open_cards(hub, "alpha", Kind.PERMISSION)
    done = hub.allow_in_repo(first, "Bash(pytest:*)")
    assert done.others == 1
    assert card_row(hub.store, second).answer == "allow-repo"
    assert open_cards(hub, "alpha", Kind.PERMISSION) == [third]
    [(project, payload)] = allowed_events(hub)
    assert (project, payload["asked"], payload["card"]) == ("alpha", "pytest -x", second)
    hub.act(third, Action.DENY)
    await hub.drain()
    assert hub.store.open_cards("alpha")[0].body == "allow-repo allow-repo deny"


async def test_a_rule_removed_is_asked_for_again(hub: Hub, agent: ScriptedAgent) -> None:
    rule_id = hub.store.add_rule("alpha", "Bash(pytest:*)", hub.clock(), None)
    agent.then(asks("pytest -q"))
    hub.send("alpha", "test it")
    await hub.drain()
    assert len(allowed_events(hub)) == 1

    assert hub.remove_rule(rule_id).rule == "Bash(pytest:*)"
    assert hub.store.rules("alpha") == []
    assert [e.payload for e in hub.store.events_of("rule_removed")] == [
        {"repo": "alpha", "rule": "Bash(pytest:*)"}
    ]
    with pytest.raises(HubError, match="not kept any more"):
        hub.remove_rule(rule_id)
    agent.then(asks("pytest -q"))
    hub.send("alpha", "again")
    await until(lambda: open_cards(hub, "alpha", Kind.PERMISSION))
    hub.act(open_cards(hub, "alpha", Kind.PERMISSION)[0], Action.ALLOW_ONCE)
    await hub.drain()


async def test_a_rule_for_a_question_no_longer_waiting_is_not_kept(
    hub: Hub, agent: ScriptedAgent
) -> None:
    agent.then(asks("make deploy"))
    hub.send("alpha", "ship")
    await until(lambda: open_cards(hub, "alpha", Kind.PERMISSION))
    [card_id] = open_cards(hub, "alpha", Kind.PERMISSION)
    hub._waiting[card_id].set_result(Permission.DENY)  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(HubError, match="no longer waiting"):
        hub.allow_in_repo(card_id, "Bash(make deploy)")
    assert card_row(hub.store, card_id).state is CardState.STALE
    assert hub.store.rules("alpha") == []
    await hub.drain()


async def test_permission_request_withdrawn_by_the_session_goes_stale(
    hub: Hub, agent: ScriptedAgent
) -> None:
    async def withdraws(prompt: str, listener: SessionListener) -> str:
        ask = asyncio.ensure_future(listener.ask_permission(PermissionAsk("Bash", {}, ())))
        await asyncio.sleep(0.01)
        ask.cancel()
        await asyncio.gather(ask, return_exceptions=True)
        return "gave up"

    agent.then(withdraws)
    hub.send("alpha", "go")
    await hub.drain()
    [stale] = [e for e in hub.store.events("alpha") if e.type == "card_stale"]
    card = card_row(hub.store, stale.payload["card"])
    assert card.state is CardState.STALE
    with pytest.raises(CardError, match="already stale"):
        hub.act(card.id, Action.ALLOW_ONCE)


async def test_a_turn_the_session_starts_itself_adds_to_the_open_card(
    hub: Hub, agent: ScriptedAgent
) -> None:
    release = asyncio.Event()
    agent.then(reports_later("Tests passed.", release))
    hub.send("alpha", "run the tests in the background")
    await hub.drain()
    [first] = open_cards(hub, "alpha")
    assert card_row(hub.store, first).body == "started: run the tests in the background"

    release.set()
    await until(lambda: open_cards(hub, "alpha") != [first])
    [merged] = open_cards(hub, "alpha")
    body = card_row(hub.store, merged).body
    assert body == "started: run the tests in the background" + MERGE_RULE + "Tests passed."
    assert card_row(hub.store, first).state is CardState.CLOSED
    assert project_row(hub.store, "alpha").state is RunState.IDLE


async def test_a_turn_that_leaves_agents_running_shows_progress_not_a_card(
    hub: Hub, agent: ScriptedAgent
) -> None:
    release = asyncio.Event()
    agent.then(starts_agents("Reviewers are running.", release, "Review done: 3 fixes."))
    hub.send("alpha", "review it")
    await hub.drain()
    assert open_cards(hub, "alpha") == []
    p = project_row(hub.store, "alpha")
    assert (p.state, p.progress) == (RunState.WORKING, "Reviewers are running.")
    [row] = [r for r in hub.overview() if r.project.name == "alpha"]
    assert row.status is Status.WORKING
    hub.send("alpha", "also check the docs")  # you can still say more meanwhile
    await hub.drain()

    release.set()
    await until(lambda: any("Review done" in c.body for c in hub.store.open_cards("alpha")))
    p = project_row(hub.store, "alpha")
    assert (p.state, p.progress) == (RunState.IDLE, None)


async def test_a_paused_project_gets_its_card_even_if_the_last_turn_says_nothing(
    hub: Hub,
) -> None:
    hub._turn_ended(  # pyright: ignore[reportPrivateUsage]
        "alpha",
        TurnResult(None, "Waiting on two agents.", False, answered=False, running=("a", "b")),
    )
    assert open_cards(hub, "alpha") == []
    hub._turn_ended("alpha", TurnResult(None, "", False, answered=False, running=("b",)))  # pyright: ignore[reportPrivateUsage]
    assert project_row(hub.store, "alpha").progress == "Waiting on two agents."
    hub._turn_ended("alpha", TurnResult(None, "", False, answered=False))  # pyright: ignore[reportPrivateUsage]
    [card_id] = open_cards(hub, "alpha")
    assert card_row(hub.store, card_id).body == EMPTY_REPLY
    assert project_row(hub.store, "alpha").progress is None


async def test_a_background_agents_permission_request_outlives_a_turn_end(hub: Hub) -> None:
    ask = PermissionAsk("Bash", {"command": "git push"}, ())
    request = asyncio.ensure_future(hub._ask_permission("alpha", ask))  # pyright: ignore[reportPrivateUsage]
    await until(lambda: open_cards(hub, "alpha", Kind.PERMISSION))
    [card_id] = open_cards(hub, "alpha", Kind.PERMISSION)
    hub._turn_ended(  # pyright: ignore[reportPrivateUsage]
        "alpha", TurnResult(None, "Waiting on B.", False, answered=False, running=("B",))
    )
    assert card_row(hub.store, card_id).state is CardState.OPEN  # B still waits for it
    hub.act(card_id, Action.ALLOW_ONCE)
    assert await request is Permission.ALLOW_ONCE


async def test_a_silent_pause_still_gets_its_card(hub: Hub) -> None:
    hub._turn_ended("alpha", TurnResult(None, "", False, answered=False, running=("a",)))  # pyright: ignore[reportPrivateUsage]
    assert project_row(hub.store, "alpha").progress == ""  # paused, with nothing to show
    assert open_cards(hub, "alpha") == []
    hub._turn_ended("alpha", TurnResult(None, "", False, answered=False))  # pyright: ignore[reportPrivateUsage]
    [card_id] = open_cards(hub, "alpha")
    assert card_row(hub.store, card_id).body == EMPTY_REPLY


async def test_a_question_to_a_paused_project_gets_a_card(hub: Hub, agent: ScriptedAgent) -> None:
    hub._turn_ended(  # pyright: ignore[reportPrivateUsage]
        "alpha", TurnResult(None, "Reviewers running.", False, answered=False, running=("a",))
    )

    async def halfway(prompt: str, listener: SessionListener) -> Paused:
        return Paused("Halfway through the review.", ("a",))

    agent.then(halfway)
    hub.send("alpha", "how is it going?")
    await hub.drain()
    [card_id] = open_cards(hub, "alpha")
    assert card_row(hub.store, card_id).body == "Halfway through the review."
    p = project_row(hub.store, "alpha")
    assert (p.state, p.progress) == (RunState.WORKING, "")  # the work goes on


async def test_a_merged_card_keeps_its_place_in_the_queue(hub: Hub) -> None:
    hub.send("alpha", "a")
    await hub.drain()
    [first] = open_cards(hub, "alpha")
    created = card_row(hub.store, first).created_at
    hub._turn_ended("alpha", TurnResult(None, "More.", False, answered=False))  # pyright: ignore[reportPrivateUsage]
    [merged] = open_cards(hub, "alpha")
    assert merged != first
    assert card_row(hub.store, merged).created_at == created


async def test_a_restart_while_paused_says_what_the_agent_had_said(
    store: Store, projects: list[ProjectConfig]
) -> None:
    store.set_state("alpha", RunState.WORKING)
    store.set_progress("alpha", "Reviewers are running.\nFixes come next.")
    hub, _ = restart(store, projects)
    [card_id] = open_cards(hub, "alpha")
    body = card_row(hub.store, card_id).body
    assert "background work was running" in body
    assert "> Reviewers are running.  \n> Fixes come next." in body  # each on its line
    assert project_row(store, "alpha").progress is None


async def test_an_error_with_agents_running_still_raises_a_card(hub: Hub) -> None:
    hub._turn_ended(  # pyright: ignore[reportPrivateUsage]
        "alpha", TurnResult(None, "API error", True, answered=False, running=("a",))
    )
    assert open_cards(hub, "alpha") != []
    assert project_row(hub.store, "alpha").state is RunState.ERROR


async def test_a_session_result_with_no_text_and_no_question_adds_no_card(hub: Hub) -> None:
    hub.send("alpha", "a")
    await hub.drain()
    [card_id] = open_cards(hub, "alpha")
    hub.act(card_id, Action.CLOSE)
    hub._turn_ended("alpha", TurnResult(None, "  ", False, answered=False))  # pyright: ignore[reportPrivateUsage]
    assert open_cards(hub, "alpha") == []


async def test_session_failure_raises_an_error_card_and_the_next_message_resumes(
    hub: Hub, agent: ScriptedAgent
) -> None:
    hub.send("alpha", "first")
    await hub.drain()
    session_id = project_row(hub.store, "alpha").session_id
    [card_id] = open_cards(hub, "alpha")
    agent.then(raises(AgentError("the session's process exited")))
    hub.act(card_id, Action.REPLY, "go")
    await hub.drain()

    assert project_row(hub.store, "alpha").state is RunState.ERROR
    card = hub.next_card()
    assert card is not None
    assert "process exited" in card.body
    hub.act(card.id, Action.REPLY, "try again")
    await hub.drain()
    assert project_row(hub.store, "alpha").state is RunState.IDLE
    assert len(agent.sessions) == 2
    assert agent.sessions[1].spec.resume == session_id


async def test_an_idle_session_that_goes_away_raises_no_card(
    hub: Hub, agent: ScriptedAgent
) -> None:
    hub.send("alpha", "a")
    await hub.drain()
    [card_id] = open_cards(hub, "alpha")
    hub.act(card_id, Action.CLOSE)
    await agent.sessions[0].listener.session_ended(AgentError("gone"))
    assert open_cards(hub, "alpha") == []
    assert project_row(hub.store, "alpha").state is RunState.IDLE


async def test_restart_keeps_reply_cards_and_their_sessions(
    hub: Hub, store: Store, projects: list[ProjectConfig]
) -> None:
    hub.send("alpha", "remember 42")
    await hub.drain()
    [card_id] = open_cards(hub, "alpha")
    session_id = project_row(store, "alpha").session_id

    await hub.shutdown()
    hub2, agent2 = restart(store, projects)
    assert open_cards(hub2, "alpha") == [card_id]
    hub2.act(card_id, Action.REPLY, "what was it?")
    await hub2.drain()
    assert agent2.sent[0].spec.resume == session_id


async def test_a_session_running_on_through_a_restart_is_taken_up(
    hub: Hub, agent: ScriptedAgent, store: Store, projects: list[ProjectConfig]
) -> None:
    """Its relay kept it going: no interrupted card, and its turn ends as if
    the hub had never stopped. The open question goes stale here, and the
    relay asks it again of the new hub."""
    agent.then(asks("make deploy"))
    hub.send("alpha", "ship it")
    await until(lambda: open_cards(hub, "alpha", Kind.PERMISSION))
    [perm_id] = open_cards(hub, "alpha", Kind.PERMISSION)
    await hub.shutdown()
    [old] = agent.sessions
    assert old.detached and not old.closed  # let go of, not ended

    alpha, beta = (p.path for p in projects)
    hub2, agent2 = restart(store, projects, running_on=[alpha, beta])
    assert card_row(store, perm_id).state is CardState.STALE
    assert project_row(store, "alpha").state is RunState.WORKING
    assert hub2.next_card() is None  # nothing was cut off
    await hub2.reattach()
    taken = {s.spec.cwd: s for s in agent2.sessions}
    assert taken[alpha].attached and taken[beta].attached
    assert hub2.is_working("alpha") and not hub2.is_working("beta")

    session = taken[alpha]
    await session.listener.turn_ended(TurnResult(session.session_id, "Deployed.", False))
    card = hub2.next_card()
    assert card is not None and card.body == "Deployed."
    assert not hub2.is_working("alpha")


async def test_a_paused_session_taken_up_after_a_restart_ends_its_work(
    hub: Hub, agent: ScriptedAgent, store: Store, projects: list[ProjectConfig]
) -> None:
    """Its background work ran through the restart, with no message
    in flight. The turn its end brings, the session's own, ends the work."""
    agent.then(starts_agents("Started a reviewer.", asyncio.Event(), "unused"))
    hub.send("alpha", "review it")
    await hub.drain()
    assert project_row(store, "alpha").progress == "Started a reviewer."
    await hub.shutdown()

    alpha = projects[0].path
    hub2, agent2 = restart(store, projects, running_on=[alpha])
    await hub2.reattach()
    assert not hub2.is_working("alpha")  # paused: nothing in flight
    [session] = agent2.sessions
    done = TurnResult(session.session_id, "The review found two bugs.", False, answered=False)
    await session.listener.turn_ended(done)
    card = hub2.next_card()
    assert card is not None and card.body == "The review found two bugs."
    assert project_row(store, "alpha").state is RunState.IDLE


async def test_a_message_on_its_way_reaches_its_session_before_the_hub_stops(
    hub: Hub, agent: ScriptedAgent
) -> None:
    """Not cut off: the session answers it, for the next hub."""
    hub.send("alpha", "ship it")
    await hub.shutdown()  # before the delivery had a chance to run
    assert [s.prompt for s in agent.sent] == ["ship it"]


async def test_a_message_cut_off_on_its_way_gets_a_card_after_the_restart(
    hub: Hub, agent: ScriptedAgent, store: Store, projects: list[ProjectConfig]
) -> None:
    """The hub waits on an answer, but the session's relay says nothing is
    under way: none is coming. A card says so, with the message to send
    again, rather than the project working, with Send off, for good."""
    agent.then(waits(asyncio.Event()))
    hub.send("alpha", "ship it")
    await until(lambda: agent.sent)
    await hub.shutdown()

    alpha, beta = (p.path for p in projects)
    hub2, agent2 = restart(store, projects, running_on=[alpha, beta])
    agent2.idle_on_attach = {alpha, beta}  # beta was waiting on nothing: no card
    await hub2.reattach()
    assert not hub2.is_working("alpha")
    card = hub2.next_card()
    assert card is not None and card.project == "alpha"
    assert card.body.startswith(LOST) and "Your message:\n\n> ship it" in card.body
    assert project_row(store, "alpha").state is RunState.IDLE
    assert open_cards(hub2, "beta") == []


async def test_a_message_sent_just_after_a_start_is_not_taken_for_lost(
    hub: Hub, agent: ScriptedAgent, store: Store, projects: list[ProjectConfig]
) -> None:
    """The relay's word that nothing is under way can come after a message
    sent as the hub started, which it has not seen: that message is no one's
    to lose, and its answer is on its way."""
    hub.send("alpha", "first")
    await hub.drain()
    await hub.shutdown()
    hub2, agent2 = restart(store, projects, running_on=[projects[0].path])
    await hub2.reattach()  # idle: nothing awaited
    agent2.then(waits(asyncio.Event()))
    hub2.send("alpha", "second")
    [session] = agent2.sessions
    await session.listener.nothing_under_way()  # late
    assert hub2.is_working("alpha")
    assert open_cards(hub2, "alpha") == []


async def test_a_question_to_a_paused_project_is_awaited_through_a_restart(
    hub: Hub, agent: ScriptedAgent, store: Store, projects: list[ProjectConfig]
) -> None:
    """Its answer still gets a card, though background work runs on."""
    agent.then(starts_agents("Started a reviewer.", asyncio.Event(), "unused"))
    hub.send("alpha", "review it")
    await hub.drain()
    agent.then(waits(asyncio.Event()))
    hub.send("alpha", "how is it going?")
    await until(lambda: len(agent.sent) == 2)
    await hub.shutdown()
    assert store.setting("asked_while_paused") == ["alpha"]

    hub2, agent2 = restart(store, projects, running_on=[projects[0].path])
    await hub2.reattach()
    assert hub2.is_working("alpha")  # Send stays off until it is answered
    [session] = agent2.sessions
    halfway = TurnResult(session.session_id, "Halfway.", False, answered=True, running=("a",))
    await session.listener.turn_ended(halfway)
    card = hub2.next_card()
    assert card is not None and card.body == "Halfway."
    p = project_row(store, "alpha")
    assert (p.state, p.progress) == (RunState.WORKING, "")  # the work goes on
    assert store.setting("asked_while_paused") is None


async def test_restart_mid_turn_raises_an_interrupted_card(
    hub: Hub, agent: ScriptedAgent, store: Store, projects: list[ProjectConfig]
) -> None:
    """With the session gone, as when its relay ended too."""
    agent.then(asks("make deploy"))
    hub.send("alpha", "ship it")
    await until(lambda: open_cards(hub, "alpha", Kind.PERMISSION))
    [perm_id] = open_cards(hub, "alpha", Kind.PERMISSION)
    session_id = project_row(store, "alpha").session_id
    await hub.shutdown()
    assert agent.sessions[0].detached
    # Shutdown leaves both as they were, for the next start to report.
    assert project_row(store, "alpha").state is RunState.WORKING
    assert card_row(store, perm_id).state is CardState.OPEN

    hub2, agent2 = restart(store, projects)
    assert card_row(store, perm_id).state is CardState.STALE
    assert project_row(store, "alpha").state is RunState.IDLE
    card = hub2.next_card()
    assert card is not None
    assert card.kind is Kind.REPLY
    assert "restarted while this session was working" in card.body
    assert "make deploy" in card.body

    hub2.act(card.id, Action.REPLY, "carry on")
    await hub2.drain()
    assert agent2.sent[0].spec.resume == session_id


async def test_ctrl_c_on_the_hub_reads_as_a_restart_not_an_error(
    hub: Hub, agent: ScriptedAgent, store: Store, projects: list[ProjectConfig]
) -> None:
    """Ctrl-C reaches the sessions' CLIs too, and each ends its turn with an
    error. The hub already knows it is stopping, so the project stays working
    and the next start says the turn was interrupted."""
    agent.then(waits(asyncio.Event()))
    hub.send("alpha", "ship it")
    await until(lambda: project_row(store, "alpha").session_id is not None)
    [session] = agent.sessions
    hub.stopping = True  # as the server's signal handler does, first
    cut = "The turn ended with an error (error_during_execution)."
    await session.listener.turn_ended(TurnResult(session.session_id, cut, True, answered=True))
    assert open_cards(hub, "alpha") == []
    assert project_row(store, "alpha").state is RunState.WORKING
    await hub.shutdown()

    hub2, _ = restart(store, projects)
    card = hub2.next_card()
    assert card is not None
    assert "restarted while this session was working" in card.body
    assert project_row(store, "alpha").state is RunState.IDLE


async def test_answering_a_permission_card_nobody_waits_for(
    store: Store, projects: list[ProjectConfig]
) -> None:
    card_id = store.add_card("alpha", Kind.PERMISSION, '{"tool_name": "Bash"}', 1.0)
    hub = Hub(store, ScriptedAgent(), [p.name for p in projects], clock=Clock())
    with pytest.raises(HubError, match="no longer waiting"):
        hub.act(card_id, Action.ALLOW_ONCE)
    assert card_row(store, card_id).state is CardState.STALE


async def test_changing_a_weight_reorders_the_queue(hub: Hub) -> None:
    hub.send("alpha", "a")
    hub.send("beta", "b")
    await hub.drain()
    assert [c.project for c in hub.queue()] == ["beta", "alpha"]
    hub.set_weight("alpha", 5)
    assert [c.project for c in hub.queue()] == ["alpha", "beta"]
    assert [v.project.name for v in hub.overview()] == ["alpha", "beta"]


async def test_projects_left_out_of_the_config_are_hidden(
    store: Store, projects: list[ProjectConfig]
) -> None:
    store.add_card("beta", Kind.REPLY, "old", 1.0)
    hub = Hub(store, ScriptedAgent(), ["alpha"], clock=Clock())
    assert [p.name for p in hub.projects()] == ["alpha"]
    assert hub.next_card() is None


async def test_events_are_logged(hub: Hub) -> None:
    hub.send("alpha", "a")
    await hub.drain()
    types = [e.type for e in hub.store.events("alpha")]
    # The title is written beside the turn, so its place among them varies.
    assert [t for t in types if t != "titled"] == [
        "instruction_sent",
        "session_id",
        "turn_ended",
        "card_created",
    ]
    assert types.count("titled") == 1


async def test_each_message_asks_for_a_title_from_the_messages_so_far(
    hub: Hub, agent: ScriptedAgent
) -> None:
    hub.send("alpha", "fix the login bug")
    await hub.drain()
    assert project_row(hub.store, "alpha").title == "Titled: fix the login bug"
    [card_id] = open_cards(hub, "alpha")
    hub.act(card_id, Action.REPLY, "also the logout one")
    await hub.drain()
    assert agent.title_requests[-1] == (
        ["fix the login bug", "also the logout one"],
        "Titled: fix the login bug",  # kept, since it still fits
    )
    # A title that cannot be written leaves the old one.
    agent.title_error = RuntimeError("no model")
    [card_id] = open_cards(hub, "alpha")
    hub.act(card_id, Action.REPLY, "and the signup page")
    await hub.drain()
    assert project_row(hub.store, "alpha").title == "Titled: fix the login bug"


async def test_projects_from_before_titles_get_one_at_start(hub: Hub, agent: ScriptedAgent) -> None:
    hub.send("alpha", "go")
    await hub.drain()
    hub.store.set_title("alpha", "")  # as if from before titles
    hub.backfill_titles()
    await hub.drain()
    assert project_row(hub.store, "alpha").title == "Titled: go"
    assert len(agent.title_requests) == 2


@pytest.mark.parametrize(
    ("text", "slug"),
    [
        ("Please fix the login bug", "fix-login-bug"),
        ("Can you add CSV export to the report page, then test it", "add-csv-export-report"),
        ("??", "task"),
    ],
)
def test_task_slug(text: str, slug: str) -> None:
    assert task_slug(text) == slug


async def test_a_task_gets_its_own_branch_worktree_and_session(
    hub: Hub, agent: ScriptedAgent
) -> None:
    repo = make_repo(hub.project("alpha").path)
    name = await hub.start_task("alpha", "Please fix the login bug")
    assert name == "alpha-fix-login-bug"
    task = project_row(hub.store, name)
    assert (task.repo, task.branch, task.worktree) == ("alpha", "fix-login-bug", True)
    assert task.path == repo.parent / "alpha_worktrees" / "fix-login-bug"
    assert (task.path / "README.md").exists()
    await hub.drain()
    assert [s.prompt for s in agent.sent if s.spec.cwd == task.path] == ["Please fix the login bug"]
    assert hub.names[-1] == name
    assert open_cards(hub, name) != []
    # A task like it, even one started from the task, gets the next free name.
    assert await hub.start_task(name, "fix login bug") == "alpha-fix-login-bug-2"
    await hub.drain()
    with pytest.raises(HubError, match="first instruction"):
        await hub.start_task("alpha", "  ")


async def test_a_project_outside_git_cannot_start_a_task(hub: Hub) -> None:
    with pytest.raises(HubError, match="not in a git repository"):
        await hub.start_task("alpha", "fix it")


async def test_a_repo_added_goes_into_usher_toml_and_works_as_one_listed_there(
    hub: Hub, agent: ScriptedAgent, store: Store, config_path: Path, tmp_path: Path
) -> None:
    make_repo(hub.project("alpha").path)
    task = await hub.start_task("alpha", "fix the login bug")
    await hub.drain()
    (tmp_path / "web app").mkdir()
    folder = make_repo(tmp_path / "web app")

    name = await hub.add_repo(f"  {folder}  ")
    assert name == "web-app"  # the folder's name, as a name may be
    # After the repos, before the tasks, where a restart puts it.
    assert hub.names == ["alpha", "beta", "web-app", task]
    row = project_row(store, name)
    assert (row.path, row.repo, row.weight, row.session_id) == (folder, None, 1, None)
    assert [v.show for v in hub.overview() if v.project.name == name] == ["compact"]
    assert store.events(name)[-1].type == "repo_added"
    # In usher.toml, after what was there.
    loaded = load_config(config_path)
    assert [(p.name, p.path) for p in loaded.projects][2:] == [("web-app", folder)]
    assert text_of(config_path).startswith("# Mine.\n")

    # It takes work and starts tasks as any repo does.
    hub.send(name, "hello")
    await hub.drain()
    assert agent.sent[-1].spec.cwd == folder and agent.sent[-1].prompt == "hello"
    assert await hub.start_task(name, "add a page") == "web-app-add-page"
    await hub.drain()
    # A hub started on the file as it is now has it in the same place.
    hub2, _ = restart(store, list(loaded.projects))
    assert hub2.names == ["alpha", "beta", "web-app", task, "web-app-add-page"]


async def test_a_projects_colour_is_its_own_for_good(
    hub: Hub, store: Store, db_path: Path, config_path: Path, tmp_path: Path
) -> None:
    """A colour is the cue to whose work is on screen, so it is given once and
    never changed by another project coming or going, or a restart."""

    def colours() -> dict[str, int | None]:
        return {p.name: p.colour for p in store.projects()}

    assert colours() == {"alpha": 0, "beta": 1}  # in usher.toml's order
    make_repo(hub.project("alpha").path)
    login = await hub.start_task("alpha", "fix the login bug")
    page = await hub.start_task("alpha", "add a page")
    await hub.drain()
    assert colours() == {"alpha": 0, "beta": 1, login: 2, page: 3}
    # A repo added comes before the tasks among the names, with a colour of
    # its own: no task's changes.
    (tmp_path / "api").mkdir()
    await hub.add_repo(str(make_repo(tmp_path / "api")))
    assert colours() == {"alpha": 0, "beta": 1, login: 2, page: 3, "api": 4}
    # A finished task keeps its colour, for its old cards and transcript; the
    # next new one takes the colour it let go of.
    await hub.finish_task(login)
    docs = await hub.start_task("alpha", "write the docs")
    await hub.drain()
    assert colours() == {"alpha": 0, "beta": 1, login: 2, page: 3, "api": 4, docs: 2}

    before = colours()
    restart(store, list(load_config(config_path).projects))
    assert colours() == before
    # A database from before colours: each gets the colour it showed, by its
    # place among the names (a finished task, no longer shown, gets none).
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("UPDATE projects SET colour = NULL")
    restart(store, list(load_config(config_path).projects))
    assert colours() == {"alpha": 0, "beta": 1, "api": 2, page: 3, docs: 4, login: None}


async def test_adding_a_repo_refuses_what_would_not_work(
    hub: Hub, config_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_repo(hub.project("alpha").path)
    task = await hub.start_task("alpha", "fix it")
    await hub.drain()
    finished = await hub.start_task("alpha", "tidy up")
    await hub.drain()
    await hub.finish_task(finished)  # merged: it has no commits of its own
    (tmp_path / "plain").mkdir()
    (tmp_path / "api").mkdir()
    api = str(make_repo(tmp_path / "api"))
    before = text_of(config_path)
    refused: list[tuple[tuple[str, ...], str]] = [
        (("  ",), "Give the repo's folder"),
        (("api",), "whole path, such as ~/dev/api"),
        ((str(tmp_path / "missing"),), "is not a folder"),
        ((str(tmp_path / "plain"),), "not in a git repository"),
        ((api, "has space"), "only letters, digits"),
        ((api, "beta"), "already a project called beta"),
        ((api, task), f"already a project called {task}"),
        ((api, finished), "was a task's name"),
        ((str(hub.project("alpha").path), "alpha2"), "already here, as alpha"),
        ((str(hub.project(task).path), "fixer"), f"already here, as {task}"),
    ]
    for args, message in refused:
        with pytest.raises(HubError, match=message):
            await hub.add_repo(*args)
    assert text_of(config_path) == before
    assert hub.names == ["alpha", "beta", task]

    monkeypatch.setenv("HOME", str(tmp_path))
    assert await hub.add_repo("~/api", "the-api") == "the-api"
    hub.config = None  # as for a hub started with no usher.toml
    with pytest.raises(HubError, match=r"no usher\.toml"):
        await hub.add_repo("~/api", "again")


async def test_finishing_a_task_needs_its_work_committed_and_merged(hub: Hub) -> None:
    repo = make_repo(hub.project("alpha").path)
    name = await hub.start_task("alpha", "add a feature")
    await hub.drain()
    task = project_row(hub.store, name)
    (task.path / "feature.txt").write_text("new\n")
    with pytest.raises(HubError, match="not committed"):
        await hub.finish_task(name)
    run_git(task.path, "add", ".")
    run_git(task.path, "commit", "-qm", "feature")
    with pytest.raises(HubError, match="not merged into main yet"):
        await hub.finish_task(name)
    run_git(repo, "merge", "-q", "--ff-only", "add-feature")
    await hub.finish_task(name)
    assert not task.path.exists()
    assert name not in hub.names
    assert open_cards(hub, name) == []
    assert project_row(hub.store, name).finished_at is not None
    with pytest.raises(HubError, match="no project called"):
        hub.project(name)
    with pytest.raises(HubError, match="not a task Usher started"):
        await hub.finish_task("alpha")


async def test_a_task_finishes_when_finder_writes_into_its_folder_as_git_deletes_it(
    hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(hub.project("alpha").path)
    name = await hub.start_task("alpha", "add a feature")
    await hub.drain()
    task = project_row(hub.store, name)
    real_run = git.run

    async def run(path: Path, *args: str) -> tuple[bool, str]:
        ok, out = await real_run(path, *args)
        if args[:2] == ("worktree", "remove"):  # as it went on 2026-12-01
            task.path.mkdir()
            (task.path / ".DS_Store").write_bytes(b"\0")
            return False, f"error: failed to delete '{task.path}': Directory not empty"
        return ok, out

    monkeypatch.setattr(git, "run", run)
    await hub.finish_task(name)
    assert not task.path.exists()
    assert not await git.branch_exists(repo, "add-feature")
    assert project_row(hub.store, name).finished_at is not None


async def test_a_worktree_git_will_not_remove_keeps_its_task(hub: Hub) -> None:
    make_repo(hub.project("alpha").path)
    name = await hub.start_task("alpha", "add a feature")
    await hub.drain()
    task = project_row(hub.store, name)
    run_git(task.path, "worktree", "lock", str(task.path))
    with pytest.raises(HubError, match="Could not remove the worktree"):
        await hub.finish_task(name)
    assert task.path.exists()
    assert project_row(hub.store, name).finished_at is None


async def test_tasks_come_back_after_a_restart(
    hub: Hub, store: Store, projects: list[ProjectConfig]
) -> None:
    make_repo(hub.project("alpha").path)
    name = await hub.start_task("alpha", "add a feature")
    await hub.drain()
    await hub.shutdown()
    again, _ = restart(store, projects)
    assert again.names == ["alpha", "beta", name]


# "Merge and close": the task's session merges, then Usher checks and finishes.

MERGED = f"Merged fix-login-bug into main; the checks pass.\n\n{MERGED_MARK}"


async def a_task_with_work(hub: Hub) -> tuple[Path, str, Path, int]:
    """A repo, a task in it with a commit on its branch, and the task's card."""
    repo = make_repo(hub.project("alpha").path)
    name = await hub.start_task("alpha", "fix the login bug")
    await hub.drain()
    task = project_row(hub.store, name).path
    commit(task, "fix.txt", "fixed\n")
    [card_id] = open_cards(hub, name)
    return repo, name, task, card_id


def merges(repo: Path, reply: str, branch: str = "fix-login-bug") -> Handler:
    """A session that merges its branch in the main checkout, then replies."""

    async def handler(prompt: str, listener: SessionListener) -> str:
        run_git(repo, "merge", "-q", "--no-ff", "-m", f"Merge {branch}", branch)
        return reply

    return handler


def says(reply: str) -> Handler:
    """A session that replies and does nothing else."""

    async def handler(prompt: str, listener: SessionListener) -> str:
        return reply

    return handler


def kept_because(hub: Hub, name: str) -> object:
    return [e.payload for e in hub.store.events(name) if e.type == "task_kept"][-1]["reason"]


@pytest.mark.parametrize(
    ("text", "closes"),
    [
        ("merge and close", True),
        ("  Merge and close.  ", True),
        ("MERGE & CLOSE!", True),
        ("merge  and\nclose", True),
        ("merge and close it tomorrow", False),
        ("don't merge and close", False),
        ("merge it", False),
    ],
)
def test_merge_and_close_is_the_whole_message(text: str, closes: bool) -> None:
    assert is_merge_and_close(text) is closes


def test_the_merged_mark_ends_the_reply() -> None:
    assert merged_mark(MERGED) == ("Merged fix-login-bug into main; the checks pass.", True)
    assert merged_mark("Done.\n\n`[usher: merged]`\n") == ("Done.", True)
    assert merged_mark("Done.\n\n**[usher: merged]**.") == ("Done.", True)
    assert merged_mark("Done.\n\n```\n[usher: merged]\n```\n") == ("Done.", True)
    # A block before a bare mark keeps its closing fence.
    assert merged_mark("Log:\n```\nok\n```\n[usher: merged]") == ("Log:\n```\nok\n```", True)
    assert merged_mark("Log:\n```\nok\n```") == ("Log:\n```\nok\n```", False)
    assert merged_mark(f"Not yet: I'd end with {MERGED_MARK} if it were.") == (
        f"Not yet: I'd end with {MERGED_MARK} if it were.",
        False,
    )
    assert merged_mark(f"{MERGED_MARK}\n\nBut the checks fail.") == (
        f"{MERGED_MARK}\n\nBut the checks fail.",
        False,
    )


async def test_merge_and_close_merges_then_finishes_the_task(
    hub: Hub, agent: ScriptedAgent
) -> None:
    repo, name, task, card_id = await a_task_with_work(hub)
    titles = len(agent.title_requests)
    agent.then(merges(repo, MERGED))
    hub.act(card_id, Action.REPLY, "Merge and close")
    assert hub.store.setting("closing") == [name]  # kept, should the hub restart

    await hub.drain()
    # The session was told how to merge, not "merge and close", which it
    # might take as leave to remove its own worktree.
    prompt = agent.sent[-1].prompt
    assert "`fix-login-bug`" in prompt and f"`{repo}`" in prompt and MERGED_MARK in prompt
    assert "Leave this worktree and the branch where they are" in prompt
    said = [e.payload["text"] for e in hub.store.events(name) if e.type == "instruction_sent"]
    assert said[-1] == "Merge and close"
    assert len(agent.title_requests) == titles  # the title stays

    # Then Usher checked the merge and finished the task, as "finish" does.
    assert (repo / "fix.txt").read_text() == "fixed\n"
    assert not task.exists()
    assert not await git.branch_exists(repo, "fix-login-bug")
    assert name not in hub.names and not hub.is_working(name)
    assert agent.sent[-1].session.closed
    assert finished_as(hub, name) == [
        {"branch": "fix-login-bug", "merged": "main", "by": "merge and close"}
    ]
    # No card waits; the session's reply is among the old cards, closed.
    assert open_cards(hub, name) == [] and hub.next_card() is None
    last = hub.store.last_card(name)
    assert last is not None and last.state is CardState.CLOSED
    assert last.body == "Merged fix-login-bug into main; the checks pass."
    assert hub.store.setting("closing") is None


async def test_merge_and_close_from_the_overview_box(hub: Hub, agent: ScriptedAgent) -> None:
    repo, name, task, card_id = await a_task_with_work(hub)
    agent.then(merges(repo, MERGED))
    hub.send(name, "merge & close")
    await hub.drain()
    assert card_row(hub.store, card_id).state is CardState.ANSWERED
    assert not task.exists() and name not in hub.names


async def test_merge_and_close_keeps_the_task_when_the_merge_stops(
    hub: Hub, agent: ScriptedAgent
) -> None:
    """Main moved on and conflicts with the branch; the session stops and says
    so. Nothing is removed, and its card says why."""
    repo, name, task, card_id = await a_task_with_work(hub)
    commit(repo, "fix.txt", "fixed differently\n")
    stopped = "Merging main into fix-login-bug conflicts in fix.txt, so I stopped."
    agent.then(says(stopped))
    hub.act(card_id, Action.REPLY, "merge and close")
    await hub.drain()

    assert task.exists() and await git.branch_exists(repo, "fix-login-bug")
    assert name in hub.names and finished_as(hub, name) == []
    assert not agent.sent[-1].session.closed
    [card_id] = open_cards(hub, name)
    assert card_row(hub.store, card_id).body == (
        f"{stopped}{MERGE_RULE}**Not closed.** fix-login-bug is not merged into main. "
        "The task, its worktree and its branch are kept."
    )
    assert kept_because(hub, name) == "fix-login-bug is not merged into main."
    assert project_row(hub.store, name).state is RunState.IDLE and not hub.is_working(name)
    assert hub.store.setting("closing") is None

    # Settled, a second "merge and close" finishes it.
    run_git(repo, "reset", "-q", "--hard", "HEAD~1")
    agent.then(merges(repo, MERGED))
    hub.act(card_id, Action.REPLY, "merge and close")
    await hub.drain()
    assert not task.exists() and name not in hub.names


async def test_merge_and_close_does_not_take_the_sessions_word_for_it(
    hub: Hub, agent: ScriptedAgent
) -> None:
    """It says it merged, but main does not have the branch: kept."""
    repo, name, task, card_id = await a_task_with_work(hub)
    agent.then(says(MERGED))
    hub.act(card_id, Action.REPLY, "merge and close")
    await hub.drain()
    assert task.exists() and await git.branch_exists(repo, "fix-login-bug")
    assert kept_because(hub, name) == "fix-login-bug is not merged into main."
    [card_id] = open_cards(hub, name)
    assert MERGED_MARK not in card_row(hub.store, card_id).body


async def test_merge_and_close_waits_for_the_session_to_say_nothing_failed(
    hub: Hub, agent: ScriptedAgent
) -> None:
    """Merged, but the checks failed after, which git cannot see: kept, and
    the card's "Merge and close" finishes it at once, as for any task whose
    work is merged, with no turn for the session."""
    repo, name, task, card_id = await a_task_with_work(hub)
    agent.then(merges(repo, "Merged, but the checks fail on main now."))
    hub.act(card_id, Action.REPLY, "merge and close")
    await hub.drain()
    assert task.exists()
    reason = "fix-login-bug is merged into main, but the session did not say that nothing failed."
    assert kept_because(hub, name) == reason
    [card_id] = open_cards(hub, name)
    body = card_row(hub.store, card_id).body
    assert body.endswith('If all is well, "Merge and close" on this card finishes the task.')

    sent = len(agent.sent)
    assert await hub.merge_and_close(card_id) is True
    assert len(agent.sent) == sent
    assert not task.exists() and name not in hub.names
    assert card_row(hub.store, card_id).state is CardState.CLOSED


async def test_the_cards_merge_and_close_tells_the_session_to_merge(
    hub: Hub, agent: ScriptedAgent
) -> None:
    """A branch not merged yet: the button sends "merge and close", as typing
    it does, and the task finishes once the merge is checked."""
    repo, name, task, card_id = await a_task_with_work(hub)
    agent.then(merges(repo, MERGED))
    assert await hub.merge_and_close(card_id) is False
    assert card_row(hub.store, card_id).state is CardState.ANSWERED
    # Its event says the button sent it, so typing it is told from a click.
    [answered] = [e.payload for e in hub.store.events(name) if e.type == "card_answered"]
    assert answered == {"card": card_id, "answer": "merge and close", "by": "button"}
    await hub.drain()
    assert MERGED_MARK in agent.sent[-1].prompt
    assert not task.exists() and name not in hub.names
    assert finished_as(hub, name)[-1]["by"] == "merge and close"


OFFERS = (
    "Shall I merge it, or try the smaller fix first?\n\n"
    "<!-- replies\n- Yes, merge it\n- Merge and close\n- Try the smaller fix first\n-->\n"
)


async def test_a_reply_offers_its_likely_answers_on_its_card(
    hub: Hub, agent: ScriptedAgent
) -> None:
    """The answers a reply offers go on its card, out of its text; "merge
    and close" is left out, as a task's card has a button and a key for it.
    One of them sent says so in its event; a reply typed does not."""

    async def offers(prompt: str, listener: SessionListener) -> str:
        return OFFERS

    agent.then(offers)
    hub.send("alpha", "fix it")
    await hub.drain()
    [card_id] = open_cards(hub, "alpha")
    card = card_row(hub.store, card_id)
    assert card.body == "Shall I merge it, or try the smaller fix first?"
    assert card.replies == ("Yes, merge it", "Try the smaller fix first")
    hub.act(card_id, Action.REPLY, "Try the smaller fix first")
    await hub.drain()
    events = [e.payload for e in hub.store.events("alpha") if e.type == "card_answered"]
    assert events[-1]["by"] == "suggestion"
    assert agent.sent[-1].prompt == "Try the smaller fix first"

    # A card with none, answered in words of your own.
    [card_id] = open_cards(hub, "alpha")
    assert card_row(hub.store, card_id).replies == ()
    hub.act(card_id, Action.REPLY, "Yes, merge it")
    events = [e.payload for e in hub.store.events("alpha") if e.type == "card_answered"]
    assert "by" not in events[-1]


async def test_a_folded_card_offers_the_newer_messages_replies(hub: Hub) -> None:
    """A newer message folds the open card into itself: it is the one to
    answer, so the card offers its replies, or none if it offers none. What
    a paused session said shows on the overview without them."""
    ended = hub._turn_ended  # pyright: ignore[reportPrivateUsage]
    ended("alpha", TurnResult(None, OFFERS, False, answered=False, running=("a",)))
    said = "Shall I merge it, or try the smaller fix first?"
    assert project_row(hub.store, "alpha").progress == said
    ended("alpha", TurnResult(None, OFFERS, False, answered=False))
    [card_id] = open_cards(hub, "alpha")
    offered = ("Yes, merge it", "Try the smaller fix first")
    assert card_row(hub.store, card_id).replies == offered
    ended("alpha", TurnResult(None, "Also, the tests pass.", False, answered=False))
    [card_id] = open_cards(hub, "alpha")
    card = card_row(hub.store, card_id)
    assert card.body == said + MERGE_RULE + "Also, the tests pass." and card.replies == ()
    ended("alpha", TurnResult(None, OFFERS, False, answered=False))
    [card_id] = open_cards(hub, "alpha")
    assert card_row(hub.store, card_id).replies == offered


async def test_the_cards_merge_and_close_is_only_for_tasks(hub: Hub) -> None:
    hub.send("alpha", "fix it")
    await hub.drain()
    [card_id] = open_cards(hub, "alpha")
    with pytest.raises(HubError, match="not a task Usher started"):
        await hub.merge_and_close(card_id)
    assert card_row(hub.store, card_id).state is CardState.OPEN


async def test_discarding_a_task_throws_its_work_away(hub: Hub) -> None:
    """Commits not merged and changes not committed: the worktree and the
    branch go all the same, and the event keeps the commit it was at."""
    repo, name, task, card_id = await a_task_with_work(hub)
    ok, tip = await git.run(task, "rev-parse", "HEAD")
    tip = tip.strip()
    assert ok and tip
    (task / "draft.txt").write_text("not committed\n")
    assert await hub.discard_task(name) == tip
    assert not task.exists()
    assert not await git.branch_exists(repo, "fix-login-bug")
    assert not (repo / "fix.txt").exists()  # nothing was merged
    assert name not in hub.names and finished_as(hub, name) == []
    assert card_row(hub.store, card_id).state is CardState.CLOSED
    assert project_row(hub.store, name).finished_at is not None
    discarded = [e.payload for e in hub.store.events(name) if e.type == "task_discarded"]
    assert discarded == [{"branch": "fix-login-bug", "at": tip}]


async def test_a_working_task_is_not_discarded(hub: Hub, agent: ScriptedAgent) -> None:
    gate = asyncio.Event()

    async def slow(prompt: str, listener: SessionListener) -> str:
        await gate.wait()
        return "Done."

    make_repo(hub.project("alpha").path)
    agent.then(slow)
    name = await hub.start_task("alpha", "add a feature")
    await asyncio.sleep(0)
    with pytest.raises(HubError, match="is working"):
        await hub.discard_task(name)
    gate.set()
    await hub.drain()
    assert project_row(hub.store, name).path.exists()
    with pytest.raises(HubError, match="not a task Usher started"):
        await hub.discard_task("alpha")


async def test_merge_and_close_keeps_work_left_uncommitted(hub: Hub, agent: ScriptedAgent) -> None:
    repo, name, task, card_id = await a_task_with_work(hub)

    async def merges_and_leaves_a_file(prompt: str, listener: SessionListener) -> str:
        run_git(repo, "merge", "-q", "--no-ff", "-m", "Merge", "fix-login-bug")
        (task / "notes.txt").write_text("not committed\n")
        return MERGED

    agent.then(merges_and_leaves_a_file)
    hub.act(card_id, Action.REPLY, "merge and close")
    await hub.drain()
    assert (task / "notes.txt").exists()
    assert kept_because(hub, name) == f"{name} has changes that are not committed."


async def test_merge_and_close_is_kept_when_the_session_stops(
    hub: Hub, agent: ScriptedAgent
) -> None:
    _, name, task, card_id = await a_task_with_work(hub)
    agent.then(raises(AgentError("the CLI exited")))
    hub.act(card_id, Action.REPLY, "merge and close")
    await hub.drain()
    assert task.exists() and name in hub.names
    [card_id] = open_cards(hub, name)
    assert '"Merge and close" was cut off with it' in card_row(hub.store, card_id).body
    assert hub.store.setting("closing") is None


async def test_merge_and_close_is_only_for_tasks(hub: Hub, agent: ScriptedAgent) -> None:
    with pytest.raises(HubError, match="for tasks Usher started, and alpha is not one"):
        hub.send("alpha", "merge and close")
    assert agent.sent == [] and not hub.is_working("alpha")

    hub.send("alpha", "fix it")
    await hub.drain()
    [card_id] = open_cards(hub, "alpha")
    with pytest.raises(HubError, match="for tasks Usher started"):
        hub.act(card_id, Action.REPLY, "merge and close")
    assert card_row(hub.store, card_id).state is CardState.OPEN  # kept, to write again


async def test_other_words_about_merging_go_to_the_session_as_they_are(
    hub: Hub, agent: ScriptedAgent
) -> None:
    _, name, task, card_id = await a_task_with_work(hub)
    hub.act(card_id, Action.REPLY, "merge and close it tomorrow")
    await hub.drain()
    assert agent.sent[-1].prompt == "merge and close it tomorrow"
    assert task.exists() and open_cards(hub, name)


async def test_merge_and_close_goes_on_through_a_restart(
    hub: Hub, agent: ScriptedAgent, store: Store, projects: list[ProjectConfig]
) -> None:
    """The session ran on in its relay while the hub restarted: when its turn
    ends, the new hub checks the merge and closes the task."""
    repo, name, task, card_id = await a_task_with_work(hub)
    agent.then(waits(asyncio.Event()))
    hub.act(card_id, Action.REPLY, "merge and close")
    await until(lambda: agent.sent[-1].prompt.startswith("Merge and close:"))
    await hub.shutdown()

    hub2, agent2 = restart(store, projects, running_on=[task])
    await hub2.reattach()
    run_git(repo, "merge", "-q", "--no-ff", "-m", "Merge", "fix-login-bug")
    [session] = agent2.sessions
    await session.listener.turn_ended(TurnResult(session.session_id, MERGED, False))
    await hub2.drain()
    assert not task.exists() and name not in hub2.names


async def test_merge_and_close_cut_off_by_a_restart_keeps_the_task(
    hub: Hub, agent: ScriptedAgent, store: Store, projects: list[ProjectConfig]
) -> None:
    _, name, task, card_id = await a_task_with_work(hub)
    agent.then(waits(asyncio.Event()))
    hub.act(card_id, Action.REPLY, "merge and close")
    await until(lambda: agent.sent[-1].prompt.startswith("Merge and close:"))
    await hub.shutdown()

    hub2, _ = restart(store, projects)  # the session did not run on
    [card_id] = open_cards(hub2, name)
    assert '"Merge and close" was cut off with it' in card_row(store, card_id).body
    assert store.setting("closing") is None and task.exists()


async def test_a_merge_and_close_turn_ending_as_the_hub_stops_keeps_its_reply(
    hub: Hub, agent: ScriptedAgent, store: Store, projects: list[ProjectConfig]
) -> None:
    """The hub has begun stopping, and no longer waits for a check it would
    start: the reply comes as a card at once, and the task is kept."""
    repo, name, task, card_id = await a_task_with_work(hub)
    agent.then(waits(asyncio.Event()))
    hub.act(card_id, Action.REPLY, "merge and close")
    await until(lambda: agent.sent[-1].prompt.startswith("Merge and close:"))
    run_git(repo, "merge", "-q", "--no-ff", "-m", "Merge", "fix-login-bug")
    hub.stopping = True
    session = agent.sent[-1].session
    await session.listener.turn_ended(TurnResult(session.session_id, MERGED, False))
    await hub.shutdown()

    assert task.exists() and store.setting("closing") is None
    [card_id] = open_cards(hub, name)
    body = card_row(store, card_id).body
    assert body.startswith("Merged fix-login-bug into main; the checks pass.")
    assert "while checking the merge" in body
    hub2, _ = restart(store, projects, running_on=[task])
    assert open_cards(hub2, name) == [card_id]  # nothing more to say


@pytest.mark.parametrize("ran_on", [True, False])
async def test_a_merge_check_cut_off_by_a_restart_keeps_the_task(
    hub: Hub, store: Store, projects: list[ProjectConfig], ran_on: bool
) -> None:
    """The turn had ended, and the hub stopped while checking the merge. Its
    session idles on in its relay, or not: either way the task is kept, its
    card says so, and the next turn is not taken for the merge's."""
    repo, name, task, card_id = await a_task_with_work(hub)
    await hub.shutdown()
    store.set_setting("closing", [name])  # as the stopped hub left it

    hub2, agent2 = restart(store, projects, running_on=[task] if ran_on else [])
    await hub2.reattach()
    assert store.setting("closing") is None
    [card_id] = open_cards(hub2, name)
    assert "while checking the merge" in card_row(store, card_id).body

    agent2.then(merges(repo, MERGED))
    hub2.act(card_id, Action.REPLY, "carry on")
    await hub2.drain()
    assert task.exists() and name in hub2.names and open_cards(hub2, name)


# "Usher may send"

USHER = "[Sent by the usher agent.]"  # a heading, as USHER_SENT is


async def test_usher_may_send_on_a_task_lasts_until_it_ends_or_its_time(
    hub: Hub, store: Store, config_path: Path
) -> None:
    make_repo(hub.project("alpha").path)
    task = await hub.start_task("alpha", "add CSV export")
    await hub.drain()
    assert hub.may_send(task) is None and hub.grants() == {}
    grant = hub.grant_send(task, by="usher", why="the user said so")
    assert (grant.project, grant.until, grant.lasting, grant.task) == (task, None, False, True)
    assert grant.span(hub.clock()) == "until the task ends"
    assert hub.may_send(task) == grant
    assert hub.may_send("alpha") is None  # a task's mark covers no other
    assert "usher_may_send =" not in text_of(config_path)  # kept in the hub's database
    assert {v.project.name: v.grant for v in hub.overview()}[task] == grant
    # A later grant takes the place of the one before; a timed one is gone
    # once its time is up.
    timed = hub.grant_send(task, 30)
    assert timed.until is not None and hub.may_send(task) == timed
    cast(Clock, hub.clock).now += 31 * 60
    assert hub.may_send(task) is None
    with pytest.raises(HubError, match="minutes above 0"):
        hub.grant_send(task, 0)
    hub.grant_send(task)
    await hub.discard_task(task)
    assert store.setting("usher_may_send") is None  # it ends with the task
    granted = [e.payload for e in store.events(task) if e.type == "send_granted"]
    assert [(g["by"], g["why"]) for g in granted] == [
        ("usher", "the user said so"),
        ("you", ""),
        ("you", ""),
    ]


async def test_usher_may_send_on_a_repo_covers_its_tasks_and_lasts_in_usher_toml(
    hub: Hub, store: Store, config_path: Path, projects: list[ProjectConfig]
) -> None:
    make_repo(hub.project("alpha").path)
    task = await hub.start_task("alpha", "add CSV export")
    await hub.drain()
    grant = hub.grant_send("alpha")
    assert (grant.lasting, grant.span(hub.clock())) == (
        True,
        "until taken back, kept in usher.toml",
    )
    assert [p.usher_may_send for p in load_config(config_path).projects] == [True, False]
    assert hub.may_send("alpha") == grant and hub.may_send(task) == grant  # as the focus does
    assert hub.may_send("beta") is None
    assert {v.project.name: v.grant for v in hub.overview()} == {
        "alpha": grant,
        "beta": None,
        task: grant,
    }
    # A task covered by its repo's mark is not taken out of it alone.
    with pytest.raises(HubError, match="on its repo, alpha: take that back instead"):
        hub.revoke_send(task)
    with pytest.raises(HubError, match="not marked"):
        hub.revoke_send("beta")

    # A hub started on usher.toml as it is now has it still.
    loaded = load_config(config_path)
    again = Hub(
        store,
        ScriptedAgent(),
        [p.name for p in loaded.projects],
        clock=Clock(),
        config=config_path,
        may_send=[p.name for p in loaded.projects if p.usher_may_send],
    )
    again.recover()
    assert again.may_send(task) == grant
    again.revoke_send("alpha", by="usher")
    assert again.may_send("alpha") is None and again.may_send(task) is None
    assert "usher_may_send =" not in text_of(config_path)
    assert store.events("alpha")[-1].type == "send_revoked"
    # For a while: in the hub's database, and usher.toml is left alone.
    timed = again.grant_send("alpha", 60)
    assert not timed.lasting and "usher_may_send =" not in text_of(config_path)
    # With no usher.toml, a repo's lasting mark is kept in the database.
    bare = Hub(store, ScriptedAgent(), [p.name for p in projects], clock=Clock())
    assert bare.grant_send("beta").span(0) == "until taken back"
    assert bare.may_send("beta") is not None


async def test_what_the_usher_agent_sends_answers_no_card(hub: Hub, agent: ScriptedAgent) -> None:
    """A message the usher agent sends with no click goes to the session
    after its heading, but the card waiting stays for you: the session's
    next reply joins it, in its place in the queue."""
    hub.send("alpha", "fix it")
    await hub.drain()
    [card] = hub.queue()
    assert hub.send("alpha", "Also update the docs.", heading=USHER) is False
    await hub.drain()
    assert agent.sent[-1].prompt == f"{USHER}\n\nAlso update the docs."
    assert project_row(hub.store, "alpha").last_instruction == "Also update the docs."
    assert card_row(hub.store, card.id).state is CardState.CLOSED  # folded, not answered
    [joined] = hub.queue()
    assert joined.body == f"echo: fix it{MERGE_RULE}echo: {USHER}\n\nAlso update the docs."
    assert joined.created_at == card.created_at


async def test_what_the_usher_agent_sends_to_a_working_session_is_held_with_its_heading(
    hub: Hub, agent: ScriptedAgent, store: Store
) -> None:
    release, then = asyncio.Event(), asyncio.Event()
    agent.then(waits(release)).then(waits(then))
    hub.send("alpha", "a")
    await until(lambda: agent.sent)
    assert hub.send("alpha", "b", heading=USHER) is True
    [held] = hub.held("alpha")
    assert (held.text, held.heading) == ("b", USHER)
    assert store.events("alpha")[-1].payload == {"text": "b", "by": "usher"}
    release.set()
    await until(lambda: len(agent.sent) == 2)
    # Held alone, it goes headed when the turn ends, and the turn's card stays.
    assert agent.sent[-1].prompt == f"{USHER}\n\nb"
    [card] = store.open_cards("alpha")
    assert card.body == "done: a"
    # Held with yours, it keeps its heading, and yours answers the card.
    hub.send("alpha", "c", heading=USHER)
    hub.act(card.id, Action.REPLY, "d")
    then.set()
    await hub.drain()
    assert agent.sent[-1].prompt == f"{USHER}\n\nc{MERGE_RULE}d"
    answered = card_row(store, card.id)
    assert (answered.state, answered.answer) == (CardState.ANSWERED, "d")
    assert project_row(store, "alpha").last_instruction == f"c{MERGE_RULE}d"
