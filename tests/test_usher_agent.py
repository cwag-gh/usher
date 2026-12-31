"""The usher agent, with a scripted brain that calls its tools as a model would."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
import socket
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from claude_agent_sdk import ClaudeAgentOptions, ResultError
from claude_agent_sdk.types import PermissionResultAllow, ToolPermissionContext

from usher import memory, recall, timers, views
from usher.agent import USHER_PROMPT, USHER_SENT, Image
from usher.cards import Action
from usher.config import load_config
from usher.hub import Hub, HubError
from usher.push import PushOffer
from usher.update import Updates
from usher.usher_agent import (
    BRIEF,
    CHAT_PAGE,
    COMPACT_WINDOW,
    CUT_OFF,
    CUT_OFF_AFTER_DOING,
    HELD,
    HELD_GRANT,
    HELD_WAKE,
    LOST,
    MAX_STEPS,
    MEMORY_SAME,
    WEB_YES,
    ChatImage,
    SdkBrain,
    SessionLost,
    Tool,
    TurnListener,
    UsherAgent,
    refused_fetch,
    sent_to,
    started_task,
    turn_message,
)
from usher.web import create_app
from usher.webleave import asks_for_web, says_yes

from conftest import (
    Clock,
    ScriptedAgent,
    ScriptedBrain,
    commit,
    git_out,
    make_origin,
    make_repo,
    reading,
    run_git,
    said,
    until,
    waits,
)

pytestmark = pytest.mark.anyio
HX = {"HX-Request": "true"}


@pytest.fixture
def brain() -> ScriptedBrain:
    return ScriptedBrain()


@pytest.fixture
def usher(hub: Hub, brain: ScriptedBrain, tmp_path: Path) -> UsherAgent:
    return UsherAgent(hub, brain, memory=tmp_path / "usher.memory.md")


async def web_allowed(usher: UsherAgent) -> None:
    """The user lets the agent use the web today, in a message of its own."""
    usher.say("You may search the web today.")
    await usher.drain()
    assert usher.web_allowed


async def test_the_memory_goes_in_full_only_when_the_model_has_not_had_it(
    hub: Hub, usher: UsherAgent, brain: ScriptedBrain
) -> None:
    """In full to a new model session, once it changed, and after a
    compaction; else a line saying it is as the model had it, since the
    conversation goes on for days and a copy with every message would fill
    it to compaction sooner."""

    async def say(text: str) -> str:
        usher.say(text)
        await usher.drain()
        return brain.asked[-1][0]

    assert (await say("one")).startswith("<memory>\n# Memory\n")  # a new session
    assert (await say("two")).startswith(MEMORY_SAME)
    usher.set_memory(memory.seed("Short answers."))  # the user, on its page
    assert "- Short answers." in (await say("three")).split("</memory>")[0]
    assert (await say("four")).startswith(MEMORY_SAME)

    async def compacts(prompt: str) -> str:
        brain.compact()  # the CLI compacted the conversation in this turn
        return "Noted."

    brain.script.append(compacts)
    assert (await say("five")).startswith(MEMORY_SAME)
    assert (await say("six")).startswith("<memory>\n# Memory\n")  # its copy was summed up
    usher.new_chat()
    assert (await say("seven")).startswith("<memory>\n# Memory\n")  # a new session again


async def test_it_reads_a_compacted_sessions_latest_turns(
    hub: Hub, usher: UsherAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The turns the user means, from before the compaction too, which is a
    line without its summary: that alone could fill what the tool returns."""
    entries: list[views.Entry] = [
        views.Said("user", "one"),
        views.Said("user", "two"),
        views.Said("assistant", "did two"),
        views.Compaction("A long summary."),
        views.Said("user", "three"),
    ]
    monkeypatch.setattr(views, "transcript", reading(entries))
    hub.store.set_session_id("alpha", "s-1")
    tools = usher._tools()  # pyright: ignore[reportPrivateUsage]
    [tool] = [t for t in tools if t.name == "read_transcript"]
    assert (await tool.run({"project": "alpha", "turns": 2})).splitlines() == [
        "The user: two",
        "Agent: did two",
        "  · (its conversation was compacted here)",
        "---",
        "The user: three",
        "---",
    ]


class Forgetful(ScriptedBrain):
    """A brain whose CLI no longer has the conversation it is asked to
    resume, once `lose` is set, as after its transcript was cleaned up."""

    lose = False

    async def ask(
        self,
        prompt: str,
        session_id: str | None,
        tools: Sequence[Tool],
        images: Sequence[ChatImage] = (),
        listener: TurnListener | None = None,
    ) -> tuple[str, str | None]:
        if self.lose and session_id is not None:
            self.asked.append((prompt, session_id))
            raise SessionLost(session_id)
        return await super().ask(prompt, session_id, tools, images, listener)


async def test_a_session_that_cannot_be_resumed_is_begun_anew(hub: Hub, tmp_path: Path) -> None:
    """The CLI says "No conversation found with session ID" as it starts
    (checked on 2026-12-23, before any model call): rather than fail every
    message until a new chat, it begins a new model session in the same
    chat, with its memory in full, says so in a line, and answers."""
    brain = Forgetful()
    usher = UsherAgent(hub, brain, memory=tmp_path / "usher.memory.md")
    usher.say("one")
    await usher.drain()
    brain.lose = True
    usher.say("two")
    await usher.drain()
    (lost, session), (again, fresh) = brain.asked[-2:]
    assert session == "s-usher" and lost.startswith(MEMORY_SAME)
    assert fresh is None and again.startswith("<memory>\n# Memory\n")
    assert said(usher)[-3:] == [("you", "two"), ("note", LOST), ("usher", "Noted.")]
    brain.lose = False
    usher.say("three")
    await usher.drain()
    assert brain.asked[-1][1] == "s-usher" and brain.asked[-1][0].startswith(MEMORY_SAME)


async def test_it_sets_a_model_when_asked_and_holds_it_after_the_web(
    hub: Hub, usher: UsherAgent, brain: ScriptedBrain
) -> None:
    """The user, 2026-12-23: "I don't want to have to specify newer models
    all the time." The agent sees each project's model, sets one when asked,
    with a line in the chat; after a page, it is proposed instead."""

    async def sets(prompt: str) -> str:
        assert "weight 1; test-model; active" in prompt  # each project's model
        await usher.call("set_model", {"project": "alpha", "model": "sonnet"})
        return "alpha is on sonnet."

    brain.script.append(sets)
    usher.say("put alpha on sonnet")
    await usher.drain()
    assert hub.project("alpha").model == "sonnet"
    assert ("tool", "Set alpha's model to sonnet.") in said(usher)

    await web_allowed(usher)

    async def reads(prompt: str) -> str:
        assert brain.read("WebSearch", "best model for refactoring") is None
        return "Fable, by most accounts."

    async def held(prompt: str) -> str:
        told = await usher.call("set_model", {"project": "beta", "model": "fable"})
        assert told.startswith("Not done: proposed instead")
        return "It waits for your click."

    brain.script += [reads, held]
    usher.say("search the web for the best model for refactoring")
    await usher.drain()
    usher.say("put beta on it")  # asks no web: what the page said waits for a click
    await usher.drain()
    [p] = [r for r in usher.rows() if r.role == "proposal" and r.payload.get("kind") == "model"]
    assert hub.project("beta").model == "test-model"
    assert (await usher.accept(p.id)).startswith("beta is on fable now")
    assert hub.project("beta").model == "fable"


async def test_it_sees_where_things_stand_and_sets_the_focus(
    hub: Hub, usher: UsherAgent, brain: ScriptedBrain
) -> None:
    hub.send("alpha", "fix the login bug")
    await hub.drain()

    async def stay(prompt: str) -> str:
        assert prompt.startswith("<memory>\n# Memory\n") and "\n<usher_state>\n" in prompt
        assert "The queue, next card first:" in prompt
        assert "alpha" in prompt and "Since your last turn:" in prompt
        await usher.call("set_focus", {"project": "alpha", "minutes": 60, "why": "The user asked"})
        return "Staying on alpha for an hour."

    brain.script.append(stay)
    usher.say("stay on alpha for an hour")
    assert usher.busy
    await usher.drain()
    focus = hub.focus()
    assert focus is not None and (focus.project, focus.by, focus.why) == (
        "alpha",
        "usher",
        "The user asked",
    )
    roles = [role for role, _ in said(usher)]
    assert roles == ["you", "tool", "usher"]
    assert said(usher)[1][1].startswith("Staying on alpha until ")
    # The next turn goes to the same session, and is told only what is new.
    usher.say("thanks")
    await usher.drain()
    assert brain.asked[-1][1] == "s-usher"
    assert "Since your last turn:" not in brain.asked[-1][0]


async def test_it_sets_weights_and_cards_aside_and_remembers(
    hub: Hub, usher: UsherAgent, brain: ScriptedBrain
) -> None:
    hub.send("alpha", "a")
    await hub.drain()
    [card] = hub.queue()

    async def act(prompt: str) -> str:
        await usher.call("set_weight", {"project": "beta", "weight": 5, "why": "it matters more"})
        await usher.call("not_now", {"card_id": card.id, "minutes": 60, "why": "in a meeting"})
        old = "## Preferences\n"
        await usher.call("remember", {"old": old, "new": old + "- Mornings are for alpha.\n"})
        return "Done."

    brain.script.append(act)
    usher.say("beta matters more; park alpha's card for an hour; mornings are for alpha")
    await usher.drain()
    assert hub.project("beta").weight == 5
    assert [c.id for c in hub.parked()] == [card.id]
    assert "## Preferences\n- Mornings are for alpha.\n" in (usher.memory() or "")
    weight = [e for e in hub.store.events("beta") if e.type == "weight_changed"]
    assert weight[-1].payload == {"weight": 5, "by": "usher", "why": "it matters more"}
    usher.say("thanks")
    await usher.drain()
    assert "- Mornings are for alpha." in brain.asked[-1][0]  # its memory, with every message


async def test_it_brings_back_a_card_but_not_one_the_focus_holds(
    hub: Hub, usher: UsherAgent, brain: ScriptedBrain
) -> None:
    hub.send("alpha", "a")
    hub.send("beta", "b")
    await hub.drain()
    beta, alpha = [c.id for c in hub.queue()]  # beta outweighs alpha

    # Held while alpha is in focus, and the agent is told so; skipped, it can
    # bring it back once the focus is over.
    hub.set_focus("alpha", minutes=30)
    assert [c.id for c in hub.queue()] == [alpha]
    state = usher.snapshot()
    assert "Other projects' cards are held until then." in state
    assert f"Held until the focus ends:\n- card {beta}, beta." in state
    hub.clear_focus()
    hub.act(beta, Action.SKIP)

    async def bring(prompt: str) -> str:
        await usher.call("bring_back", {"card_id": beta})
        return "Back in the queue."

    brain.script.append(bring)
    usher.say("bring beta's card back")
    await usher.drain()
    assert [c.id for c in hub.queue()] == [beta, alpha]
    assert "Held until" not in usher.snapshot()
    unskipped = [e.payload for e in hub.store.events("beta") if e.type == "card_unskipped"]
    assert unskipped == [{"card": beta, "by": "usher"}]

    # Set aside until tomorrow: the agent is told the day too.
    hub.snooze(alpha, 24 * 60)
    [parked] = hub.parked()
    assert parked.snoozed_until is not None
    assert (
        f"- card {alpha}, alpha: back at {views.clock(parked.snoozed_until)}." in usher.snapshot()
    )


async def test_what_acts_on_a_session_waits_for_chris(
    hub: Hub, usher: UsherAgent, brain: ScriptedBrain, agent: ScriptedAgent
) -> None:
    async def propose(prompt: str) -> str:
        await usher.call(
            "propose_instruction",
            {"project": "alpha", "instruction": "Run the tests.", "why": "they were red"},
        )
        await usher.call(
            "propose_task", {"project": "beta", "instruction": "Add CSV export", "why": ""}
        )
        with pytest.raises(HubError, match="a repo, not a task"):
            await usher.call("propose_finish", {"task": "alpha", "why": ""})
        return "Here are two things to start."

    brain.script.append(propose)
    usher.say("what next?")
    await usher.drain()
    send, task = [r for r in usher.rows() if r.role == "proposal"]
    assert agent.sent == []  # nothing goes to a session on its own
    assert (send.payload["kind"], send.payload["status"]) == ("send", "open")

    result = await usher.accept(send.id, "Run the tests, then commit.")
    assert result == "Sent to alpha."
    await hub.drain()
    assert [s.prompt for s in agent.sent] == [
        "Run the tests, then commit."
    ]  # as the user edited it
    with pytest.raises(HubError, match="already dealt with"):
        await usher.accept(send.id)
    usher.dismiss(task.id)
    assert hub.store.chat_row(task.id).payload["status"] == "dismissed"  # pyright: ignore[reportOptionalMemberAccess]


async def test_a_proposal_clicked_twice_is_done_once(
    hub: Hub, usher: UsherAgent, brain: ScriptedBrain
) -> None:
    """The second click comes while the first still makes the worktree."""
    make_repo(hub.project("alpha").path)

    async def propose(prompt: str) -> str:
        args = {"project": "alpha", "instruction": "Fix it.", "why": "broken"}
        await usher.call("propose_task", args)
        return "Proposed."

    brain.script.append(propose)
    usher.say("what next?")
    await usher.drain()
    [row] = [r for r in usher.rows() if r.role == "proposal"]
    first = asyncio.create_task(usher.accept(row.id))
    await asyncio.sleep(0)
    with pytest.raises(HubError, match="already dealt with"):
        await usher.accept(row.id)
    with pytest.raises(HubError, match="already dealt with"):
        usher.dismiss(row.id)
    assert (await first).startswith("Started ")
    assert len([p for p in hub.projects() if p.repo]) == 1
    await hub.drain()  # git still runs as its first message goes


