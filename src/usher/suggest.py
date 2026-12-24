"""Usher suggests features from how it is used.

Once a week the usher agent wakes on its own for the weekly read: how the
user used Usher over the last 7 days (usage.py), the patterns it sees there,
and at most a few features that would help. That wake is a timer like any
other (timers.py), set by Usher itself the first time a hub runs with it, so
it outlasts restarts, is listed on the overview, and stays off once cancelled.

Each feature it suggests is a proposal to start a task in Usher's own repo,
editable, with the pattern that calls for it; nothing starts until the user
clicks. Every suggestion is kept in the hub's database (the `suggestions`
table), with what came of it: started, turned down, or neither. One the user
turned down is not made again unless its pattern has grown markedly since:
to at least MARKEDLY times the count it had then. The agent sees what it
suggested before with each `usage`, and `refused` holds it to that.
"""

from __future__ import annotations

import datetime as dt
import time
from collections.abc import Sequence

from usher import views
from usher.db import SuggestionRow
from usher.timers import DAY

SETTING = "weekly_read"  # the settings key that holds the weekly read's timer
WEEK = 7 * DAY
WEEKDAY, HOUR = 0, 9  # Mondays at 09:00, local time: the start of a working week
WEEKLY_TEXT = "Weekly read: how you used Usher, and what might help"
AT_ONCE = 3  # suggestions in one answer, at most
MARKEDLY = 2.0  # a turned-down pattern is made again once it is this many times what it was
TURNED_DOWN_LISTED = 30  # of the turned-down suggestions, the latest, in what the agent sees
OTHERS_LISTED = 20  # of the rest, the latest
OTHERS_DAYS = 60  # and none older than this

STARTED = "started"
TURNED_DOWN = "turned down"


def first_due(now: float) -> float:
    """The weekly read's first firing: the next Monday 09:00 after `now`."""
    today = dt.datetime.fromtimestamp(now).date()
    ahead = (WEEKDAY - today.weekday()) % 7
    at = dt.datetime.combine(today + dt.timedelta(days=ahead), dt.time(HOUR)).timestamp()
    return at if at > now else at + WEEK


def same_title(a: str, b: str) -> bool:
    """Two suggestions' titles the same, but for case, spacing and punctuation."""

    def words(text: str) -> list[str]:
        return "".join(c if c.isalnum() else " " for c in text.lower()).split()

    return words(a) == words(b)


def _day(at: float) -> str:
    return time.strftime("%a %-d %b", time.localtime(at))


def _count(count: float | None) -> str:
    return f"{count:g}" if count is not None else "no number"


def refused(
    title: str,
    count: float | None,
    again_of: int | None,
    past: Sequence[SuggestionRow],
) -> str | None:
    """Why a suggestion may not be made, or None if it may. One the user
    turned down is made again only by naming it (`again_of`), and, where both
    have a count, once its pattern is at least MARKEDLY times what it was."""
    turned = [s for s in past if s.state == TURNED_DOWN]
    if again_of is not None:
        old = next((s for s in turned if s.id == again_of), None)
        if old is None:
            return f"There is no turned-down suggestion {again_of}."
        if old.count is not None and count is None:
            return (
                f"count: the pattern's number now, to set beside {old.count:g}, its number "
                "when it was turned down."
            )
        if old.count is not None and count is not None and count < MARKEDLY * old.count:
            return (
                f'"{old.title}" was turned down on {_day(old.at)}, when its pattern counted '
                f"{old.count:g}. It counts {count:g} now, short of {MARKEDLY:g} times that, so "
                "do not suggest it again yet."
            )
        return None
    same = next((s for s in reversed(turned) if same_title(s.title, title)), None)
    if same is not None:
        return (
            f'"{same.title}" was turned down on {_day(same.at)} (suggestion {same.id}, its '
            f"pattern then: {same.pattern}). Suggest it again only once that pattern has grown "
            f"markedly, to {MARKEDLY:g} times what it was ({_count(same.count)}), with "
            f"again_of: {same.id}."
        )
    return None


def past(suggestions: Sequence[SuggestionRow], now: float) -> str:
    """What the agent suggested before, for it to see beside the usage: those
    turned down, with the pattern each had then, and the latest of the rest."""
    turned = [s for s in suggestions if s.state == TURNED_DOWN][-TURNED_DOWN_LISTED:]
    others = [s for s in suggestions if s.state != TURNED_DOWN and s.at >= now - OTHERS_DAYS * DAY][
        -OTHERS_LISTED:
    ]
    if not turned and not others:
        return "Features you suggested for Usher before (suggest_feature): none yet."
    lines = ["Features you suggested for Usher before (suggest_feature):"]
    if turned:
        lines.append(
            f"Turned down by the user: suggest none of these again unless its pattern has grown "
            f"to {MARKEDLY:g} times what it was, and then with again_of."
        )
    for s in reversed(turned):
        lines.append(
            f'- suggestion {s.id}, "{s.title}", turned down {_day(s.decided_at or s.at)}; '
            f"its pattern then: {views.clip(s.pattern, 200)} (count {_count(s.count)})."
        )
    if others:
        lines.append("The rest, the latest first:")
    for s in reversed(others):
        if s.state == STARTED:
            what = f"started {_day(s.decided_at or s.at)} as the task {s.task}"
        else:
            what = f"suggested {_day(s.at)}, neither started nor turned down"
        lines.append(f'- suggestion {s.id}, "{s.title}": {what}.')
    return "\n".join(lines)


def weekly_prompt(used: str) -> str:
    """What the weekly read's turn is told, after the state: the week's
    usage, with what it suggested before (`used`), and what to write."""
    return (
        f"<weekly_read>\n{used}\n</weekly_read>\n\n"
        "This is the weekly read, which Usher runs on its own once a week: the user did not "
        "ask for it now. Above is how they used Usher over the last 7 days, and the features "
        "you suggested before. Write them a short read of their week with Usher.\n"
        '- Your first line shows in their bar: a few words, such as "Your week in Usher: '
        'two features to suggest."\n'
        "- Then the patterns that stood out, two to four, each in a line with its numbers: "
        "where they waited, what they skipped or set aside, what they typed again and again, "
        "what went wrong. Look closer where one needs it: the replies they typed (old_cards), "
        "a card (read_card).\n"
        f"- Then suggest at most {AT_ONCE} features for Usher, each with suggest_feature, "
        "only where a pattern calls for one, citing it with its numbers (\"you typed 'merge "
        "and close' on 14 cards and used its button on 0\"). Not what Usher does already "
        "(README.md says what it does), not what a task of Usher's builds now, and none the "
        "user turned down unless its pattern has grown markedly. Each shows above your "
        "answer, so name it by its title rather than repeat it.\n"
        "If nothing calls for a feature, say so in a line and suggest none. If Usher was "
        'hardly used this week, answer "Nothing to report." alone.'
    )
