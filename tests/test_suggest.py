"""The weekly read's time, and how a turned-down suggestion is kept from
being made again (suggest.py)."""

from __future__ import annotations

import datetime as dt
import time
from collections.abc import Iterator
from typing import Any, cast

import httpx
import pytest

from usher import suggest
from usher.db import SuggestionRow
from usher.hub import Hub, HubError
from usher.usher_agent import UsherAgent
from usher.web import create_app

from conftest import Clock, ScriptedAgent, make_repo
from test_usher_agent import HX, ScriptedBrain, said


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


def row(
    id: int,
    title: str,
    count: float | None = 14,
    state: str = suggest.TURNED_DOWN,
    task: str | None = None,
    at: float = 0.0,
) -> SuggestionRow:
    pattern = f"you typed it on {count:g} cards" if count is not None else "it waits"
    return SuggestionRow(id, at, title, pattern, count, state, at, task, None)


def test_a_turned_down_suggestion_comes_again_only_once_its_pattern_has_doubled(
    new_york: None,
) -> None:
    turned = row(3, "A key for merge and close")
    past = [row(1, "Wider chat", state="open"), turned, row(4, "No number", count=None)]
    # A new title, or one only started or left open, may be suggested.
    assert suggest.refused("Group changes by folder", 5, None, past) is None
    assert suggest.refused("Wider chat", 5, None, past) is None
    # The same title, but for case, spacing and punctuation, is refused, saying how.
    refused = suggest.refused("a key for  merge-and-close.", 20, None, past)
    assert refused is not None
    assert "turned down" in refused and "again_of: 3" in refused and "(14)" in refused
    # Named again, it must count twice what it did.
    assert "short of 2 times that" in str(suggest.refused("Key", 27, 3, past))
    assert suggest.refused("Key", 28, 3, past) is None
    assert "count:" in str(suggest.refused("Key", None, 3, past))
    assert "no turned-down suggestion 1" in str(suggest.refused("Wider chat", 9, 1, past))
    # One with no number is the agent's to judge.
    assert suggest.refused("No number", 3, 4, past) is None


def test_what_the_agent_sees_of_what_it_suggested_before(new_york: None) -> None:
    now = local("2026-12-28 09:00")
    assert suggest.past([], now).endswith("none yet.")
    week = local("2026-12-21 09:00")
    seen = suggest.past(
        [
            row(1, "Old and done", state=suggest.STARTED, task="usher-old", at=week - 90 * 86400),
            row(2, "A key for merge and close", at=week),
            row(3, "Wider chat", state=suggest.STARTED, task="usher-wider-chat", at=week),
            row(4, "Group changes", state="open", at=week),
        ],
        now,
    )
    assert seen.splitlines() == [
        "Features you suggested for Usher before (suggest_feature):",
        "Turned down by the user: suggest none of these again unless its pattern has grown "
        "to 2 times what it was, and then with again_of.",
        '- suggestion 2, "A key for merge and close", turned down Mon 21 Dec; its pattern '
        "then: you typed it on 14 cards (count 14).",
        "The rest, the latest first:",
        '- suggestion 4, "Group changes": suggested Mon 21 Dec, neither started nor turned down.',
        '- suggestion 3, "Wider chat": started Mon 21 Dec as the task usher-wider-chat.',
    ]  # one started long ago is no longer listed


# The usher agent's weekly read, and the features it suggests


@pytest.fixture
def brain() -> ScriptedBrain:
    return ScriptedBrain()