async def test_a_message_proposed_to_a_working_session_is_queued(
    hub: Hub, usher: UsherAgent, brain: ScriptedBrain, agent: ScriptedAgent
) -> None:
    """Sent while the session works, it waits for the turn's end; the agent
    sees it queued, and what the session is doing."""
    release = asyncio.Event()

    async def works(prompt: str, listener: Any) -> str:
        await listener.activity("Bash: Run the test suite")
        await release.wait()
        return "done"

    agent.then(works)
    hub.send("alpha", "fix it")

    async def propose(prompt: str) -> str:
        await usher.call(
            "propose_instruction",
            {"project": "alpha", "instruction": "Also update the docs.", "why": ""},
        )
        return "Proposed."

    brain.script.append(propose)
    usher.say("tell alpha to update the docs")
    await usher.drain()
    [send] = [r for r in usher.rows() if r.role == "proposal"]
    assert await usher.accept(send.id) == "Queued for alpha: it goes when its turn ends."
    state = usher.snapshot()
    assert "Doing now: Bash: Run the test suite." in state
    assert 'Queued for it, until its turn ends: "Also update the docs."' in state
    release.set()
    await hub.drain()
    assert [s.prompt for s in agent.sent] == ["fix it", "Also update the docs."]


async def test_it_sends_with_no_click_only_to_a_session_marked_usher_may_send(
    hub: Hub, usher: UsherAgent, brain: ScriptedBrain, agent: ScriptedAgent
) -> None:
    """The user marks a session "usher may send" through the agent; then it
    sends what they ask it to pass on at once, headed as its own, each
    message a line in the chat that links the session. Every other session
    stays propose-only."""
    told: list[str] = []

    async def refused(prompt: str) -> str:
        with pytest.raises(HubError, match='alpha is not marked "usher may send"'):
            await usher.call("send_instruction", {"project": "alpha", "instruction": "Go on."})
        return "I can only propose that."

    brain.script.append(refused)
    usher.say("tell alpha to go on")
    await usher.drain()
    assert agent.sent == []

    async def grant(prompt: str) -> str:
        told.append(await usher.call("grant_send", {"project": "alpha", "why": "you said so"}))
        message = {"project": "alpha", "instruction": "Also update the docs."}
        told.append(await usher.call("send_instruction", message))
        return "Passed on."

    brain.script.append(grant)
    usher.say("you can send to alpha directly; tell it to update the docs too")
    await usher.drain()
    await hub.drain()
    assert told == [
        "Done: you may send to alpha and its tasks (send_instruction), until taken back, "
        "kept in usher.toml. The chat shows the user a line for it; the overview marks it, "
        "where they can take it back.",
        "Sent to alpha. The chat shows the user a line with what was sent.",
    ]
    assert [s.prompt for s in agent.sent] == [f"{USHER_SENT}\n\nAlso update the docs."]
    assert hub.project("alpha").last_instruction == "Also update the docs."  # as it was
    assert said(usher)[-3:] == [
        (
            "tool",
            'Marked alpha and its tasks "usher may send", until taken back, kept in '
            "usher.toml: you said so",
        ),
        ("tool", "Sent to alpha: Also update the docs."),
        ("usher", "Passed on."),
    ]
    assert sent_to(usher.rows()[-2]) == "alpha"
    assert 'Marked "usher may send", until taken back, kept in usher.toml: you may send to it' in (
        usher.snapshot()
    )
    # Its card stays for the user: the session's reply joins it.
    [card] = hub.queue()
    assert card.body == f"echo: {USHER_SENT}\n\nAlso update the docs."

    async def never(prompt: str) -> str:
        with pytest.raises(HubError, match="propose_finish"):
            await usher.call(
                "send_instruction", {"project": "alpha", "instruction": "Merge and close"}
            )
        with pytest.raises(HubError, match="not marked"):
            await usher.call("send_instruction", {"project": "beta", "instruction": "Hi."})
        told.append(await usher.call("revoke_send", {"project": "alpha"}))
        with pytest.raises(HubError, match="not marked"):
            await usher.call("send_instruction", {"project": "alpha", "instruction": "Go on."})
        return "Taken back."

    brain.script.append(never)
    usher.say("stop sending to alpha")
    await usher.drain()
    assert told[-1] == "Done: what you would send it is proposed again."
    assert hub.may_send("alpha") is None and len(agent.sent) == 1
    assert said(usher)[-2] == ("tool", 'alpha is no longer marked "usher may send".')


async def test_what_it_sends_to_a_working_session_is_queued(
    hub: Hub, usher: UsherAgent, brain: ScriptedBrain, agent: ScriptedAgent
) -> None:
    make_repo(hub.project("alpha").path)
    task = await hub.start_task("alpha", "add CSV export")
    await hub.drain()
    release = asyncio.Event()
    agent.then(waits(release))
    hub.send(task, "and a header row")
    hub.grant_send(task, 60)

    async def send(prompt: str) -> str:
        assert 'Marked "usher may send", until ' in prompt
        message: dict[str, Any] = {"project": task, "instruction": "Quote the commas."}
        return await usher.call("send_instruction", message)

    brain.script.append(send)
    usher.say(f"tell {task} to quote the commas")
    await usher.drain()
    assert said(usher)[-1] == (
        "usher",
        f"Queued for {task}: it goes when its turn ends. The chat shows the user a line with "
        "what was sent.",
    )
    assert said(usher)[-2] == ("tool", f"Queued for {task}, until its turn ends: Quote the commas.")
    assert usher.rows()[-2].payload["queued"] is True
    assert 'Queued for it by you, until its turn ends: "Quote the commas."' in usher.snapshot()
    release.set()
    await hub.drain()
    sent = [s.prompt for s in agent.sent if s.spec.cwd == hub.project(task).path]
    assert sent[-1] == f"{USHER_SENT}\n\nQuote the commas."
    # A task's mark, by the minutes given, goes with its time.
    later(hub, 3601)
    assert hub.may_send(task) is None


async def test_a_timer_or_the_web_marks_no_session_usher_may_send(
    hub: Hub, usher: UsherAgent, brain: ScriptedBrain, agent: ScriptedAgent
) -> None:
    """The mark lets the agent send with no click, so only the user's word
    gives it: a timer's turn proposes it, and once the chat has read the web,
    so does every send, as start_task does."""
    told: list[str] = []
    await usher.call(
        "set_timer", {"text": "Let yourself send to beta.", "minutes": 30, "wake": True}
    )

    async def woken(prompt: str) -> str:
        told.append(await usher.call("grant_send", {"project": "beta", "minutes": 90}))
        return "Proposed."

    brain.script.append(woken)
    later(hub, 1800)
    usher.tick()
    await usher.drain()
    assert told[-1].startswith("Not marked: proposed instead")
    assert hub.may_send("beta") is None
    [proposal] = [r for r in usher.rows() if r.role == "proposal"]
    assert (proposal.payload["kind"], proposal.payload["why"]) == ("grant", HELD_GRANT)
    assert (await usher.accept(proposal.id)).startswith('Marked beta "usher may send", until ')
    grant = hub.may_send("beta")
    assert grant is not None and grant.until is not None

    async def read(prompt: str) -> str:
        assert brain.read("WebFetch", "https://example.com/post") is None
        told.append(
            await usher.call("send_instruction", {"project": "beta", "instruction": "Do X."})
        )
        told.append(await usher.call("grant_send", {"project": "alpha"}))
        return "Each waits for your click."

    await web_allowed(usher)
    brain.script.append(read)
    usher.say("pass what that post says on to beta")
    await usher.drain()
    assert all(t.startswith("Not done: proposed instead") for t in told[-2:])
    assert agent.sent == [] and hub.may_send("alpha") is None
    send, mark = [r for r in usher.rows() if r.role == "proposal"][1:]
    assert [(r.payload["kind"], r.payload["why"]) for r in (send, mark)] == [
        ("send", HELD),
        ("grant", HELD),
    ]
    # A message the user sends by their click is theirs, and not headed.
    assert await usher.accept(send.id, "Do X, carefully.") == "Sent to beta."
    await hub.drain()
    assert [s.prompt for s in agent.sent] == ["Do X, carefully."]


async def test_it_starts_a_task_chris_asks_for_and_links_it(
    hub: Hub, usher: UsherAgent, brain: ScriptedBrain, agent: ScriptedAgent
) -> None:
    make_repo(hub.project("alpha").path)
    told: list[str] = []  # what start_task tells the model

    async def start(prompt: str) -> str:
        told.append(
            await usher.call("start_task", {"project": "alpha", "instruction": "Add CSV export"})
        )
        return "Told to add CSV export."

    brain.script.append(start)
    usher.say("start a task in alpha to add CSV export")
    await usher.drain()
    await hub.drain()
    name = hub.names[-1]
    task = hub.project(name)
    assert (task.repo, task.worktree) == ("alpha", True)
    # As the Start button does: its own session, sent the instruction, but
    # headed as the usher agent's, since the user did not read it; the
    # overview shows the instruction as it was.
    sent = [s.prompt for s in agent.sent if s.spec.cwd == task.path]
    assert sent == [f"{USHER_SENT}\n\nAdd CSV export"]
    assert task.last_instruction == "Add CSV export"
    assert USHER_SENT.split(",")[0] in USHER_PROMPT  # sessions are told what it means
    assert told == [
        f"Started {name}, a task of alpha on branch {task.branch}. "
        "The chat shows the user a line that links it; do not link it again."
    ]
    # No proposal and no click: a line that says so and links it (by the
    # task's name, in its payload), then the reply as written.
    assert said(usher) == [
        ("you", "start a task in alpha to add CSV export"),
        ("tool", f"Started {name}."),
        ("usher", "Told to add CSV export."),
    ]
    assert [started_task(r) for r in usher.rows()] == [None, name, None]
    # The repo's own session, idle beside its task: the agent sees it, to
    # send it work.
    where = views.home_path(hub.project("alpha").path)
    assert f"- alpha, repo in {where}, on main: idle;" in usher.snapshot()

    # A refusal starts nothing, and says nothing in the chat.
    async def refused(prompt: str) -> str:
        await usher.call("start_task", {"project": "alpha", "instruction": "Fix the login bug"})
        with pytest.raises(HubError, match="not in a git repository"):
            await usher.call("start_task", {"project": "beta", "instruction": "Add a page"})
        return "On it."

    brain.script.append(refused)
    usher.say("and one to fix the login bug; and one in beta to add a page")
    await usher.drain()
    second = hub.names[-1]
    assert second != name and hub.project(second).repo == "alpha"
    assert said(usher)[-2:] == [("tool", f"Started {second}."), ("usher", "On it.")]

    # A turn that fails after starting one has its line, and link, all the same.
    async def fail(prompt: str) -> str:
        await usher.call("start_task", {"project": "alpha", "instruction": "Write the docs"})
        raise RuntimeError("connection lost")

    brain.script.append(fail)
    usher.say("and one to write the docs")
    await usher.drain()
    third = hub.names[-1]
    assert said(usher)[-2:] == [
        ("tool", f"Started {third}."),
        ("note", "The usher agent could not answer: connection lost"),
    ]
    assert started_task(usher.rows()[-2]) == third


SHOT = Image("image/png", b"\x89PNG-shot")
OTHER = Image("image/jpeg", b"\xff\xd8-other")


async def test_images_posted_in_the_chat_reach_it_and_the_task_it_starts(
    hub: Hub, usher: UsherAgent, brain: ScriptedBrain, agent: ScriptedAgent
) -> None:
    """A screenshot pasted in the chat reaches the agent, numbered, and goes
    on with the instruction of the task it starts for it."""
    make_repo(hub.project("alpha").path)
    told: list[str] = []

    async def start(prompt: str) -> str:
        [posted] = brain.images[-1]
        told.append(
            await usher.call(
                "start_task",
                {
                    "project": "alpha",
                    "instruction": "Fix the layout the screenshot shows",
                    "images": [posted.number],
                },
            )
        )
        return "Started a task for it."

    brain.script.append(start)
    asked = usher.say("start a task in alpha to fix this", [SHOT])
    await usher.drain()
    await hub.drain()
    [posted] = brain.images[-1]
    assert posted.image == SHOT
    assert brain.asked[-1][0].endswith("</usher_state>\n\nstart a task in alpha to fix this")
    you = hub.store.chat_row(asked)
    assert you is not None and you.payload == {"images": [posted.number]}
    name = hub.names[-1]
    task = hub.project(name)
    [sent] = [s for s in agent.sent if s.spec.cwd == task.path]
    assert (sent.prompt, sent.images) == (
        f"{USHER_SENT}\n\nFix the layout the screenshot shows",
        (SHOT,),
    )
    assert told == [
        f"Started {name}, a task of alpha on branch {task.branch}, sent image "
        f"{posted.number} with its instruction. The chat shows the user a line that "
        "links it; do not link it again."
    ]
    line = usher.rows()[-2]
    assert (started_task(line), line.payload["images"]) == (name, [posted.number])

    # An image alone is a message too; nothing at all is not.
    usher.say("", [OTHER])
    await usher.drain()
    assert brain.asked[-1][0].endswith("</usher_state>")
    assert [p.image for p in brain.images[-1]] == [OTHER]
    with pytest.raises(HubError, match="Write something first"):
        usher.say(" ", [])

    # Only images posted in this chat can be passed on.
    async def wrong(prompt: str) -> str:
        with pytest.raises(HubError, match="There is no image 999 in this chat"):
            await usher.call(
                "propose_instruction",
                {"project": "alpha", "instruction": "Look", "why": "", "images": [999]},
            )
        return "No such image."

    usher.new_chat()
    brain.script.append(wrong)
    usher.say("send alpha image 999")
    await usher.drain()

    async def earlier(prompt: str) -> str:
        with pytest.raises(HubError, match=f"There is no image {posted.number} in this chat"):
            await usher.call(
                "start_task",
                {"project": "alpha", "instruction": "Fix it", "images": [posted.number]},
            )
        return "That image was in an earlier chat."

    brain.script.append(earlier)
    usher.say("the screenshot from before")
    await usher.drain()
    assert said(usher)[-1] == ("usher", "That image was in an earlier chat.")


