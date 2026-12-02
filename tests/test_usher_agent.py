"""The usher agent, with a scripted brain that calls its tools as a model would."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence

import httpx
import pytest

from usher.cards import Action
from usher.hub import Hub, HubError
from usher.usher_agent import BRIEF, Tool, UsherAgent
from usher.web import create_app

from conftest import ScriptedAgent, make_repo, waits

pytestmark = pytest.mark.anyio
HX = {"HX-Request": "true"}

Turn = Callable[[str], Awaitable[str]]


class ScriptedBrain:
    """Each turn runs the next scripted step, which may call the agent's tools
    through `UsherAgent.call`, and returns the agent's text."""

    def __init__(self) -> None:
        self.script: list[Turn] = []
        self.asked: list[tuple[str, str | None]] = []  # each prompt, and its session
        self.failure: Exception | None = None
        self.closed = False

    async def ask(
        self, prompt: str, session_id: str | None, tools: Sequence[Tool]
    ) -> tuple[str, str | None]:
        self.asked.append((prompt, session_id))
        if self.failure is not None:
            raise self.failure
        text = await self.script.pop(0)(prompt) if self.script else "Noted."
        return text, "s-usher"

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def brain() -> ScriptedBrain:
    return ScriptedBrain()


@pytest.fixture
def usher(hub: Hub, brain: ScriptedBrain) -> UsherAgent:
    return UsherAgent(hub, brain)


def said(usher: UsherAgent) -> list[tuple[str, str]]:
    return [(r.role, r.text) for r in usher.rows()]


async def test_it_sees_where_things_stand_and_sets_the_focus(
    hub: Hub, usher: UsherAgent, brain: ScriptedBrain
) -> None:
    hub.send("alpha", "fix the login bug")
    await hub.drain()

    async def stay(prompt: str) -> str:
        assert prompt.startswith("<usher_state>\n")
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
        await usher.call("remember", {"note": "mornings are for alpha"})
        return "Done."

    brain.script.append(act)
    usher.say("beta matters more; park alpha's card for an hour; mornings are for alpha")
    await usher.drain()
    assert hub.project("beta").weight == 5
    assert [c.id for c in hub.parked()] == [card.id]
    assert hub.store.setting("usher_note") == "mornings are for alpha"
    weight = [e for e in hub.store.events("beta") if e.type == "weight_changed"]
    assert weight[-1].payload == {"weight": 5, "by": "usher", "why": "it matters more"}
    assert "The user's standing note: mornings are for alpha" in usher.snapshot()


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
    assert [s.prompt for s in agent.sent] == ["Run the tests, then commit."]  # as the user edited it
    with pytest.raises(HubError, match="already dealt with"):
        await usher.accept(send.id)
    usher.dismiss(task.id)
    assert hub.store.chat_row(task.id).payload["status"] == "dismissed"  # pyright: ignore[reportOptionalMemberAccess]


async def test_it_starts_a_task_chris_asks_for_and_links_it(
    hub: Hub, usher: UsherAgent, brain: ScriptedBrain, agent: ScriptedAgent
) -> None:
    make_repo(hub.project("alpha").path)
    told: list[str] = []  # what start_task tells the model

    async def start(prompt: str) -> str:
        told.append(
            await usher.call("start_task", {"project": "alpha", "instruction": "Add CSV export"})
        )
        name = hub.names[-1]
        return f"Started [{name}](/projects/{name}): adds CSV export."

    brain.script.append(start)
    usher.say("start a task in alpha to add CSV export")
    await usher.drain()
    await hub.drain()
    name = hub.names[-1]
    task = hub.project(name)
    assert (task.repo, task.worktree) == ("alpha", True)
    # As the Start button does: its own session, sent the instruction.
    assert [s.prompt for s in agent.sent if s.spec.cwd == task.path] == ["Add CSV export"]
    assert told == [
        f"Started {name}, a task of alpha on branch {task.branch}. "
        f"Link it in your reply as [{name}](/projects/{name})."
    ]
    # No proposal and no click; the reply, which links it, is kept as written.
    assert said(usher) == [
        ("you", "start a task in alpha to add CSV export"),
        ("usher", f"Started [{name}](/projects/{name}): adds CSV export."),
    ]

    # A reply that leaves the link out gets it; a refusal starts nothing.
    async def forget(prompt: str) -> str:
        await usher.call("start_task", {"project": "alpha", "instruction": "Fix the login bug"})
        with pytest.raises(HubError, match="not in a git repository"):
            await usher.call("start_task", {"project": "beta", "instruction": "Add a page"})
        return "On it."

    brain.script.append(forget)
    usher.say("and one to fix the login bug; and one in beta to add a page")
    await usher.drain()
    second = hub.names[-1]
    assert second != name and hub.project(second).repo == "alpha"
    assert said(usher)[-1] == ("usher", f"On it.\n\nStarted [{second}](/projects/{second}).")

    # A turn that fails after starting one still links it.
    async def fail(prompt: str) -> str:
        await usher.call("start_task", {"project": "alpha", "instruction": "Write the docs"})
        raise RuntimeError("connection lost")

    brain.script.append(fail)
    usher.say("and one to write the docs")
    await usher.drain()
    third = hub.names[-1]
    assert said(usher)[-2:] == [
        ("note", "The usher agent could not answer: connection lost"),
        ("usher", f"Started [{third}](/projects/{third})."),
    ]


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


@pytest.fixture
async def chat(
    hub: Hub, brain: ScriptedBrain
) -> AsyncIterator[tuple[httpx.AsyncClient, UsherAgent]]:
    app = create_app(hub, brain=brain)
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


async def test_the_link_to_a_started_task_follows_it(
    hub: Hub,
    brain: ScriptedBrain,
    agent: ScriptedAgent,
    chat: tuple[httpx.AsyncClient, UsherAgent],
) -> None:
    client, usher = chat
    make_repo(hub.project("alpha").path)
    release = asyncio.Event()
    agent.then(waits(release))  # the task works until released

    async def start(prompt: str) -> str:
        await usher.call("start_task", {"project": "alpha", "instruction": "Add CSV export"})
        return "Adds CSV export."  # the link is added

    brain.script.append(start)
    await client.post("/usher/say", data={"text": "start a task to add CSV export"}, headers=HX)
    await usher.drain()
    name = hub.names[-1]
    log = (await client.get("/fragments/usher")).text
    assert f'<a href="/projects/{name}">{name}</a>' in log

    async def goes_to() -> str:
        r = await client.get(f"/projects/{name}")
        assert r.status_code == 303
        return r.headers["location"]

    # While it works with no card: its row on the overview, which opens it.
    assert await goes_to() == f"/overview#row-{name}"
    assert f'id="status-{name}"' in (await client.get("/overview")).text
    # Its card, once one waits.
    release.set()
    await hub.drain()
    [card] = hub.store.open_cards(name)
    assert await goes_to() == f"/projects/{name}/card"
    # Off the overview once its card is closed: its transcript.
    hub.act(card.id, Action.CLOSE)
    await hub.drain()
    assert await goes_to() == f"/projects/{name}/transcript#end"
    assert (await client.get("/projects/nothing")).status_code == 404
