"""The weekly read's time, and how a turned-down suggestion is kept in the
usher agent's memory and from being made again (suggest.py)."""

from __future__ import annotations

import datetime as dt
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from usher import memory, suggest
from usher.hub import Hub, HubError
from usher.usher_agent import UsherAgent
from usher.web import create_app

from conftest import Clock, ScriptedAgent, ScriptedBrain, make_repo, said

HX = {"HX-Request": "true"}


@pytest.fixture
def new_york(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def local(text: str) -> float:
    return dt.datetime.strptime(text, "%Y-%m-%d %H:%M").timestamp()


def test_the_weekly_read_comes_on_mondays_at_nine(new_york: None) -> None:
    monday = local("2026-12-28 09:00")
    assert suggest.first_due(local("2026-12-23 15:00")) == monday  # a Wednesday
    assert suggest.first_due(local("2026-12-27 23:00")) == monday
    assert suggest.first_due(local("2026-12-28 08:59")) == monday
    assert suggest.first_due(monday) == local("2027-01-04 09:00")  # not the moment it is due
    # The clocks change on 2027-03-14: 09:00 still.
    assert suggest.first_due(local("2027-03-08 10:00")) == local("2027-03-15 09:00")


def test_a_turned_down_feature_is_a_line_in_the_memory_read_back(new_york: None) -> None:
    """Usher writes the line, and reads it back: its day, title and count. A
    line the user rewrote past reading, or wrote themselves, is not one."""
    at = local("2026-12-28 09:30")
    line = suggest.turned_down_line(
        "A key for merge and close", "you typed it on 14 cards (and the button 0)", 14, at
    )
    assert line == (
        '- Turned down, a feature for Usher, 2026-12-28: "A key for merge and close" (count 14).'
        " Seen then: you typed it on 14 cards (and the button 0)"
    )
    plain = suggest.turned_down_line('Say "why" on a card', "it waits", None, at)
    text = memory.add_under(memory.seed(), suggest.HEADING, f"{line}\n{plain}")
    text += "- Turned down a trip to Paris.\n"  # the user's own, in their words
    assert suggest.turned_down(text) == [
        suggest.TurnedDown("2026-12-28", "A key for merge and close", 14),
        suggest.TurnedDown("2026-12-28", 'Say "why" on a card', None),
    ]


def test_a_turned_down_suggestion_comes_again_only_once_its_pattern_has_doubled() -> None:
    turned = [
        suggest.TurnedDown("2026-12-21", "A key for merge and close", 14),
        suggest.TurnedDown("2026-12-21", "No number", None),
    ]
    # A new title may be suggested.
    assert suggest.refused("Group changes by folder", 5, False, turned) is None
    # The same title, but for case, spacing and punctuation, is refused, saying how.
    refused = suggest.refused("a key for  merge-and-close.", 20, False, turned)
    assert refused is not None
    assert "turned down on 2026-12-21, when its pattern counted 14" in refused
    assert "again: true" in refused
    # Said to be made again, it must count twice what it did.
    assert "short of 2 times that" in str(
        suggest.refused("A key for merge and close", 27, True, turned)
    )
    assert suggest.refused("A key for merge and close", 28, True, turned) is None
    assert "count:" in str(suggest.refused("A key for merge and close", None, True, turned))
    # One with no number is the agent's to judge.
    assert suggest.refused("No number", 3, True, turned) is None


# The usher agent's weekly read, and the features it suggests


@pytest.fixture
def usher(hub: Hub, brain: ScriptedBrain, tmp_path: Path) -> UsherAgent:
    """An agent whose Usher repo is alpha's folder, so alpha stands for Usher,
    with a memory."""
    make_repo(hub.project("alpha").path)
    return UsherAgent(
        hub, brain, hub.project("alpha").path, memory=tmp_path / "m.md", weekly_read=True
    )


@pytest.fixture
def brain() -> ScriptedBrain:
    return ScriptedBrain()


MERGE: dict[str, Any] = {
    "title": "A key for merge and close",
    "instruction": "Add a key for Merge and close on a task's card.",
    "pattern": "you typed 'merge and close' on 14 cards and used its button on 0",
    "count": 14,
}


def feature(title: str) -> dict[str, Any]:
    return {"title": title, "instruction": f"Build {title}.", "pattern": "seen 5 times"}


@pytest.mark.anyio
async def test_the_weekly_read_suggests_features_and_one_turned_down_is_not_made_again(
    hub: Hub, usher: UsherAgent, brain: ScriptedBrain, agent: ScriptedAgent
) -> None:
    clock = cast(Clock, hub.clock)
    usher.ensure_weekly_read()
    [t] = hub.store.timers()
    assert (t.text, t.wake, t.every, t.until) == (suggest.WEEKLY_TEXT, True, suggest.WEEK, None)
    assert t.due_at == suggest.first_due(t.set_at)
    assert f"Usher's own, which wakes you for the weekly read: {suggest.WEEKLY_TEXT}" in (
        usher.snapshot()
    )
    for _ in range(2):  # what the user typed again and again
        hub.store.log("beta", "instruction_sent", {"text": "Merge and close"}, clock())
    told: list[str] = []

    async def weekly(prompt: str) -> str:
        # As every turn: the memory, then where things stand, then the read.
        assert prompt.startswith("<memory>\n# Memory\n")
        assert "</memory>\n\n<usher_state>\n" in prompt
        assert "<weekly_read>\nSince " in prompt
        assert '- 2 times: "merge and close"' in prompt  # the words of their replies
        assert "none the user turned down (your memory, under Decisions)" in prompt
        for f in (MERGE, feature("Wider chat"), feature("Group changes by folder")):
            told.append(await usher.call("suggest_feature", f))
        with pytest.raises(HubError, match="3 suggested already"):
            await usher.call("suggest_feature", feature("One too many"))
        return "Your week in Usher: three features to suggest.\n\nYou typed ..."

    brain.script.append(weekly)
    clock.now = t.due_at
    usher.tick()
    assert usher.busy
    await usher.drain()
    assert [role for role, _ in said(usher)] == [
        "timer",
        "proposal",
        "proposal",
        "proposal",
        "usher",
    ]
    assert said(usher)[0] == ("timer", suggest.WEEKLY_TEXT)
    merge, wider, _ = [r for r in usher.rows() if r.role == "proposal"]
    p = merge.payload
    assert (p["kind"], p["project"], p["title"], p["why"], p["text"], p["status"]) == (
        "task",
        "alpha",
        MERGE["title"],
        MERGE["pattern"],
        MERGE["instruction"],
        "open",
    )
    assert told[0].startswith("Suggested. The user sees it above your answer")
    assert agent.sent == []  # nothing starts until the user clicks
    # Its first line shows in the bar, and the read comes again next week.
    [notice] = hub.store.timer_notices()
    assert notice.notice == "Your week in Usher: three features to suggest."
    again = hub.store.timer(t.id)
    assert again is not None and again.state == "pending"
    week = dt.datetime.fromtimestamp(t.due_at) + dt.timedelta(days=7)
    assert dt.datetime.fromtimestamp(again.due_at) == week

    # One started, one turned down: that one is kept in the memory, under
    # Decisions, as the user's change; nothing else is kept of either.
    assert (await usher.accept(wider.id)).startswith("Started alpha-")
    await hub.drain()
    assert [s.prompt for s in agent.sent] == ["Build Wider chat."]  # theirs, by their click
    usher.dismiss(merge.id)
    with pytest.raises(HubError, match="already dealt with"):
        usher.dismiss(wider.id)
    kept = usher.memory() or ""
    day = dt.date.fromtimestamp(clock()).isoformat()
    assert kept.endswith(
        f'## Decisions\n\n- Turned down, a feature for Usher, {day}: "{MERGE["title"]}" '
        f"(count 14). Seen then: {MERGE['pattern']}\n"
    )
    assert suggest.turned_down(kept) == [suggest.TurnedDown(day, MERGE["title"], 14)]
    assert hub.store.last_event("memory_changed").payload["by"] == "you"  # pyright: ignore[reportOptionalMemberAccess]
    decided = [
        (e.payload["title"], e.payload["state"]) for e in hub.store.events_of("suggestion_decided")
    ]
    assert decided == [("Wider chat", suggest.STARTED), (MERGE["title"], suggest.TURNED_DOWN)]

    # Next week it is not made again, unless its pattern has doubled; and the
    # agent may not take its line out of the memory as it prunes.
    async def next_week(prompt: str) -> str:
        assert f'"{MERGE["title"]}" (count 14)' in prompt  # in its memory, with every message
        with pytest.raises(HubError, match="was turned down on"):
            await usher.call("suggest_feature", MERGE | {"title": "A key for Merge-and-Close."})
        with pytest.raises(HubError, match="short of 2 times that"):
            await usher.call("suggest_feature", MERGE | {"count": 20, "again": True})
        with pytest.raises(HubError, match="takes out the user's decisions"):
            await usher.call("remember", {"memory": memory.seed()})
        told.append(await usher.call("suggest_feature", MERGE | {"count": 30, "again": True}))
        return "Your week in Usher: the merge key again, typed on 30 cards."

    brain.script.append(next_week)
    usher.dismiss_notice(t.id)
    clock.now = again.due_at
    usher.tick()
    await usher.drain()
    assert told[-1].startswith("Suggested.")
    assert [r.role for r in usher.rows()][-3:] == ["timer", "proposal", "usher"]  # one chat, on
    assert [n.notice for n in hub.store.timer_notices()] == [
        "Your week in Usher: the merge key again, typed on 30 cards."
    ]
    # The user takes the line out on the memory page: it may come again.
    usher.set_memory(memory.seed())
    assert suggest.turned_down(usher.memory() or "") == []


@pytest.mark.anyio
async def test_usher_sets_the_weekly_read_once_and_a_cancelled_one_stays_off(
    hub: Hub, usher: UsherAgent, brain: ScriptedBrain
) -> None:
    without = UsherAgent(hub, brain)  # as in tests and the demo
    without.start()
    await without.shutdown()
    assert hub.store.timers() == []
    usher.start()  # as the hub starts
    await usher.shutdown()
    [t] = hub.store.timers()
    usher.ensure_weekly_read()
    assert hub.store.timers() == [t]
    usher.cancel_timer(t.id)  # by its button on the overview, or as the agent asked
    UsherAgent(hub, brain, weekly_read=True).ensure_weekly_read()  # the next hub
    assert hub.store.timers() == []


@pytest.mark.anyio
async def test_a_feature_is_suggested_only_as_a_task_in_usher_s_repo(
    hub: Hub, usher: UsherAgent, brain: ScriptedBrain
) -> None:
    with pytest.raises(HubError, match="Usher's own repo is not a project here"):
        await UsherAgent(hub, brain).call("suggest_feature", MERGE)
    with pytest.raises(HubError, match="title, instruction and pattern"):
        await usher.call("suggest_feature", MERGE | {"pattern": " "})
    assert [r for r in usher.rows() if r.role == "proposal"] == []


@pytest.mark.anyio
async def test_a_suggested_feature_in_the_chat(
    hub: Hub, brain: ScriptedBrain, tmp_path: Path
) -> None:
    make_repo(hub.project("alpha").path)
    app = create_app(
        hub, brain=brain, usher_repo=hub.project("alpha").path, usher_memory=tmp_path / "m.md"
    )
    usher = cast(UsherAgent, app.state.usher)

    async def one(prompt: str) -> str:
        await usher.call("suggest_feature", MERGE)
        return "One feature would help."

    brain.script.append(one)
    usher.say("what should Usher do better?")
    await usher.drain()
    [p] = [r for r in usher.rows() if r.role == "proposal"]
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        log = (await client.get("/fragments/usher")).text
        assert (
            "A feature for Usher: <strong>A key for merge and close</strong>, a task in alpha"
            in log
        )
        assert '<p class="seen">Seen: you typed &#39;merge and close&#39; on 14 cards' in log
        assert "Add a key for Merge and close on a task&#39;s card.</textarea>" in log
        assert ">Start task</button>" in log and ">Turn down</button>" in log
        r = await client.post(f"/usher/proposals/{p.id}/dismiss", headers=HX)
        assert (
            '<p class="proposal dismissed">Turned down: A key for merge and close, kept in its '
            '<a href="/usher/memory" target="_blank">memory</a>: not suggested again unless its '
            "pattern doubles.</p>"
        ) in r.text
        page = (await client.get("/usher/memory")).text
        assert "Turned down, a feature for Usher" in page  # where the user sees and edits it


@pytest.mark.anyio
async def test_features_turned_down_under_the_table_of_before_go_into_the_memory(
    hub: Hub, brain: ScriptedBrain, tmp_path: Path, new_york: None
) -> None:
    """master on 2026-12-23 kept turned-down features in a `suggestions`
    table, which the running hub may have filled. As a hub of this code
    starts, each is carried into the memory once, the table left as it was."""
    conn = hub.store._conn  # pyright: ignore[reportPrivateUsage]
    conn.execute(
        "CREATE TABLE suggestions (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL,"
        " title TEXT NOT NULL, pattern TEXT NOT NULL, count REAL, state TEXT NOT NULL"
        " DEFAULT 'open', decided_at REAL, task TEXT, again_of INTEGER)"
    )
    day = local("2026-12-23 10:00")
    for title, state in (("A key for merge and close", "turned down"), ("Wider chat", "started")):
        conn.execute(
            "INSERT INTO suggestions (at, title, pattern, count, state, decided_at)"
            " VALUES (?, ?, 'typed 14 times', 14, ?, ?)",
            (day, title, state, day),
        )
    usher = UsherAgent(hub, brain, memory=tmp_path / "m.md")
    usher.start()
    await usher.shutdown()
    kept = usher.memory() or ""
    assert suggest.turned_down(kept) == [
        suggest.TurnedDown("2026-12-23", "A key for merge and close", 14)
    ]
    usher.set_memory(memory.seed())  # the user takes it out on the memory page
    again = UsherAgent(hub, brain, memory=tmp_path / "m.md")
    again.start()  # the next hub: carried once, not again
    await again.shutdown()
    assert suggest.turned_down(again.memory() or "") == []
    assert [r[0] for r in hub.store.old_turned_down()] == ["A key for merge and close"]