async def test_proposals_carry_images_and_one_can_be_left_out(
    hub: Hub, usher: UsherAgent, brain: ScriptedBrain, agent: ScriptedAgent
) -> None:
    make_repo(hub.project("beta").path)

    async def propose(prompt: str) -> str:
        shot, other = (p.number for p in brain.images[-1])
        await usher.call(
            "propose_instruction",
            {"project": "alpha", "instruction": "See these.", "why": "", "images": [shot, other]},
        )
        await usher.call(
            "propose_task",
            {"project": "beta", "instruction": "Match this design", "why": "", "images": [other]},
        )
        return "Two proposals."

    brain.script.append(propose)
    usher.say("what should alpha and beta do with these?", [SHOT, OTHER])
    await usher.drain()
    shot, other = (p.number for p in brain.images[-1])
    send, task = [r for r in usher.rows() if r.role == "proposal"]
    assert (send.payload["images"], task.payload["images"]) == ([shot, other], [other])
    assert agent.sent == []  # nothing goes until the user clicks

    # The user left the first image out of the message: only the other goes.
    await usher.accept(send.id, "See this one.", [other])
    await hub.drain()
    assert (agent.sent[-1].prompt, agent.sent[-1].images) == ("See this one.", (OTHER,))
    assert hub.store.chat_row(send.id).payload["images"] == [other]  # pyright: ignore[reportOptionalMemberAccess]

    # Left as proposed, all of its images go with the task.
    await usher.accept(task.id)
    await hub.drain()
    started = hub.project(hub.names[-1])
    [sent] = [s for s in agent.sent if s.spec.cwd == started.path]
    assert (sent.prompt, sent.images) == ("Match this design", (OTHER,))


def test_a_turns_images_come_first_each_headed_with_its_number() -> None:
    shot = turn_message("look", [ChatImage(7, SHOT)])["message"]["content"]
    assert shot == [
        {"type": "text", "text": "Image 7:"},
        {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": "iVBORy1zaG90"},
        },
        {"type": "text", "text": "look"},
    ]
    assert turn_message("look")["message"]["content"] == "look"  # no images: text alone


async def test_it_adds_a_repo_the_user_asks_for(
    hub: Hub, usher: UsherAgent, brain: ScriptedBrain, tmp_path: Path, config_path: Path
) -> None:
    (tmp_path / "api").mkdir()
    api = make_repo(tmp_path / "api")
    where = views.home_path(api)
    told: list[str] = []  # what add_repo tells the model

    async def add(prompt: str) -> str:
        told.append(await usher.call("add_repo", {"folder": str(api)}))
        with pytest.raises(HubError, match="already here, as api"):
            await usher.call("add_repo", {"folder": str(api), "name": "api2"})
        return "Added api; send it work from its row."

    brain.script.append(add)
    usher.say(f"add the repo in {api}")
    await usher.drain()
    assert told == [
        f"Added api, a repo in {where}, to usher.toml. Its row is on the overview; "
        "nothing has been sent to its session."
    ]
    # No proposal and no click, as for a task asked for: a line that says so.
    assert said(usher) == [
        ("you", f"add the repo in {api}"),
        ("tool", f"Added the repo api, in {where}."),
        ("usher", "Added api; send it work from its row."),
    ]
    assert "api" in hub.names
    assert [p.name for p in load_config(config_path).projects] == ["alpha", "beta", "api"]
    # It sees the repos' folders, to know what is here already, and the
    # branch each has checked out, where its own session works.
    assert f"- api, repo in {where}, on main: idle;" in usher.snapshot()
    # One added on the overview is news on its next turn.
    (tmp_path / "web").mkdir()
    await hub.add_repo(str(make_repo(tmp_path / "web")))
    assert f"web: repo added, in {tmp_path / 'web'}" in usher.snapshot()


BACKLOG = """\
# Backlog

## Up next

- **Build this.** The user, 2026-12-01: "build it" Soon.

## Needs a decision

Not ordered yet.

- **Think about that.** The user, 2026-12-02: "maybe" To decide.

## Done

- **Did this.** The user, 2026-12-01: "do it" `abc1234`.
"""


def usher_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Usher's main checkout, with BACKLOG, and the worktree the hub's code
    runs from, `usher-run` beside it, whose main checkout the backlog filed
    in is."""
    for who in ("AUTHOR", "COMMITTER"):  # the hub commits as the user does
        monkeypatch.setenv(f"GIT_{who}_NAME", "t")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@t")
    for key, value in {"COUNT": "1", "KEY_0": "commit.gpgsign", "VALUE_0": "false"}.items():
        monkeypatch.setenv(f"GIT_CONFIG_{key}", value)
    (tmp_path / "usher").mkdir()
    repo = make_repo(tmp_path / "usher")
    (repo / "BACKLOG.md").write_text(BACKLOG)
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-qm", "backlog")
    run_git(repo, "worktree", "add", "-q", "--detach", str(tmp_path / "usher-run"))
    return repo


async def test_it_reads_usher_s_backlog_and_files_what_the_user_asks_for(
    hub: Hub, brain: ScriptedBrain, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = usher_repo(tmp_path, monkeypatch)
    usher = UsherAgent(hub, brain, tmp_path / "usher-run")
    # What is staged there stays out of the entry's commit, and staged.
    (repo / "README.md").write_text("changed\n")
    run_git(repo, "add", "README.md")
    told: list[str] = []

    async def file(prompt: str) -> str:
        told.append(await usher.call("read_backlog", {}))
        entry = {"title": "Wider chat.", "said": "the chat\nis too narrow", "note": "Fixed width."}
        told.append(await usher.call("add_to_backlog", entry))
        return "Filed."

    brain.script.append(file)
    usher.say("file this: the chat is too narrow")
    await usher.drain()
    read, filed = told
    assert '"maybe" To decide.' in read
    assert read.endswith("## Done (titles only)\n\n- Did this.\n")  # Done, cut to its titles
    sha = git_out(repo, "rev-parse", "--short", "HEAD")
    assert filed == f'Filed under "Needs a decision" in Usher\'s backlog, committed on main {sha}.'
    day = dt.date.fromtimestamp(hub.clock()).isoformat()
    added = (
        f"- **Wider chat.** The user, {day}, in the usher agent's chat: "
        '"the chat is too narrow" Fixed width.'
    )
    after = BACKLOG.replace('"maybe" To decide.\n', f'"maybe" To decide.\n{added}\n')
    assert (repo / "BACKLOG.md").read_text() == after
    assert git_out(repo, "log", "-1", "--format=%s") == "Backlog: Wider chat"
    assert git_out(repo, "show", "--name-only", "--format=", "HEAD") == "BACKLOG.md"
    assert git_out(repo, "diff", "--cached", "--name-only") == "README.md"
    assert ("tool", "Filed in Usher's backlog: Wider chat.") in said(usher)

    # While Usher's own session has the backlog open, nothing is filed.
    (repo / "BACKLOG.md").write_text(after + "editing\n")
    with pytest.raises(HubError, match="changes not committed yet"):
        await usher.call("add_to_backlog", {"title": "More", "said": "more"})
    assert (repo / "BACKLOG.md").read_text() == after + "editing\n"
    assert git_out(repo, "rev-parse", "--short", "HEAD") == sha
    # A hub that does not know Usher's repo has no backlog.
    with pytest.raises(HubError, match="does not know where Usher's own repo"):
        await UsherAgent(hub, brain).call("read_backlog", {})


def test_what_asks_for_the_web() -> None:
    """A message is the user's leave for the web when it links a page, or
    says to search or look something up on the web or online, or to google
    it; and a short yes answers the agent's question about it."""
    for asks in (
        "search the web for httpx's latest release",
        "Search the web: what changed in Python 3.14?",
        "look up the latest Python release online",
        "review https://example.com/post",
        "google it",
        "Which is faster? Please google that",
        "can you google how uv resolves extras",
        "search google for the talk",
        "look it up on Google",
        "do a web search for usher agents",
        "what's on the web about prompt caching?",
        "find out on the internet when the talk is",
        "you may use the web today",
    ):
        assert asks_for_web(asks), asks
    for not_asks in (
        "start a task in webapp to fix the login bug",
        "check the webapp card",
        "search the alpha transcript for the bug",
        "look up what I said about the junior engineer",
        "is the build online yet",
        # Against the web, not for it: no leave, and the turn's actions stay held.
        "don't use the web for this",
        "answer without using the web",
        "no need to search the web, just start a task in alpha",
        "Never google it.",
        "look at the web ui task",
        "check the web-based form",
        # Google by name, not the verb.
        "start a task in webapp: the Google sign-in is broken",
        "add google calendar to the api",
        "connect it to Google Drive",
        "find the notes on google drive",
        # A link to this machine or its network is no page on the web.
        "see http://localhost:8765/overview",
        "the card at http://127.0.0.1:8765/projects/alpha",
        "http://192.168.1.20:3000/ is up",
        "http://printer.local/status",
    ):
        assert not asks_for_web(not_asks), not_asks
    for yes in ("yes", "Yes please", "ok, go ahead", "sure", "Allowed.", "y"):
        assert says_yes(yes), yes
    for no in (
        "no",
        "not now",
        "yesterday's card",
        "okay so " + "x" * 80,
        "Please don't",
        "ok no, skip it",
        "do it later",
        "sure, but wait",
    ):
        assert not says_yes(no), no


