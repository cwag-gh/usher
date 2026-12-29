"""How Usher was used, summed for the usher agent from the events and cards."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from usher import usage
from usher.cards import CardState, Kind
from usher.db import CardRow, EventRow

NOW = 1_000_000.0
SINCE = NOW - 7 * 86400


def card(
    n: int, project: str, state: CardState, waited: float | None, kind: Kind = Kind.REPLY
) -> CardRow:
    at = SINCE + n * 3600
    answered = at + waited if waited is not None else None
    return CardRow(n, project, kind, "body", state, None, at, None, answered)


def event(project: str | None, type: str, **payload: Any) -> EventRow:
    return EventRow(0, SINCE + 1, project, type, payload)


def test_it_sums_cards_waits_and_what_was_said_per_repo() -> None:
    cards = [
        card(1, "webapp", CardState.ANSWERED, 60),
        card(2, "webapp-login", CardState.CLOSED, 3 * 3600),  # a task: counts toward webapp
        card(3, "usher", CardState.ANSWERED, 600, Kind.PERMISSION),
        card(4, "usher", CardState.OPEN, None),
    ]
    events = [
        event("webapp-login", "task_started", repo="webapp", branch="login"),
        event("webapp", "instruction_sent", text="Merge and close."),
        event("webapp-login", "card_closed", card=2, answer="merge and close"),
        event("usher", "card_answered", card=3, answer="yes"),
        event("webapp", "card_skipped", card=1),
        event("usher", "card_snoozed", card=4, by="usher", minutes=30),
        event("usher", "focus_set", by="you"),
        event("usher", "weight_changed", weight=3),
        event("usher", "session_ended", error="boom"),
    ]
    text = usage.summary(events, cards, {}, SINCE, NOW)
    lines = text.splitlines()
    assert lines[0].endswith("(7 d ago):")
    assert lines[1:] == [
        "Cards: 4 raised (3 replies, 1 permission question); 2 answered, 1 closed, "
        "0 gone stale, 1 still open.",
        "Permission questions a repo's rule allowed with no card: 0 "
        "(rules kept: 0 added, 0 removed).",
        "Before you dealt with a card: median 10 min, longest 3 h (card 2, webapp-login).",
        'Skipped: 1. Set aside with "not now": 0 by you, 1 by the usher agent. Brought back: 0.',
        "Instructions sent: 1. Tasks: 1 started, 0 finished, 0 discarded, "
        "0 kept when finishing failed.",
        "Focus set: 1 by you, 0 by the usher agent. "
        "Weights changed: 1 by you, 0 by the usher agent.",
        "Went wrong: 1 session stopped.",
        "",
        "Per repo, its tasks included:",
        "- webapp: 2 cards (median wait 1 h 30 min), 1 skip, 1 instruction sent, 1 task started.",
        "- usher: 2 cards (median wait 10 min).",
        "",
        "What you said more than once, in replies to cards and instructions:",
        '- 2 times: "merge and close"',
    ]


def test_focus_blocks_say_whether_they_held() -> None:
    def at(minutes: float, project: str, type: str, **payload: Any) -> EventRow:
        return EventRow(0, SINCE + 60 * minutes, project, type, payload)

    end = SINCE + 60 * 100
    events = [
        at(0, "webapp", "focus_set", by="usher", until=None),  # as before blocks: not one
        at(10, "webapp", "focus_set", by="you", until=end),
        at(12, "webapp-login", "card_answered", answer="yes"),
        at(20, "webapp", "offer_used", kind="queue"),
        at(30, "blog", "card_answered", answer="ok"),
        at(31, "webapp", "focus_peeked"),
        at(90, "webapp", "focus_extended", by="you", until=end + 1800),
        at(200, "blog", "focus_set", by="usher", until=SINCE + 60 * 290),
        at(210, "blog", "focus_cleared", by="you"),
        at(220, "webapp", "instruction_sent", text="after it"),
    ]
    first, second = usage.blocks(events, NOW)
    assert (first.full, first.ended) == (True, end + 1800)
    assert (second.full, second.ended) == (False, SINCE + 60 * 210)
    text = usage.summary(events, [], {"webapp-login": "webapp"}, SINCE, NOW)
    assert (
        "Focus blocks: 2 started (1 by you, 1 by the usher agent), 1 ran to their time or within "
        "15 minutes of it; extended 1 time; the held projects opened in 1. Messages during them: "
        "2, 1 to other repos. Used while a session worked: 1 message queued, 0 tasks started, "
        "the changes opened 0 times."
    ) in text.splitlines()
    assert "Focus blocks" not in usage.summary(events[:1], [], {}, SINCE, NOW)


def test_stops_count_by_whom_and_per_repo() -> None:
    """A session stopped mid-work (Stop, Esc, or the usher agent asked) is
    not something that went wrong, as a turn a restart cut off is."""
    events = [
        event("webapp", "turn_stopped", by="you"),
        event("webapp", "turn_stopped", by="you"),
        event("usher", "turn_stopped", by="usher"),
        event("usher", "turn_interrupted", waiting_cards=0),
    ]
    lines = usage.summary(events, [], {}, SINCE, NOW).splitlines()
    assert "Sessions stopped mid-work: 2 by you, 1 by the usher agent." in lines
    assert "Went wrong: 1 turn cut off by a restart." in lines
    assert "- webapp: 0 cards, 2 sessions stopped by you." in lines
    quiet = usage.summary([], [], {}, SINCE, NOW)
    assert "stopped" not in quiet


def test_spans_read_short() -> None:
    assert [usage.span(s) for s in (5, 600, 3600, 3660, 86400, 90000)] == [
        "5 s",
        "10 min",
        "1 h",
        "1 h 1 min",
        "1 d",
        "1 d 1 h",
    ]


def test_replies_a_cards_buttons_sent_are_told_from_typed_ones() -> None:
    """ "Merge and close" from its button, or a reply the card offered, is
    counted as such, and not among what you said more than once."""
    offered = ("Yes", "No")
    cards = [
        replace(card(1, "webapp", CardState.ANSWERED, 60), answer="Yes", replies=offered),
        card(2, "webapp", CardState.ANSWERED, 60),
        card(3, "webapp", CardState.ANSWERED, 60),
    ]
    events = [
        event("webapp", "card_answered", card=1, answer="Yes", by="suggestion"),
        event("webapp", "card_answered", card=2, answer="merge and close", by="button"),
        event("webapp", "card_answered", card=3, answer="merge and close", by="button"),
    ]
    text = usage.summary(events, cards, {}, SINCE, NOW)
    assert (
        'Replies sent by a card\'s buttons or keys, not typed: 2 "merge and close", 1 of the '
        "replies a card offered (offered on 1 card)."
    ) in text.splitlines()
    assert "more than once" not in text


def test_it_counts_the_questions_a_repos_rule_saved() -> None:
    """Each request a rule allowed was a permission card you did not get."""
    allowed = {"repo": "webapp", "tool": "Bash", "asked": "pytest -q"}
    events = [
        event("webapp-login", "task_started", repo="webapp", branch="login"),
        event("webapp", "rule_added", repo="webapp", rule="Bash(pytest:*)"),
        event("webapp", "permission_allowed_by_rule", rules=["Bash(pytest:*)"], **allowed),
        event("webapp-login", "permission_allowed_by_rule", rules=["Bash(pytest:*)"], **allowed),
        event("webapp-login", "permission_allowed_by_rule", rules=["Edit(src/**)"], **allowed),
        event("webapp", "rule_removed", repo="webapp", rule="Edit(src/**)"),
    ]
    text = usage.summary(events, [], {}, SINCE, NOW)
    assert (
        "Permission questions a repo's rule allowed with no card: 3 (rules kept: 1 added, "
        "1 removed); the most by webapp: Bash(pytest:*) 2, webapp: Edit(src/**) 1."
    ) in text.splitlines()
    assert "- webapp: 0 cards, 1 task started, 3 permission questions allowed by a rule." in text