@pytest.fixture
def usher(hub: Hub, brain: ScriptedBrain) -> UsherAgent:
    """An agent whose Usher repo is alpha's folder, so alpha stands for Usher."""
    make_repo(hub.project("alpha").path)
    return UsherAgent(hub, brain, hub.project("alpha").path, weekly_read=True)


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
        assert "<usher_state>\n" in prompt  # after its memory, where it keeps one
        assert "<weekly_read>\nSince " in prompt
        assert '- 2 times: "merge and close"' in prompt  # the words of their replies
        assert "Features you suggested for Usher before (suggest_feature): none yet." in prompt
        assert "This is the weekly read, which Usher runs on its own" in prompt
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
    assert told[0].startswith(f"Suggested (suggestion {p['suggestion']}).")
    assert agent.sent == []  # nothing starts until the user clicks
    # Its first line shows in the bar, and the read comes again next week.
    [notice] = hub.store.timer_notices()
    assert notice.notice == "Your week in Usher: three features to suggest."
    again = hub.store.timer(t.id)
    assert again is not None and again.state == "pending"
    week = dt.datetime.fromtimestamp(t.due_at) + dt.timedelta(days=7)
    assert dt.datetime.fromtimestamp(again.due_at) == week

    # One started, one turned down, one left; each kept in the database.
    assert (await usher.accept(wider.id)).startswith("Started alpha-")
    await hub.drain()
    assert [s.prompt for s in agent.sent] == ["Build Wider chat."]  # theirs, by their click
    usher.dismiss(merge.id)
    with pytest.raises(HubError, match="already dealt with"):
        usher.dismiss(wider.id)
    kept = {s.title: s for s in hub.store.suggestions()}
    task = kept["Wider chat"].task
    assert kept["Wider chat"].state == suggest.STARTED and task and task.startswith("alpha-")
    assert (kept[MERGE["title"]].state, kept[MERGE["title"]].count) == (suggest.TURNED_DOWN, 14)
    assert kept["Group changes by folder"].state == "open"
    decided = [e.payload["state"] for e in hub.store.events_of("suggestion_decided")]
    assert decided == [suggest.STARTED, suggest.TURNED_DOWN]
    turned = p["suggestion"]
    used = await usher.call("usage", {})
    assert f'- suggestion {turned}, "{MERGE["title"]}", turned down ' in used
    assert f"its pattern then: {MERGE['pattern']} (count 14)." in used
    assert f"as the task {task}." in used and '"Group changes by folder": suggested ' in used

    # Next week it is not made again, unless its pattern has doubled.
    async def next_week(prompt: str) -> str:
        assert f'- suggestion {turned}, "{MERGE["title"]}", turned down ' in prompt
        with pytest.raises(HubError, match="was turned down on"):
            await usher.call("suggest_feature", MERGE | {"title": "A key for Merge-and-Close."})
        with pytest.raises(HubError, match="short of 2 times that"):
            await usher.call("suggest_feature", MERGE | {"count": 20, "again_of": turned})
        told.append(await usher.call("suggest_feature", MERGE | {"count": 30, "again_of": turned}))
        return "Your week in Usher: the merge key again, typed on 30 cards."

    brain.script.append(next_week)
    usher.dismiss_notice(t.id)
    clock.now = again.due_at
    usher.tick()
    await usher.drain()
    newest = hub.store.suggestions()[-1]
    assert (newest.title, newest.count, newest.again_of) == (MERGE["title"], 30, turned)
    # The same conversation, a week on: its latest turn.
    assert [r.role for r in usher.rows()][-3:] == ["timer", "proposal", "usher"]
    assert [n.notice for n in hub.store.timer_notices()] == [
        "Your week in Usher: the merge key again, typed on 30 cards."
    ]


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
    with pytest.raises(HubError, match="no turned-down suggestion 7"):
        await usher.call("suggest_feature", MERGE | {"again_of": 7})
    assert hub.store.suggestions() == []


@pytest.mark.anyio
async def test_a_suggested_feature_in_the_chat(hub: Hub, brain: ScriptedBrain) -> None:
    make_repo(hub.project("alpha").path)
    app = create_app(hub, brain=brain, usher_repo=hub.project("alpha").path)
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
            '<p class="proposal dismissed">Turned down: A key for merge and close. Usher won\'t '
            "suggest it again unless its pattern grows markedly.</p>"
        ) in r.text
    [s] = hub.store.suggestions()
    assert s.state == suggest.TURNED_DOWN