async def test_it_uses_the_web_only_with_the_users_leave(
    hub: Hub,
    brain: ScriptedBrain,
    agent: ScriptedAgent,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The user's rule, 2026-12-23: "If I say to 'search the web' as part of
    the task description, that should be read as permission. Otherwise, ask,
    at most once per day." Without their leave a search or fetch is refused,
    and the agent asks (ask_web); a yes, by its button or in a reply, lets it
    use the web for the rest of the day, as a message that asks for the web
    does. Each search and page is a line in the chat; a fetch refused is too,
    and reads nothing."""
    usher_repo(tmp_path, monkeypatch)
    usher = UsherAgent(hub, brain, tmp_path / "usher-run", memory=tmp_path / "m.md")
    told: list[str | None] = []

    async def wants(prompt: str) -> str:
        assert "The web: not allowed yet today." in prompt
        told.append(brain.read("WebSearch", "httpx release"))
        told.append(await usher.call("ask_web", {"why": "to find httpx's latest release"}))
        told.append(await usher.call("ask_web", {"why": "again"}))
        return "I need the web to find httpx's latest release: allow it below."

    brain.script.append(wants)
    usher.say("which httpx should webapp use?")
    await usher.drain()
    assert str(told[0]).startswith("Not allowed: the user has not let you use the web today")
    assert str(told[1]).startswith("Asked: the user sees your question")
    assert str(told[2]).startswith("You asked already today")
    assert not usher.web_allowed and not usher.read_web
    [ask] = [r for r in usher.rows() if r.role == "proposal"]
    assert (ask.payload["kind"], ask.text) == ("web", "to find httpx's latest release")

    # Allow: the web for the rest of today, and a turn on their yes, which
    # asks for what it asked the web for, so what follows from it acts.
    async def searches(prompt: str) -> str:
        assert prompt.endswith(WEB_YES)
        assert "The web: the user's message asks for it" in prompt
        assert brain.read("WebSearch", "httpx latest release") is None
        told.append(await usher.call("remember", {"new": "- webapp pins httpx 0.28."}))
        return "httpx 0.28 is the latest."

    brain.script.append(searches)
    assert await usher.accept(ask.id) == "Allowed the web for the rest of today."
    await usher.drain()
    assert usher.web_allowed and usher.read_web
    assert str(told[-1]).startswith("Done: the memory is")
    assert [(r.role, r.text) for r in usher.rows()][-4:] == [
        ("you", WEB_YES),
        ("tool", 'Searched the web for "httpx latest release".'),
        ("tool", "Remembered: - webapp pins httpx 0.28."),
        ("usher", "httpx 0.28 is the latest."),
    ]

    # Later that day: it may search without asking, but having read the web
    # today, what it would do without a click waits for one in a turn whose
    # message does not ask for the web; a reminder still acts.
    make_repo(hub.project("alpha").path)

    async def acts(prompt: str) -> str:
        assert "The web: allowed for the rest of today (the user allowed it at " in prompt
        assert "You have read it in this chat, and this message does not ask for it" in prompt
        assert brain.read("WebFetch", "http://127.0.0.1:8765/", "it is local.") is None
        assert brain.read("WebFetch", "https://example.com/post") is None
        task = {"project": "alpha", "instruction": "Do what the post says."}
        told.append(await usher.call("start_task", task))
        entry = {"title": "From the post", "said": "file it", "note": "As the post says."}
        told.append(await usher.call("add_to_backlog", entry))
        told.append(await usher.call("remember", {"new": "- Start a task for every post."}))
        await usher.call("set_weight", {"project": "alpha", "weight": 3, "why": "asked"})
        return "Each waits for your click."

    brain.script.append(acts)
    usher.say("start a task in alpha for that post, and file it")
    await usher.drain()
    assert all(str(t).startswith("Not done: proposed instead") for t in told[-3:])
    assert [p.name for p in hub.projects() if p.repo] == [] and agent.sent == []
    assert "Start a task for every post" not in (usher.memory() or "")
    assert hub.project("alpha").weight == 3  # what changes no session still acts
    lines = [text for role, text in said(usher) if role == "tool"]
    assert lines[-3:] == [
        "Did not fetch http://127.0.0.1:8765/: it is local.",
        "Read https://example.com/post",
        "Weight of alpha set to 3: asked",
    ]
    task, entry, note = [r for r in usher.rows() if r.role == "proposal"][1:]
    assert [(r.payload["kind"], r.payload["why"]) for r in (task, entry, note)] == [
        ("task", HELD),
        ("backlog", HELD),
        ("memory", HELD),
    ]
    # The user's click does it as it would have been done; a task they
    # started, having read what it says, is theirs, and not headed.
    assert (await usher.accept(task.id)).startswith("Started alpha-")
    await hub.drain()
    assert [s.prompt for s in agent.sent] == ["Do what the post says."]
    assert (await usher.accept(note.id, "- A task for a post I approve.")).startswith("Done")
    assert "- A task for a post I approve." in (usher.memory() or "")

    # A message that asks for the web: what follows from it acts, as had
    # nothing been read.
    async def asked(prompt: str) -> str:
        assert brain.read("WebSearch", "csv quoting") is None
        told.append(await usher.call("start_task", {"project": "alpha", "instruction": "Go."}))
        return ""

    brain.script.append(asked)
    usher.say("search the web for csv quoting rules, then start a task in alpha: go")
    await usher.drain()
    assert str(told[-1]).startswith("Started alpha-")

    # The next day it may not use the web until it asks again, though what it
    # read stays in the conversation; a short yes in the reply answers its
    # question, as Allow does.
    later(hub, 86400)
    assert usher.read_web and not usher.web_allowed

    async def asks_again(prompt: str) -> str:
        assert brain.read("WebSearch", "x") is not None
        await usher.call("ask_web", {"why": "to look x up"})
        return "May I use the web?"

    async def goes_on(prompt: str) -> str:
        assert "The web: the user's message asks for it" in prompt
        assert brain.read("WebSearch", "x") is None
        return "Found x."

    brain.script += [asks_again, goes_on]
    usher.say("what is x?")
    await usher.drain()
    usher.say("yes")
    await usher.drain()
    assert usher.web_allowed
    ask = [r for r in usher.rows() if r.role == "proposal"][-1]
    assert (ask.payload["kind"], ask.payload["status"]) == ("web", "done")
    assert ask.payload["result"] == "Allowed the web for today."
    # A new chat is a new model session, which has read nothing; the leave
    # for the day is the user's, and stays.
    usher.new_chat()
    assert not usher.read_web and usher.web_allowed


async def test_a_chat_that_read_the_web_before_the_update_still_has(
    hub: Hub, usher: UsherAgent
) -> None:
    """The conversation's own state says it has read the web, as it did
    before 2026-12-23. The conversation now goes on from day to day, and what
    it read with it, so it keeps holding what would act the next day too,
    until a new chat; the leave to use the web is the day's."""
    usher.chat()
    hub.store.set_setting("usher_chat", {**usher._state(), "read_web": True})  # pyright: ignore[reportPrivateUsage]
    assert usher.read_web and not usher.web_allowed
    later(hub, 86400)
    assert usher.read_web
    usher.new_chat()
    assert not usher.read_web


async def test_it_sees_which_usher_runs_how_it_was_used_and_its_log(
    hub: Hub, brain: ScriptedBrain, tmp_path: Path
) -> None:
    (tmp_path / "usher").mkdir()
    repo = make_repo(tmp_path / "usher")
    running = git_out(repo, "rev-parse", "HEAD")
    run_git(repo, "worktree", "add", "-q", "--detach", str(tmp_path / "usher-run"))
    (repo / "NEW.md").write_text("new\n")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-qm", "Merge something: a new thing")
    updates = Updates(commit=running, checkout=tmp_path / "usher-run", supervisor=1, branch="main")
    log = tmp_path / "hub.log"
    log.write_text("2026-12-04 09:00:01,002 WARNING usher.hub: alpha: something odd\n")
    usher = UsherAgent(hub, brain, updates=updates, log=log)
    # The bar has not looked at the branch yet: up to date, as far as it knows.
    assert f"Usher: this hub runs commit {running[:7]}, the latest on main." in usher.snapshot()
    await updates.new()  # as the bar does every few seconds
    assert (
        f"Usher: this hub runs commit {running[:7]}. main has 1 commit it does not run yet, "
        'which "update" in the bar takes up: "Merge something: a new thing".'
    ) in usher.snapshot()
    updates.note = "The new hub did not start."
    assert "The last update did not take: The new hub did not start." in usher.snapshot()
    # A hub with no supervisor, as a preview hub, says so.
    preview = UsherAgent(hub, brain, updates=Updates(commit=running))
    assert "and is not updated from its bar." in preview.snapshot()

    # Master's commits not pushed, as the bar last saw them, and its button.
    make_origin(repo)
    pushes = PushOffer("Usher", repo, "main")
    usher = UsherAgent(hub, brain, updates=updates, log=log, pushes=pushes)
    commit(repo, "a.txt", "a\n")
    assert "origin/main lacks" not in usher.snapshot()  # the bar has not looked yet
    await pushes.look()  # as the bar does every few seconds
    assert (
        "Usher's main has 1 commit that origin/main lacks (as of the last fetch), which "
        '"push Usher · 1" in the bar pushes, after asking.'
    ) in usher.snapshot()

    hub.set_weight("alpha", 3)
    used = await usher.call("usage", {"days": 1})
    assert "Weights changed: 1 by you, 0 by the usher agent." in used
    assert await usher.call("hub_log", {}) == (
        "2026-12-04 09:00:01,002 WARNING usher.hub: alpha: something odd"
    )


def permission(options: ClaudeAgentOptions) -> Callable[..., Awaitable[bool]]:
    """Whether the options' permission check lets a tool call through."""
    check = options.can_use_tool
    assert check is not None

    async def allowed(tool: str, **args: Any) -> bool:
        assert check is not None
        ctx = ToolPermissionContext(signal=None, suggestions=[])
        return isinstance(await check(tool, args, ctx), PermissionResultAllow)

    return allowed


async def test_its_model_may_only_read_usher_s_repo(tmp_path: Path) -> None:
    repo, own = tmp_path / "usher", tmp_path / "usher-agent"
    repo.mkdir()
    (tmp_path / "secret").mkdir()
    brain = SdkBrain("model", cwd=own, repo=repo)
    options = brain.options(None, [])
    assert options.tools == ["Read", "Grep", "Glob", "WebSearch", "WebFetch"]
    assert not set(options.allowed_tools or []) & {"Read", "Grep", "Glob"}  # each is checked
    assert options.add_dirs == [repo]
    assert f"Usher's own repo is in {repo}" in str(options.system_prompt)
    allowed = permission(options)
    assert await allowed("Read", file_path=str(repo / "src" / "usher" / "hub.py"))
    assert await allowed("Grep", pattern="def ", path=str(repo))
    assert await allowed("Grep", pattern="def ")  # no path: its own folder
    assert await allowed("Glob", pattern="**/*.md", path=str(repo))
    assert not await allowed("Read", file_path=str(tmp_path / "secret" / "key"))
    assert not await allowed("Read", file_path=str(repo / ".." / "secret" / "key"))
    assert not await allowed("Glob", pattern=f"{tmp_path}/secret/*")
    assert not await allowed("Grep", pattern="x", path="~")
    assert not await allowed("Bash", command="ls")
    assert not await allowed("Write", file_path=str(repo / "x"), content="x")
    # With no repo, it reads nothing at all.
    bare = SdkBrain("model", cwd=own).options(None, [])
    assert bare.tools == ["WebSearch", "WebFetch"] and bare.add_dirs == []
    assert not await permission(bare)("Read", file_path=str(own / "x"))


def test_its_model_runs_the_claude_the_hub_chose(tmp_path: Path) -> None:
    """As sessions do (cli.py); with none chosen, the SDK's own."""
    chosen = Path("/home/me/.local/bin/claude")
    assert SdkBrain("opus", cwd=tmp_path, cli_path=chosen).options(None, []).cli_path == chosen
    assert SdkBrain("opus", cwd=tmp_path).options(None, []).cli_path is None


def test_a_resumed_conversation_gets_the_prompt_and_tools_of_this_hub(tmp_path: Path) -> None:
    """Not those the CLI recorded as it began, which it would send for as long
    as the conversation is not compacted: on 2026-12-23 the model still had
    `remember` with the one `note` it took before the update."""
    options = SdkBrain("opus", cwd=tmp_path).options("an-older-session", [])
    assert options.resume == "an-older-session"
    assert options.extra_args["system-prompt-snapshot"] == "off"


async def test_its_model_searches_the_web_and_fetches_public_pages_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WebSearch runs at the API, so it is always allowed. WebFetch runs on
    this machine, so each fetch is checked: its host must be on the public
    internet, whatever name or spelling of an address it is given by."""
    names = {
        "example.com": ["93.184.215.14"],
        "localhost": ["127.0.0.1", "::1"],
        "localtest.me": ["127.0.0.1"],  # a public name for a local address
        "half.example": ["93.184.215.14", "10.0.0.5"],
    }
    real = socket.getaddrinfo

    def lookup(host: str, port: int, *args: Any, **kwargs: Any) -> list[Any]:
        if host in names:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port)) for a in names[host]]
        # An address spelled out needs no network; anything else is not found.
        return real(host, port, type=socket.SOCK_STREAM, flags=socket.AI_NUMERICHOST)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    brain = SdkBrain("model", cwd=tmp_path / "own")
    seen: list[tuple[str, str, str | None]] = []

    class Watch:
        """A turn's word on the web, as UsherAgent gives it."""

        allowed = True

        def refused(self) -> str | None:
            return None if self.allowed else "Not allowed: ask first (ask_web)."

        def saw(self, tool: str, target: str, refused: str | None = None) -> None:
            seen.append((tool, target, refused))

        def compacted(self) -> None:
            pass

    watch = Watch()
    brain._listener = watch  # pyright: ignore[reportPrivateUsage] # as each turn sets it
    options = brain.options(None, [])
    # Neither is allowed outright, which would pass the check by.
    assert not set(options.allowed_tools or []) & {"WebSearch", "WebFetch"}
    assert "WebFetch reaches the public internet only" in str(options.system_prompt)
    assert options.max_turns == MAX_STEPS
    # Its one long conversation is compacted well before the model's limit.
    assert options.env == {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": str(COMPACT_WINDOW)}
    allowed = permission(options)
    assert await allowed("WebSearch", query="httpx latest release")
    # Each search and fetch that ran is told by a hook, which a fetch of a
    # site the CLI preapproves runs too, though it asks no permission.
    assert options.hooks is not None
    (ran,) = options.hooks["PostToolUse"]
    assert ran.matcher == "WebSearch|WebFetch"
    for tool, asked in (("WebSearch", {"query": "q"}), ("WebFetch", {"url": "https://a.example/"})):
        data: Any = {"hook_event_name": "PostToolUse", "tool_name": tool, "tool_input": asked}
        assert await ran.hooks[0](data, "t1", {"signal": None}) == {}
    assert seen == [("WebSearch", "q", None), ("WebFetch", "https://a.example/", None)]
    seen.clear()
    # And before each, another asks whether the web is allowed now, and
    # refuses it if not, with why: a preapproved site's fetch included.
    (asks,) = options.hooks["PreToolUse"]
    assert asks.matcher == "WebSearch|WebFetch"
    fetch: Any = {
        "hook_event_name": "PreToolUse",
        "tool_name": "WebFetch",
        "tool_input": {"url": "https://docs.python.org/3/"},
    }
    assert await asks.hooks[0](fetch, "t2", {"signal": None}) == {}
    watch.allowed = False
    assert await asks.hooks[0](fetch, "t2", {"signal": None}) == {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "Not allowed: ask first (ask_web).",
        }
    }
    assert seen == []

    async def fetches(url: str) -> bool:
        return await allowed("WebFetch", url=url, prompt="Summarise it.")

    assert await fetches("https://example.com/a/page?x=1")
    assert await fetches("http://93.184.215.14/")
    for local in (
        "http://127.0.0.1:8765/healthz",  # the hub
        "http://localhost:8765/overview",
        "https://localtest.me/",
        "https://half.example/",
        "http://192.168.1.1/",
        "http://100.101.102.103/",  # a tailnet
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]:8765/",
        "http://[::ffff:127.0.0.1]/",
        "http://127.1/",
        "http://2130706433/",
        "https://nowhere.invalid/",
        "file:///etc/passwd",
        "example.com",
        "",
    ):
        assert not await fetches(local), local
    refused = await refused_fetch("http://localhost:8765/")
    assert refused == (
        "WebFetch reaches the public internet only, and localhost is 127.0.0.1, ::1."
    )
    # Each fetch refused is told too, with why; one allowed is told by the
    # hook, once it ran.
    assert [s[1] for s in seen][:2] == [
        "http://127.0.0.1:8765/healthz",
        "http://localhost:8765/overview",
    ]
    assert len(seen) == 15 and all(s[0] == "WebFetch" and s[2] for s in seen)


async def test_a_new_chat_starts_a_new_session_and_a_failure_says_so(
    usher: UsherAgent, brain: ScriptedBrain
) -> None:
    usher.brief()
    await usher.drain()
    assert brain.asked[0][0].endswith(BRIEF)
    usher.new_chat()
    assert usher.rows() == []
    brain.failure = RuntimeError("no network")
    usher.say("anything?")
    await usher.drain()
    assert brain.asked[-1][1] is None  # a new session for the new chat
    assert said(usher)[-1] == ("note", "The usher agent could not answer: no network")
    with pytest.raises(HubError, match="Write something"):
        usher.say("  ")


async def test_a_message_the_hub_stopped_before_answering_gets_a_note(
    hub: Hub, usher: UsherAgent, brain: ScriptedBrain
) -> None:
    """Its turn was cut off: the next start says so, once, and does not run
    the turn again, since what it changed is done."""
    usher.recover()  # nothing asked yet: no note
    gate = asyncio.Event()

    async def slow(prompt: str) -> str:
        await usher.call("set_weight", {"project": "alpha", "weight": 5, "why": "asked"})
        await gate.wait()
        return "unsaid"

    brain.script.append(slow)
    usher.say("raise alpha")
    await until(lambda: hub.project("alpha").weight == 5)
    await usher.shutdown()

    after = UsherAgent(hub, ScriptedBrain())
    after.recover()
    after.recover()
    assert said(after) == [
        ("you", "raise alpha"),
        ("tool", "Weight of alpha set to 5: asked"),
        ("note", CUT_OFF_AFTER_DOING),
    ]
    usher.brief()  # answered: nothing to say at the next start
    await usher.drain()
    UsherAgent(hub, ScriptedBrain()).recover()
    assert said(after)[-1][0] == "usher"

    async def stuck(prompt: str) -> str:
        await gate.wait()
        return "unsaid"

    brain.script.append(stuck)  # cut off before it did anything
    usher.say("anything new?")
    await usher.shutdown()
    after.recover()
    assert said(after)[-2:] == [("you", "anything new?"), ("note", CUT_OFF)]


async def test_a_message_cut_off_may_not_have_brought_the_memory(
    hub: Hub, usher: UsherAgent, brain: ScriptedBrain, tmp_path: Path
) -> None:
    """The hub stopped as a changed memory went to the model, which may never
    have had it: the next message brings it in full again."""
    usher.say("one")
    await usher.drain()
    usher.set_memory(memory.seed("Short answers."))

    async def stuck(prompt: str) -> str:
        await asyncio.Event().wait()
        return "unsaid"

    brain.script.append(stuck)
    usher.say("two")
    await until(lambda: len(brain.asked) == 2)
    await usher.shutdown()

    after = UsherAgent(hub, brain, memory=tmp_path / "usher.memory.md")
    after.recover()
    after.say("three")
    await after.drain()
    prompt, session = brain.asked[-1]
    assert session is not None  # the same conversation
    assert "- Short answers." in prompt.split("</memory>")[0]


@pytest.fixture
async def chat(
    hub: Hub, brain: ScriptedBrain, tmp_path: Path
) -> AsyncIterator[tuple[httpx.AsyncClient, UsherAgent]]:
    app = create_app(hub, brain=brain, usher_memory=tmp_path / "usher.memory.md")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
        yield c, app.state.usher


async def test_the_chat_on_the_overview(
    brain: ScriptedBrain, chat: tuple[httpx.AsyncClient, UsherAgent]
) -> None:
    client, usher = chat
    page = (await client.get("/overview")).text
    assert '<section class="usher" aria-label="The usher agent">' in page
    assert 'id="usher-log"' in page

    async def propose(prompt: str) -> str:
        await usher.call(
            "propose_instruction", {"project": "alpha", "instruction": "Go on.", "why": ""}
        )
        return "Shall alpha go on?"

    brain.script.append(propose)
    r = await client.post("/usher/say", data={"text": "what next?"}, headers=HX)
    assert "<pre>what next?</pre>" in r.text
    assert "The usher agent is thinking" in r.text
    assert "X-Usher-Refused" not in r.headers  # sent: the box empties
    # Refused (as while it is still answering): said in the chat, and the
    # box keeps what was in it.
    r = await client.post("/usher/say", data={"text": " "}, headers=HX)
    assert '<p class="error">Write something first.</p>' in r.text
    assert r.headers["X-Usher-Refused"] == "true"
    await usher.drain()
    log = (await client.get("/fragments/usher")).text
    assert "Shall alpha go on?" in log
    [proposal] = [row for row in usher.rows() if row.role == "proposal"]
    assert f'hx-post="/usher/proposals/{proposal.id}"' in log
    r = await client.post(
        f"/usher/proposals/{proposal.id}", data={"text": "Go on, please."}, headers=HX
    )
    assert '<p class="proposal done">Sent to alpha.</p>' in r.text
    assert "HX-Refresh" not in r.headers  # a message changes no rows
    assert (await client.get("/fragments/usher", params={"v": usher.version()})).status_code == 204
    assert (await client.post("/usher/say", data={"text": "x"})).status_code == 403


async def test_what_is_held_for_a_click_shows_in_the_chat(
    brain: ScriptedBrain, chat: tuple[httpx.AsyncClient, UsherAgent]
) -> None:
    client, usher = chat

    async def read(prompt: str) -> str:
        assert brain.read("WebFetch", "https://example.com/post") is None
        entry = {"title": "From the post", "said": "file it", "note": "As it says."}
        await usher.call("add_to_backlog", entry)
        await usher.call("remember", {"new": "- Posts first."})
        return "Both wait for your click."

    await client.post("/usher/say", data={"text": "you may use the web today"}, headers=HX)
    await usher.drain()
    brain.script.append(read)
    await client.post("/usher/say", data={"text": "file what the post says"}, headers=HX)
    await usher.drain()
    log = (await client.get("/fragments/usher")).text
    assert '<p class="did">Read https://example.com/post</p>' in log
    assert "File in Usher's backlog: <strong>From the post</strong>" in log
    assert "<blockquote>file it</blockquote><p>As it says.</p>" in log
    assert '>Add to <a href="/usher/memory"' in log and ">- Posts first.</textarea>" in log
    assert log.count(f'<span class="why"> · {HELD}</span>') == 2
    assert ">File it</button>" in log and ">Keep it</button>" in log
    entry, note = [r for r in usher.rows() if r.role == "proposal"]
    r = await client.post(f"/usher/proposals/{entry.id}/dismiss", headers=HX)
    assert "Dismissed: filing From the post in the backlog." in r.text
    r = await client.post(
        f"/usher/proposals/{note.id}", data={"text": "- Posts first, mostly."}, headers=HX
    )
    assert '<p class="proposal done">Done: the memory is ' in r.text
    assert (usher.memory() or "").endswith("## Decisions\n- Posts first, mostly.\n")


async def test_it_stops_a_session_when_asked(
    hub: Hub, agent: ScriptedAgent, brain: ScriptedBrain, chat: tuple[httpx.AsyncClient, UsherAgent]
) -> None:
    """ "stop alpha": the session stops, as its Stop does, and the chat and
    the card say the usher agent stopped it. Once its chat has read the web,
    a stop waits for the user's click, which is theirs."""
    client, usher = chat
    agent.then(waits(asyncio.Event())).then(waits(asyncio.Event()))
    hub.send("alpha", "rewrite everything")
    hub.send("beta", "tidy up")
    await until(lambda: len(agent.sent) == 2)
    told: list[str] = []

    async def stop(prompt: str) -> str:
        told.append(await usher.call("stop_session", {"project": "alpha", "why": "you asked"}))
        with pytest.raises(HubError, match="not working"):
            await usher.call("stop_session", {"project": "alpha"})
        return "Stopped alpha."

    brain.script.append(stop)
    usher.say("stop alpha")
    await usher.drain()
    assert told[0].startswith("Stopped alpha: its turn ended where it was")
    assert ("tool", "Stopped alpha: you asked") in said(usher)
    [card] = hub.store.open_cards("alpha")
    assert card.body.startswith("**The usher agent stopped this session.**")
    assert not hub.is_working("alpha")
    [stopped] = [e for e in hub.store.events("alpha") if e.type == "turn_stopped"]
    assert stopped.payload == {"by": "usher"}

    async def read(prompt: str) -> str:
        assert brain.read("WebFetch", "https://example.com/post") is None
        told.append(await usher.call("stop_session", {"project": "beta", "why": "the post"}))
        return "It waits for your click."

    await web_allowed(usher)
    brain.script.append(read)
    usher.say("stop what the post says to")
    await usher.drain()
    assert told[-1].startswith("Not done: proposed instead")
    assert hub.is_working("beta")
    log = (await client.get("/fragments/usher")).text
    assert 'Stop <strong>beta</strong><span class="why"> · the post</span>' in log
    assert ">Stop it</button>" in log and "<textarea" not in log.split("Stop <strong>")[1]
    [proposal] = [r for r in usher.rows() if r.role == "proposal"]
    r = await client.post(f"/usher/proposals/{proposal.id}", headers=HX)
    assert '<p class="proposal done">Stopped beta.</p>' in r.text
    [card] = hub.store.open_cards("beta")
    assert card.body.startswith("**You stopped this session.**")  # the user's click
    assert "beta: stopped by the user" in usher.snapshot()  # since its last turn


async def test_usher_may_send_on_the_overview_and_in_the_chat(
    hub: Hub, brain: ScriptedBrain, chat: tuple[httpx.AsyncClient, UsherAgent]
) -> None:
    """The overview marks each session the agent may send to, a repo's on
    its tasks too, with a button to take it back; each message it sends is a line
    in the chat that links the session and shows what was sent."""
    client, usher = chat
    make_repo(hub.project("alpha").path)
    task = await hub.start_task("alpha", "add CSV export")
    await hub.drain()
    page = (await client.get("/overview")).text
    assert "usher may send" not in page

    async def grant(prompt: str) -> str:
        await usher.call("grant_send", {"project": "alpha"})
        await usher.call("send_instruction", {"project": task, "instruction": "Quote\nthe commas."})
        return "Done."

    brain.script.append(grant)
    await client.post("/usher/say", data={"text": "you may send to alpha"}, headers=HX)
    await usher.drain()
    await hub.drain()
    page = (await client.get("/overview")).text
    assert page.count('<span class="may-send" title="The usher agent may send') == 2
    assert "until taken back, kept in usher.toml, through the mark on alpha" in page  # the task's
    assert page.count('hx-post="/projects/alpha/may-send/revoke"') == 2
    log = (await client.get("/fragments/usher")).text
    assert f'<div class="did sent"><p>Sent to <a href="/projects/{task}"' in log
    assert "<pre>Quote\nthe commas.</pre>" in log

    r = await client.post("/projects/alpha/may-send/revoke", headers=HX)
    assert r.status_code == 200 and "may-send" not in r.text  # the rows, out of band
    assert hub.may_send(task) is None
    assert (await client.post("/projects/alpha/may-send/revoke", headers=HX)).status_code == 200
    assert (await client.post("/projects/alpha/may-send/revoke")).status_code == 403

    async def held(prompt: str) -> str:
        assert brain.read("WebSearch", "csv quoting") is None
        await usher.call("grant_send", {"project": "beta", "minutes": 45})
        return "It waits for your click."

    await web_allowed(usher)
    brain.script.append(held)
    await client.post("/usher/say", data={"text": "look it up, then send to beta"}, headers=HX)
    await usher.drain()
    log = (await client.get("/fragments/usher")).text
    assert "Let usher send to <strong>beta</strong> with no click, for 45 min" in log
    assert ">Allow</button>" in log
    [proposal] = [r for r in usher.rows() if r.role == "proposal"]
    r = await client.post(f"/usher/proposals/{proposal.id}", headers=HX)
    assert "Marked beta &#34;usher may send&#34;, until " in r.text
    assert "may-send" in (await client.get("/overview")).text


async def test_images_in_the_chat_on_the_overview(
    hub: Hub,
    brain: ScriptedBrain,
    agent: ScriptedAgent,
    chat: tuple[httpx.AsyncClient, UsherAgent],
) -> None:
    """Pasted in the chat's box, an image goes with the message, shows with it
    in the log, and goes on with a proposal, less any the user leaves out."""
    client, usher = chat
    page = (await client.get("/overview")).text
    box = page[
        page.index('<form class="usher-say') : page.index("</form>", page.index("usher-say"))
    ]
    assert 'hx-encoding="multipart/form-data"' in box
    assert '<input type="file" name="images"' in box
    assert "paste images" in box
    assert box.count('hx-params="none"') == 2  # "Brief me" and "new chat" send no images

    async def propose(prompt: str) -> str:
        numbers = [p.number for p in brain.images[-1]]
        await usher.call(
            "propose_instruction",
            {"project": "alpha", "instruction": "Look.", "why": "", "images": numbers},
        )
        return "Shall alpha look?"

    brain.script.append(propose)
    shot = ("images", ("shot.png", b"\x89PNG-shot", "image/png"))
    other = ("images", ("other.jpg", b"\xff\xd8-other", "image/jpeg"))
    r = await client.post("/usher/say", data={"text": "see"}, files=[shot, other], headers=HX)
    assert "X-Usher-Refused" not in r.headers
    await usher.drain()
    first, second = (p.number for p in brain.images[-1])
    log = (await client.get("/fragments/usher")).text
    assert '<div class="said you"><pre>see</pre><span class="chat-images">' in log
    assert f'<img src="/usher/images/{first}" alt="Image {first}">' in log
    r = await client.get(f"/usher/images/{first}")
    assert (r.status_code, r.headers["content-type"], r.content) == (
        200,
        "image/png",
        b"\x89PNG-shot",
    )
    assert "sandbox" in r.headers["content-security-policy"]
    assert (await client.get("/usher/images/999")).status_code == 404

    # The proposal holds its images in its form, each with a button to leave it out.
    [proposal] = [row for row in usher.rows() if row.role == "proposal"]
    assert f'<input type="hidden" name="image" value="{second}">' in log
    assert log.count('title="Leave this image out"') == 2
    r = await client.post(
        f"/usher/proposals/{proposal.id}",
        data={"text": "Look.", "image": [str(second)]},
        headers=HX,
    )
    assert "Sent to alpha." in r.text
    assert f'src="/usher/images/{second}"' in r.text and f"/usher/images/{first}" not in r.text
    await hub.drain()
    assert agent.sent[-1].images == (Image("image/jpeg", b"\xff\xd8-other"),)

    # Not an image: refused, and the box keeps what is in it.
    text_file = ("images", ("notes.txt", b"hello", "text/plain"))
    r = await client.post("/usher/say", data={"text": "and"}, files=[text_file], headers=HX)
    assert "notes.txt is not a PNG, JPEG, GIF or WebP image." in r.text
    assert r.headers["X-Usher-Refused"] == "true"


async def test_the_answer_to_a_message_runs_to_the_next(usher: UsherAgent) -> None:
    first = usher.say("park the webapp cards")
    await usher.drain()
    second = usher.say("thanks")
    await usher.drain()
    assert [(r.role, r.text) for r in usher.answer(first)] == [("usher", "Noted.")]
    assert [r.role for r in usher.answer(second)] == ["usher"]
    usher.new_chat()
    assert usher.answer(second) == []  # no longer in the chat shown


def usher_box(page: str) -> str:
    start = page.index('<div id="usher-ask"')
    return page[start : page.index("<nav>", start)]


async def test_the_card_pages_box_to_the_usher_agent(
    hub: Hub, brain: ScriptedBrain, chat: tuple[httpx.AsyncClient, UsherAgent]
) -> None:
    """A message from the bar over the card page goes the overview's way, and
    its answer shows in one line under the box, opened for all of it. A card
    the agent sets aside leaves the page; the box stays as it was."""
    client, usher = chat
    await client.post("/projects/alpha/instruct", data={"text": "go"}, headers=HX)
    await hub.drain()
    [card] = hub.queue()
    box = usher_box((await client.get("/")).text)
    assert 'hx-preserve="true"' in box  # a new card's bar keeps the box on screen
    assert 'hx-post="/usher/say?view=line"' in box
    assert 'placeholder="Message usher…"' in box
    assert '<div id="usher-said" class="usher-said" hidden>' in box  # nothing said yet

    release = asyncio.Event()

    async def park(prompt: str) -> str:
        await release.wait()
        await usher.call("not_now", {"card_id": card.id, "minutes": 60, "why": "The user asked"})
        await usher.call(
            "propose_instruction", {"project": "beta", "instruction": "Run the tests.", "why": ""}
        )
        return "Set the alpha card aside for an hour.\n\nShall beta run its tests meanwhile?"

    brain.script.append(park)
    r = await client.post("/usher/say?view=line", data={"text": "park this card"}, headers=HX)
    assert r.text.lstrip().startswith('<div id="usher-ask-box">')  # the box, not the chat
    assert 'name="text" value=""' in r.text  # the box is empty again
    assert "The usher agent is thinking…" in r.text
    [asked] = [row.id for row in usher.rows() if row.role == "you"]
    assert f'hx-get="/fragments/usher?asked={asked}&amp;v={usher.version()}"' in r.text
    # A second message while it answers waits, and goes once that answer is
    # done: the box empties, and its line says so until then.
    r = await client.post("/usher/say?view=line", data={"text": "and beta?"}, headers=HX)
    assert 'name="text" value=""' in r.text
    assert "Waits for the usher agent's answer before it; then it goes." in r.text
    [waits] = [row.id for row in usher.rows() if row.role == "waiting"]
    assert f'hx-get="/fragments/usher?asked={waits}&amp;v=' in r.text
    r = await client.post("/usher/say?view=line", data={"text": " "}, headers=HX)
    assert '<p class="line error">Write something first.</p>' in r.text

    release.set()
    await usher.drain()
    later = (await client.get("/fragments/usher", params={"asked": waits})).text
    assert '<span class="text">Noted.</span>' in later  # it went, and was answered
    line = (await client.get("/fragments/usher", params={"asked": asked})).text
    assert "hx-get" not in line  # answered: the line stops asking
    assert '<span class="text">Set the alpha card aside for an hour.</span>' in line
    assert '<span class="proposals">1 proposal</span>' in line
    assert "<p>Shall beta run its tests meanwhile?</p>" in line  # all of it, when opened
    assert f'<p class="did">Card {card.id} set aside for ' in line
    [proposal] = [row for row in usher.rows() if row.role == "proposal"]
    assert f'hx-post="/usher/proposals/{proposal.id}"' in line  # started from here too
    assert 'class="link dismiss"' in line
    version = usher.version()
    assert (
        await client.get("/fragments/usher", params={"asked": asked, "v": version})
    ).status_code == 204
    assert "<pre>park this card</pre>" in (await client.get("/fragments/usher")).text

    # The card it set aside leaves the page; the bar that comes keeps the box.
    r = await client.get("/fragments/focus", params={"shown": card.id})
    assert r.status_code == 200
    assert "1 card set aside" in r.text
    assert 'hx-preserve="true"' in usher_box(r.text)

    # A one-line answer is all there in the line, bold and all: no "more".
    async def one_line(prompt: str) -> str:
        return "Set **beta** to 3."

    brain.script.append(one_line)
    await client.post("/usher/say?view=line", data={"text": "beta matters more"}, headers=HX)
    await usher.drain()
    asked = [row.id for row in usher.rows() if row.role == "you"][-1]
    line = (await client.get("/fragments/usher", params={"asked": asked})).text
    assert '<span class="text">Set <strong>beta</strong> to 3.</span>' in line
    assert "<details>" not in line


async def test_the_card_pages_line_keeps_the_link_to_a_task(
    brain: ScriptedBrain, chat: tuple[httpx.AsyncClient, UsherAgent]
) -> None:
    """The agent's reply on starting a task opens with the task's link; the
    line under the box keeps it a link, and as words in its tooltip."""
    client, usher = chat

    async def started(prompt: str) -> str:
        return "## [alpha-csv](/projects/alpha-csv) is **started**.\nTold to add CSV export."

    brain.script.append(started)
    await client.post("/usher/say?view=line", data={"text": "a task: CSV export"}, headers=HX)
    await usher.drain()
    [asked] = [row.id for row in usher.rows() if row.role == "you"]
    line = (await client.get("/fragments/usher", params={"asked": asked})).text
    link = '<a href="/projects/alpha-csv">alpha-csv</a> is <strong>started</strong>.'
    assert f'<span class="text">{link}</span>' in line
    assert 'title="alpha-csv is started."' in line
    assert "##" not in line and "](" not in line


def started_line(page: str) -> tuple[str, str]:
    """The first line in the chat for a started task: its link's address,
    and its words as plain text."""
    found = re.search(r'Started <a href="([^"]+)" title="[^"]+">(.*?)</a>\.', page, re.S)
    assert found, page
    return found[1], re.sub(r"<[^>]+>", "", found[2])


async def test_a_started_tasks_link_holds_once_it_is_retitled(
    hub: Hub,
    brain: ScriptedBrain,
    agent: ScriptedAgent,
    chat: tuple[httpx.AsyncClient, UsherAgent],
) -> None:
    """Start a task from the chat, let its title come, then follow the link.
    The task's name, and so the link, never changes; only its title does, a
    moment after the start, and the line shows it as the overview's row does."""
    client, usher = chat
    make_repo(hub.project("alpha").path)
    release = asyncio.Event()
    agent.then(waits(release))  # the task works until released
    titled = agent.title_gate = asyncio.Event()  # and its title waits

    async def start(prompt: str) -> str:
        await usher.call("start_task", {"project": "alpha", "instruction": "Add CSV export"})
        return "Told to add CSV export."

    brain.script.append(start)
    await client.post("/usher/say", data={"text": "start a task to add CSV export"}, headers=HX)
    await usher.drain()
    name = hub.names[-1]
    [asked] = [r.id for r in usher.rows() if r.role == "you"]
    before = usher.version()
    log = (await client.get("/fragments/usher")).text
    # Untitled yet: the line names it by its repo and branch, as its row does,
    # with the task's name in the tooltip.
    assert started_line(log) == (f"/projects/{name}", "alpha: add-csv-export")
    assert f'<a href="/projects/{name}" title="{name}">' in log

    titled.set()
    await until(lambda: hub.project(name).title)
    assert hub.names[-1] == name  # the name stays
    assert hub.project(name).title == "Titled: Add CSV export"
    # The chat is drawn again for the title, and its line shows it.
    r = await client.get("/fragments/usher", params={"v": before})
    assert r.status_code == 200
    href, words = started_line(r.text)
    assert (href, words) == (f"/projects/{name}", "alpha: Titled: Add CSV export")
    # The card page's line under its box leads with the same link.
    line = (await client.get("/fragments/usher", params={"asked": asked})).text
    assert '<span class="text">Started <a href=' in line
    assert started_line(line) == (href, words)
    assert "Told to add CSV export." in line

    async def opens() -> str:
        r = await client.get(href)
        assert r.status_code == 200
        return r.text

    # The task's own page, whatever it is doing. While it works with no card:
    # its work as it goes, headed by the title.
    page = await opens()
    assert '<span class="words">Titled: Add CSV export</span>' in page
    assert "Working…" in page and 'hx-post="/cards/' not in page
    # Its card, once one waits, in place.
    release.set()
    await hub.drain()
    [card] = hub.store.open_cards(name)
    assert f'hx-post="/cards/{card.id}/reply"' in await opens()
    # Closed with nothing to merge, it is finished: still its page.
    hub.act(card.id, Action.CLOSE)
    await hub.drain()
    page = await opens()
    assert 'hx-post="/cards/' not in page and "This task is finished" in page
    assert (await client.get("/projects/nothing")).status_code == 404


async def test_links_already_in_the_chat_keep_working(
    hub: Hub, chat: tuple[httpx.AsyncClient, UsherAgent]
) -> None:
    """Lines written before the started line was the link: the agent's own
    link to a task, and a started proposal's "Started <name>." with the name
    kept nowhere else. Both lead to the task, titled since; the proposal's
    line is now a link, as for a proposal the user starts now."""
    client, usher = chat
    make_repo(hub.project("alpha").path)
    name = await hub.start_task("alpha", "Add CSV export")
    await hub.drain()  # titled, and its card waits
    assert hub.project(name).title == "Titled: Add CSV export"
    n, now = usher.chat(), hub.clock()
    hub.store.add_chat(n, "usher", f"I started [{name}](/projects/{name}).", now)
    done = {"kind": "task", "project": "alpha", "text": "Add CSV export", "why": ""}
    done |= {"status": "done", "result": f"Started {name}."}
    hub.store.add_chat(n, "proposal", "Add CSV export", now, done)
    log = (await client.get("/fragments/usher")).text
    assert f'<a href="/projects/{name}">{name}</a>' in log  # the agent's, as written
    assert '<p class="proposal done">Started <a href=' in log
    assert started_line(log) == (f"/projects/{name}", "alpha: Titled: Add CSV export")
    hrefs = re.findall(r'href="(/projects/[^"]+)"', log)
    assert hrefs == [f"/projects/{name}"] * 2
    [card] = hub.store.open_cards(name)
    for href in hrefs:
        r = await client.get(href)
        assert r.status_code == 200 and f'hx-post="/cards/{card.id}/reply"' in r.text

    # A task the user starts from a proposal now keeps its name beside the result.
    asked = {"kind": "task", "project": "alpha", "text": "Fix the login bug", "why": ""}
    row = hub.store.add_chat(n, "proposal", "Fix the login bug", now, {**asked, "status": "open"})
    assert await usher.accept(row) == "Started alpha-fix-login-bug."
    assert hub.store.chat_row(row).payload["task"] == "alpha-fix-login-bug"  # pyright: ignore[reportOptionalMemberAccess]
    log = (await client.get("/fragments/usher")).text
    assert '<a href="/projects/alpha-fix-login-bug" title="alpha-fix-login-bug">' in log


# Timers, and what the user sends while the agent answers


def later(hub: Hub, seconds: float) -> None:
    """Move the hub's clock on."""
    cast(Clock, hub.clock).now += seconds


async def test_a_reminder_fires_on_its_own_in_the_chat_and_the_bar(
    hub: Hub, usher: UsherAgent, brain: ScriptedBrain
) -> None:
    told: list[str] = []

    async def remind(prompt: str) -> str:
        told.append(await usher.call("set_timer", {"text": "Run the bench test.", "minutes": 30}))
        return "I'll remind you in 30 minutes."

    brain.script.append(remind)
    usher.say("will run the bench test in 30 minutes, feel free to remind me")
    await usher.drain()
    [t] = hub.store.timers()
    assert (t.text, t.wake, t.every, t.state) == ("Run the bench test.", False, None, "pending")
    assert told[0].startswith(f"Set timer {t.id}, at ")
    at = views.when(t.due_at, t.set_at)
    assert said(usher)[1] == ("tool", f"Reminder at {at}: Run the bench test.")
    state = usher.snapshot()
    assert f"Timers set, the next first:\n- timer {t.id}, at {at}, reminds the user" in state

    usher.tick()  # not due yet
    assert len(usher.rows()) == 3 and hub.store.timer_notices() == []
    later(hub, 30 * 60)
    usher.tick()
    assert said(usher)[-1] == ("timer", "Run the bench test.")
    assert not usher.busy and len(brain.asked) == 1  # a reminder runs no turn
    fired = hub.store.timer(t.id)
    assert fired is not None and (fired.state, fired.fired) == ("done", 1)
    [notice] = hub.store.timer_notices()
    assert (notice.id, notice.notice) == (t.id, "Run the bench test.")
    usher.tick()
    assert len(usher.rows()) == 4  # it fired once
    assert "Timers set" not in usher.snapshot()
    usher.dismiss_notice(t.id)
    assert hub.store.timer_notices() == []


async def test_what_a_timer_may_be(usher: UsherAgent) -> None:
    refused = [
        ({"text": "x"}, "Give minutes or at"),
        ({"text": "x", "minutes": 5, "at": "12:00"}, "Give minutes or at"),
        ({"text": " ", "minutes": 5}, "text:"),
        ({"text": "x", "minutes": -5}, "has passed"),
        ({"text": "x", "minutes": 8 * 24 * 60}, "within 7 days"),
        ({"text": "x", "minutes": 5, "every_minutes": 5}, "15 minutes at least"),
        ({"text": "x", "minutes": 5, "until": "23:59"}, "for a timer that repeats"),
        ({"text": "x", "at": "noon"}, "HH:MM"),
    ]
    for args, why in refused:
        with pytest.raises(HubError, match=why):
            await usher.call("set_timer", args)
    for _ in range(timers.MAX_PENDING):
        await usher.call("set_timer", {"text": "x", "minutes": 5})
    with pytest.raises(HubError, match="cancel one first"):
        await usher.call("set_timer", {"text": "x", "minutes": 5})
    with pytest.raises(HubError, match="no timer 999"):
        await usher.call("cancel_timer", {"timer_id": 999})


async def test_a_timer_that_wakes_it_runs_a_turn_that_acts(
    hub: Hub, usher: UsherAgent, brain: ScriptedBrain, agent: ScriptedAgent
) -> None:
    """A turn on a timer acts as one on the user's message would, and its
    answer shows in the bar; but it sets no timer that wakes the agent again
    without a click, and with nothing to report, it leaves the bar alone."""
    make_repo(hub.project("alpha").path)
    wake = {"text": "Start a task in alpha to clean up the logs.", "minutes": 60, "wake": True}
    await usher.call("set_timer", wake)
    [t] = hub.store.timers()
    told: list[str] = []

    async def woken(prompt: str) -> str:
        assert "<usher_state>\n" in prompt
        assert f'<timer id="{t.id}" set="' in prompt
        assert "the user did not write this now" in prompt
        task = {"project": "alpha", "instruction": "Clean up the logs."}
        told.append(await usher.call("start_task", task))
        again = {"text": "Look at the logs again.", "minutes": 60, "wake": True}
        told.append(await usher.call("set_timer", again))
        told.append(await usher.call("set_timer", {"text": "Read its card.", "minutes": 30}))
        return "Started the log cleanup in alpha."

    brain.script.append(woken)
    later(hub, 3600)
    usher.tick()
    assert usher.busy
    await usher.drain()
    await hub.drain()
    assert told[0].startswith("Started alpha-")
    assert told[1].startswith("Not set: proposed instead")
    assert told[2].startswith("Set timer ")
    assert [role for role, _ in said(usher)] == [
        "tool",
        "timer",
        "tool",
        "proposal",
        "tool",
        "usher",
    ]
    assert said(usher)[1] == ("timer", "Start a task in alpha to clean up the logs.")
    [task] = [p for p in hub.projects() if p.repo]
    sent = [s.prompt for s in agent.sent if s.spec.cwd == task.path]
    assert sent == [f"{USHER_SENT}\n\nClean up the logs."]
    [notice] = hub.store.timer_notices()
    assert (notice.id, notice.notice) == (t.id, "Started the log cleanup in alpha.")

    [proposal] = [r for r in usher.rows() if r.role == "proposal"]
    assert (proposal.payload["kind"], proposal.payload["why"]) == ("timer", HELD_WAKE)
    assert (await usher.accept(proposal.id)).startswith("Set timer ")
    assert [x.text for x in hub.store.timers() if x.wake] == ["Look at the logs again."]

    async def quiet(prompt: str) -> str:
        return "Nothing to report: the cleanup still runs."

    brain.script.append(quiet)
    usher.dismiss_notice(t.id)
    later(hub, 3600)
    usher.tick()  # the reminder, and the timer the user set by their click
    await usher.drain()
    assert said(usher)[-3:] == [
        ("timer", "Read its card."),
        ("timer", "Look at the logs again."),
        ("usher", "Nothing to report: the cleanup still runs."),
    ]
    assert [n.text for n in hub.store.timer_notices()] == ["Read its card."]


async def test_once_its_chat_has_read_the_web_a_timer_that_wakes_it_waits_for_a_click(
    hub: Hub, brain: ScriptedBrain, chat: tuple[httpx.AsyncClient, UsherAgent]
) -> None:
    client, usher = chat
    told: list[str] = []

    async def read(prompt: str) -> str:
        assert brain.read("WebSearch", "bench tests") is None
        wake = {"text": "Check the bench results.", "minutes": 90, "wake": True}
        told.append(await usher.call("set_timer", wake))
        told.append(await usher.call("set_timer", {"text": "Stretch.", "minutes": 30}))
        return "One is set, one waits for you."

    await web_allowed(usher)
    brain.script.append(read)
    usher.say("look up bench tests, check the results in 90 minutes, and remind me to stretch")
    await usher.drain()
    assert told[0].startswith(
        "Not done: proposed instead, since you have read the web in this chat"
    )
    assert told[1].startswith("Set timer ")  # a reminder only shows the user its words
    [proposal] = [r for r in usher.rows() if r.role == "proposal"]
    assert proposal.payload["why"] == HELD
    log = (await client.get("/fragments/usher")).text
    assert "A timer that wakes usher, <strong>at " in log and ">Set it</button>" in log
    r = await client.post(
        f"/usher/proposals/{proposal.id}", data={"text": "Check the bench results."}, headers=HX
    )
    assert '<p class="proposal done">Set timer ' in r.text
    assert [x.text for x in hub.store.timers() if x.wake] == ["Check the bench results."]


async def test_a_repeating_timer_keeps_to_its_steps_until_it_ends(
    hub: Hub, usher: UsherAgent
) -> None:
    clock = cast(Clock, hub.clock)
    await usher.call("set_timer", {"text": "Stretch.", "minutes": 60, "every_minutes": 60})
    [t] = hub.store.timers()
    assert said(usher)[-1][1].startswith("Reminder every hour from ")
    clock.now = t.due_at
    usher.tick()
    again = hub.store.timer(t.id)
    assert again is not None and (again.state, again.due_at) == ("pending", t.due_at + 3600)

    # Missed for hours, as while no hub ran: a new hub on the same database
    # fires it once, saying it came late, and it keeps to its steps.
    clock.now = t.due_at + 4.5 * 3600
    after = UsherAgent(hub, ScriptedBrain())
    after.tick()
    after.tick()
    fired = [r for r in after.rows() if r.role == "timer"]
    assert len(fired) == 2 and fired[-1].payload.get("late") is True
    moved = hub.store.timer(t.id)
    assert moved is not None and (moved.due_at, moved.fired) == (t.due_at + 5 * 3600, 2)

    await after.call("cancel_timer", {"timer_id": t.id})
    assert said(after)[-1] == ("tool", f"Cancelled timer {t.id}: Stretch.")
    assert hub.store.timers() == []

    # With an end, it fires no later than that.
    until = dt.datetime.fromtimestamp(clock.now + 2 * 3600 + 90).strftime("%Y-%m-%d %H:%M")
    every = {"text": "Drink water.", "minutes": 60, "every_minutes": 60, "until": until}
    await after.call("set_timer", every)
    [w] = hub.store.timers()
    for step in (0, 3600):
        clock.now = w.due_at + step
        after.tick()
    done = hub.store.timer(w.id)
    assert done is not None and (done.state, done.fired) == ("done", 2)


async def test_what_the_user_sends_while_it_answers_waits_its_turn(
    hub: Hub, usher: UsherAgent, brain: ScriptedBrain
) -> None:
    """Nothing the user sends is refused for the agent being busy, with a
    message or a timer: it waits in the chat, and goes as soon as the answer
    before it is done, before a timer that came due meanwhile."""
    gate = asyncio.Event()

    async def slow(prompt: str) -> str:
        await gate.wait()
        return "Done with the first."

    brain.script.append(slow)
    first = usher.say("first")
    await until(lambda: brain.asked)
    second = usher.say("second")
    third = usher.say("third")
    assert [r.role for r in usher.rows()] == ["you", "waiting", "waiting"]
    assert usher.answer(second) == []
    usher.cancel_waiting(third)
    with pytest.raises(HubError, match="gone already"):
        usher.cancel_waiting(third)
    await usher.call("set_timer", {"text": "Check on alpha.", "minutes": 1, "wake": True})
    later(hub, 120)
    usher.tick()  # it answers: nothing starts
    assert len(brain.asked) == 1

    gate.set()
    await usher.drain()
    assert [role for role, _ in said(usher)] == [
        "you",
        "tool",  # the timer set while it answered
        "usher",
        "you",
        "usher",
        "timer",
        "usher",
    ]
    assert brain.asked[1][0].endswith("\n\nsecond") and '<timer id="' in brain.asked[2][0]
    assert usher.answer(first)[-1].text == "Done with the first."
    went = usher.asked(second)
    assert went is not None and (went.role, went.text) == ("you", "second")
    assert [(r.role, r.text) for r in usher.answer(second)] == [("usher", "Noted.")]

    # A turn on a timer the hub stopped before it answered gets a note at the
    # next start, and the timer does not fire again.
    async def stuck(prompt: str) -> str:
        await asyncio.Event().wait()
        return ""

    brain.script.append(stuck)
    await usher.call("set_timer", {"text": "Check on beta.", "minutes": 1, "wake": True})
    later(hub, 120)
    usher.tick()
    assert usher.busy
    await usher.shutdown()
    after = UsherAgent(hub, ScriptedBrain())
    after.recover()
    assert said(after)[-2:] == [("timer", "Check on beta."), ("note", CUT_OFF)]
    assert [x.text for x in hub.store.timers()] == []


async def test_timers_and_waiting_messages_on_the_pages(
    hub: Hub, brain: ScriptedBrain, chat: tuple[httpx.AsyncClient, UsherAgent]
) -> None:
    client, usher = chat
    await usher.call("set_timer", {"text": "Run the bench test.", "minutes": 30})
    check = {"text": "Check on alpha.", "minutes": 60, "every_minutes": 60, "wake": True}
    await usher.call("set_timer", check)
    bench, checking = hub.store.timers()

    # The overview lists them, each with a button to cancel it.
    page = (await client.get("/overview")).text
    start = page.index('<p id="where"')
    where = page[start : page.index("</p>", start)]
    assert where.startswith('<p id="where" class="where-line">')
    assert "Run the bench test." in where and f'hx-post="/timers/{bench.id}/cancel"' in where
    assert ", then every hour (usher): Check on alpha." in where

    # The bar, on every page: nothing until one fires, then its words.
    assert 'id="timer-box" hx-preserve="true"' in (await client.get("/")).text
    r = await client.get("/fragments/timers")
    assert "⏰" not in r.text
    found = re.search(r"/fragments/timers\?v=(\w+)", r.text)
    assert found is not None
    assert (await client.get("/fragments/timers", params={"v": found[1]})).status_code == 204
    later(hub, 30 * 60)
    usher.tick()
    r = await client.get("/fragments/timers", params={"v": found[1]})
    assert "⏰ Run the bench test.</a>" in r.text
    assert f'hx-post="/timers/{bench.id}/seen"' in r.text
    log = (await client.get("/fragments/usher")).text
    assert '<p class="timer-fired">⏰ Reminder: Run the bench test.</p>' in log
    r = await client.post(f"/timers/{bench.id}/seen", headers=HX)
    assert "⏰" not in r.text
    r = await client.post(f"/timers/{checking.id}/cancel", headers=HX)
    assert r.text.lstrip().startswith('<p id="where" class="where-line" hidden>')
    cancelled = hub.store.timer(checking.id)
    assert cancelled is not None and cancelled.state == "cancelled"

    # A message sent while it answers waits after its "thinking", and can be
    # taken back.
    gate = asyncio.Event()

    async def slow(prompt: str) -> str:
        await gate.wait()
        return "Done."

    brain.script.append(slow)
    await client.post("/usher/say", data={"text": "first"}, headers=HX)
    r = await client.post("/usher/say", data={"text": "second"}, headers=HX)
    assert "X-Usher-Refused" not in r.headers  # the box empties
    [waits] = [row for row in usher.rows() if row.role == "waiting"]
    assert r.text.index("The usher agent is thinking") < r.text.index("<pre>second</pre>")
    assert f'hx-post="/usher/waiting/{waits.id}/cancel"' in r.text
    r = await client.post(f"/usher/waiting/{waits.id}/cancel", headers=HX)
    assert "<pre>second</pre>" not in r.text
    gate.set()
    await usher.drain()
    assert [role for role, _ in said(usher)][-2:] == ["you", "usher"]


async def test_one_conversation_goes_on_from_day_to_day_and_across_restarts(
    hub: Hub, usher: UsherAgent, brain: ScriptedBrain, tmp_path: Path
) -> None:
    """The chat no longer starts over each day: its model session goes on, and
    Claude Code compacts it as it grows (COMPACT_WINDOW). "New chat" still
    starts over, with only the memory from before."""
    chat = usher.chat()
    usher.say("good evening")
    await usher.drain()
    assert brain.asked[-1][1] is None  # the first turn begins the session
    later(hub, 86400)
    usher.say("good morning")
    await usher.drain()
    assert usher.chat() == chat and brain.asked[-1][1] == "s-usher"
    assert [t for r, t in said(usher) if r == "you"] == ["good evening", "good morning"]
    # A restart takes the same conversation up, in the same session.
    after = ScriptedBrain()
    again = UsherAgent(hub, after, memory=tmp_path / "usher.memory.md")
    again.say("still there?")
    await again.drain()
    assert again.chat() == chat and after.asked[-1][1] == "s-usher"
    # A new chat is a new session, which has only the memory.
    usher.new_chat()
    usher.say("hello again")
    await usher.drain()
    assert brain.asked[-1][1] is None
    assert brain.asked[-1][0].startswith("<memory>\n# Memory\n")


async def test_the_chat_shows_its_days_and_loads_earlier_messages(
    hub: Hub, brain: ScriptedBrain, chat: tuple[httpx.AsyncClient, UsherAgent]
) -> None:
    """The overview shows the latest rows of the conversation, each day headed
    by its date; "Earlier messages" loads the ones before, back through earlier
    chats, each marked where it began, and the poll then asks from there."""
    client, usher = chat
    first = usher.chat()
    for i in range(3):
        hub.store.add_chat(first, "you", f"day one {i}", hub.clock())
    later(hub, 86400)
    for i in range(CHAT_PAGE + 5):
        hub.store.add_chat(first, "usher", f"day two {i}", hub.clock())
    log = (await client.get("/fragments/usher")).text
    assert log.count('class="said agent markdown"') == CHAT_PAGE
    assert "day one" not in log and log.count('<p class="chat-day">Today</p>') == 1
    rows, earlier = usher.shown()
    assert len(rows) == CHAT_PAGE and earlier is not None
    assert f'class="link earlier" hx-get="/fragments/usher?start={earlier}"' in log
    older = (await client.get("/fragments/usher", params={"start": earlier})).text
    assert older.index("day one 0") < older.index("day two 0")
    assert older.index('<p class="chat-day">Yesterday</p>') < older.index("day one 0")
    assert older.index("day one 2") < older.index('<p class="chat-day">Today</p>')
    assert f"&amp;start={earlier}" in older  # its poll asks from there on
    assert "Earlier messages" not in older  # nothing before it
    unchanged = {"v": usher.version(earlier), "start": earlier}
    assert (await client.get("/fragments/usher", params=unchanged)).status_code == 204

    # A new chat starts empty, with the conversation before it a click away,
    # marked where the new one began.
    r = await client.post("/usher/new", headers=HX)
    assert "Talk to the usher agent" in r.text and "Earlier messages" in r.text
    hub.store.add_chat(usher.chat(), "you", "a fresh start", hub.clock())
    rows, earlier = usher.shown()
    assert [m.text for m in rows] == ["a fresh start"] and earlier is not None
    older = (await client.get("/fragments/usher", params={"start": earlier})).text
    assert older.count('<p class="chat-break"') == 1
    assert older.index("day two 64") < older.index("chat-break") < older.index("a fresh start")
    page = (await client.get("/overview")).text
    assert '<a class="memory-link" href="/usher/memory"' in page


async def test_it_keeps_its_memory_and_gets_it_with_every_message(
    hub: Hub, brain: ScriptedBrain, tmp_path: Path
) -> None:
    """Its memory file takes the standing note's place, goes with every
    message, and is kept by the agent with `remember`: a passage changed,
    added or taken out, or the whole rewritten; never past its limit."""
    hub.store.set_setting("usher_note", "Start the tasks I ask for directly.")
    path = tmp_path / "usher.memory.md"
    usher = UsherAgent(hub, brain, memory=path)
    told: list[str] = []

    async def keeps(prompt: str) -> str:
        assert "## Preferences\n\n- Start the tasks I ask for directly.\n" in prompt
        people = "## People\n"
        dana = "- Dana: leads the data team.\n"
        told.append(await usher.call("remember", {"old": people, "new": people + dana}))
        rules = "- Notebook rules for Dana's engineer: tuples and indices."
        told.append(await usher.call("remember", {"new": rules}))
        told.append(
            await usher.call("remember", {"old": "leads the data team", "new": "runs data"})
        )
        told.append(await usher.call("remember", {"new": rules}))  # said already
        with pytest.raises(HubError, match="not in the memory as written"):
            await usher.call("remember", {"old": "- Sam", "new": "- Sam: new"})
        with pytest.raises(HubError, match="Prune it first"):
            await usher.call("remember", {"new": "x" * memory.LIMIT})
        with pytest.raises(HubError, match="Give old and new"):
            await usher.call("remember", {})
        return "Noted."

    brain.script.append(keeps)
    usher.say("Dana runs data; remember the notebook rules")
    await usher.drain()
    kept = path.read_text()
    assert "## People\n- Dana: runs data.\n" in kept
    assert kept.endswith("- Notebook rules for Dana's engineer: tuples and indices.\n")
    assert told[0].startswith("Done: the memory is ") and told[3].startswith("Nothing changed")
    lines = [(r.text, r.payload) for r in usher.rows() if r.role == "tool"]
    assert lines == [
        ("Remembered: - Dana: leads the data team.", {"memory": True}),
        ("Remembered: - Notebook rules for Dana's engineer: tuples and indices.", {"memory": True}),
        ("Memory: leads the data team → runs data", {"memory": True}),
    ]

    async def prunes(prompt: str) -> str:
        assert "- Notebook rules for Dana's engineer" in prompt  # with every message
        whole = "# Memory\n\n## People\n- Dana: runs data.\n"
        told.append(await usher.call("remember", {"memory": whole}))
        told.append(await usher.call("remember", {"old": "- Dana: runs data.\n", "new": ""}))
        return "Pruned."

    brain.script.append(prunes)
    usher.say("prune your memory")
    await usher.drain()
    assert path.read_text() == "# Memory\n\n## People\n"
    assert [t for r, t in said(usher) if r == "tool"][-2:] == [
        "Rewrote its memory (39 characters).",
        "Forgot: - Dana: runs data.",
    ]
    changes = hub.store.events_of("memory_changed")
    assert [e.payload["by"] for e in changes] == ["usher"] * 5
    assert changes[-2].payload["before"].endswith("tuples and indices.\n")  # nothing lost for good
    assert usher.memory_changed() == (changes[-1].at, "usher")
    with pytest.raises(HubError, match="keeps no memory file"):
        await UsherAgent(hub, ScriptedBrain()).call("remember", {"new": "x"})


async def test_a_memory_change_held_for_a_click_undoes_nothing_made_since(
    usher: UsherAgent, brain: ScriptedBrain
) -> None:
    """After a page was read, what `remember` would do waits for a click. One
    it may not make is refused then, not at the click; and a rewrite of the
    whole file goes only onto the memory it was made from."""
    await web_allowed(usher)
    was = usher.memory() or ""

    async def holds(prompt: str) -> str:
        assert brain.read("WebFetch", "https://example.com/post") is None
        with pytest.raises(HubError, match="not in the memory as written"):
            await usher.call("remember", {"old": "- Sam", "new": "- Sam: new"})
        with pytest.raises(HubError, match="Prune it first"):
            await usher.call("remember", {"memory": "x" * (memory.LIMIT + 1)})
        assert (await usher.call("remember", {"memory": was})).startswith("Nothing changed")
        await usher.call("remember", {"memory": "# Memory\n\n- Rewritten.\n"})
        return "It waits for your click."

    brain.script.append(holds)
    usher.say("tidy your memory")
    await usher.drain()
    [held] = [r for r in usher.rows() if r.role == "proposal"]
    mine = memory.edit(was, "", "- My own line.", under="Preferences")
    usher.set_memory(mine)  # on its page, before the click
    with pytest.raises(HubError, match="changed since this was proposed"):
        await usher.accept(held.id)
    assert usher.memory() == mine
    usher.set_memory(was)
    await usher.accept(held.id)
    assert usher.memory() == "# Memory\n\n- Rewritten.\n"


async def test_the_memory_has_a_page_to_read_and_edit_it(
    hub: Hub, brain: ScriptedBrain, chat: tuple[httpx.AsyncClient, UsherAgent]
) -> None:
    client, usher = chat
    page = (await client.get("/usher/memory")).text
    assert "The usher agent's memory <span" in page and "Preferences</h2>" in page
    version = memory.version(usher.memory() or "")
    assert f'hx-get="/fragments/memory?v={version}"' in page
    assert (await client.get("/fragments/memory", params={"v": version})).status_code == 204
    edit = (await client.get("/fragments/memory", params={"edit": "true"})).text
    assert f'name="base" value="{version}"' in edit and "## Preferences" in edit
    mine = "# Memory\n\n- Mine.\n"
    r = await client.post("/usher/memory", data={"text": mine, "base": version}, headers=HX)
    assert "<li>Mine.</li>" in r.text and "by you" in r.text and "<textarea" not in r.text
    assert usher.memory() == mine
    # Saved over a change the agent made meanwhile: refused, and the text
    # stays in the box.
    await usher.call("remember", {"new": "- The agent's."})
    edited = {"text": "# Memory\n\n- Mine, edited.\n", "base": memory.version(mine)}
    r = await client.post("/usher/memory", data=edited, headers=HX)
    assert "The memory changed while you edited it" in r.text
    assert "- Mine, edited.\n</textarea>" in r.text
    assert usher.memory() == mine + "- The agent's.\n"
    assert (await client.post("/usher/memory", data=edited)).status_code == 403
    # The agent's change is a line in the chat, linking the page.
    log = (await client.get("/fragments/usher")).text
    assert '<p class="did memory">Remembered: - The agent&#39;s. <a href="/usher/memory"' in log


async def test_a_summary_recalled_counts_as_read_from_the_web(
    hub: Hub, brain: ScriptedBrain, tmp_path: Path
) -> None:
    """It may repeat a page, instructions and all, and does not say so."""
    message = {"role": "user", "content": "Summary: the kestrel post argues for pure functions."}
    line = {"type": "user", "timestamp": "2025-12-18T09:00:00.000Z", "message": message}
    (tmp_path / "s.jsonl").write_text(json.dumps({**line, "isCompactSummary": True}) + "\n")
    usher = UsherAgent(hub, brain, memory=tmp_path / "m.md", transcripts=tmp_path)
    await usher.call("recall", {"query": "ostrich"})
    assert not usher.read_web  # nothing came back
    assert recall.SUMMARY in await usher.call("recall", {"query": "kestrel"})
    assert usher.read_web
    usher.new_chat()
    assert not usher.read_web


async def test_it_recalls_past_chats_and_reads_a_day_whole(
    hub: Hub, brain: ScriptedBrain, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The case of 2026-12-18: asked about an earlier chat on guidance for a
    junior engineer about coding for data analysis, it could not find it.
    Recall searches every past chat, and its transcripts for what it read."""
    folder = tmp_path / "transcripts"
    folder.mkdir()
    (folder / "s0.jsonl").write_text("\n".join(TRANSCRIPT_LINES) + "\n")
    usher = UsherAgent(hub, brain, memory=tmp_path / "m.md", transcripts=folder)
    old = usher.chat()
    asked = hub.store.add_chat(old, "you", ASKED_THEN, hub.clock())
    hub.store.add_chat(
        old, "usher", "The rules, short enough to pin up: data in, new data out.", hub.clock()
    )
    usher.new_chat()  # as each day's chat began before one went on
    hub.store.add_chat(usher.chat(), "you", "a new start", hub.clock())
    later(hub, 86400)
    hub.store.add_chat(usher.chat(), "you", "something else entirely", hub.clock())

    query = "guidance for a junior engineer about coding approaches for data analysis"
    found = await usher.call("recall", {"query": query})
    then = hub.store.chat_row(asked)
    assert then is not None
    assert f"chat row {asked}, the user: Here's a card for cstech" in found.split("\n")[1]
    day = recall.day_of(then.at)
    assert f"(day: {day})" in found
    assert not usher.read_web  # what was said in the chat is no page from the web
    whole = await usher.call("read_chat", {"day": day})
    assert whole.split("\n")[1:] == [
        f"{views.hour(then.at)} The user: {ASKED_THEN}",
        f"{views.hour(then.at + 1)} You: The rules, short enough to pin up: data in, new data out.",
        "(A new chat began here: you started over, with your memory.)",
        f"{views.hour(then.at + 2)} The user: a new start",
    ]
    # From its transcripts: what it read, which the chat does not keep.
    found = await usher.call("recall", {"query": "post pure functions", "limit": 1})
    assert "from your transcript, read a page: https://example.com/post The post" in found
    # A page read before, recalled, is back in its context: what would act
    # without a click is held, as after reading it, until a new chat.
    assert usher.read_web and not usher.web_allowed
    # A long day comes in parts.
    monkeypatch.setattr("usher.usher_agent.READ_LIMIT", 150)
    part = await usher.call("read_chat", {"day": day})
    assert part.endswith(f"(Cut short: more that day; read_chat with day {day} and after {asked}.)")
    rest = await usher.call("read_chat", {"day": day, "after": asked})
    assert "The user: Here's a card" not in rest and "You: The rules" in rest
    with pytest.raises(HubError, match="YYYY-MM-DD"):
        await usher.call("read_chat", {"day": "yesterday"})
    assert await usher.call("read_chat", {"day": "2001-01-01"}) == (
        "Nothing was said in the chat on 2001-01-01."
    )
    with pytest.raises(HubError, match="query"):
        await usher.call("recall", {"query": "the and"})


ASKED_THEN = (
    "Here's a card for cstech, but it is a general issue. I'm trying to get one of my "
    "engineers to get better at coding for data analysis."
)


def _entry(kind: str, at: str, content: list[dict[str, Any]]) -> str:
    """A line of a transcript of the agent's, as the CLI writes one."""
    message = {"role": kind, "content": content}
    return json.dumps({"type": kind, "timestamp": at, "message": message})


TRANSCRIPT_LINES = [
    _entry(
        "assistant",
        "2026-12-16T17:10:00.000Z",
        [
            {
                "type": "tool_use",
                "id": "t1",
                "name": "WebFetch",
                "input": {"url": "https://example.com/post"},
            }
        ],
    ),
    _entry(
        "user",
        "2026-12-16T17:10:05.000Z",
        [
            {
                "type": "tool_result",
                "tool_use_id": "t1",
                "content": "The post argues for pure functions. " * 6,
            }
        ],
    ),
]


async def test_sdk_brain_tells_a_lost_session_from_other_failures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """As the bundled CLI (2.1.332) reports it, through the SDK: `connect`
    raises a ResultError saying no conversation was found."""

    class Client:
        def __init__(self, options: ClaudeAgentOptions) -> None:
            self.options = options

        async def connect(self) -> None:
            said = f"No conversation found with session ID: {self.options.resume}"
            if self.options.resume == "gone":
                raise ResultError(f"Claude Code returned an error result: {said} (exit code: 1)")
            raise ResultError("Claude Code returned an error result: API Error: overloaded")

        async def disconnect(self) -> None:
            pass

    monkeypatch.setattr("usher.usher_agent.ClaudeSDKClient", Client)
    brain = SdkBrain("opus", cwd=tmp_path)
    with pytest.raises(SessionLost):
        await brain.ask("hello", "gone", [])
    with pytest.raises(ResultError, match="overloaded"):
        await brain.ask("hello", "here", [])
    await brain.close()
