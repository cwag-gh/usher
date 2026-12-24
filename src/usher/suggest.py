"""Usher suggests features from how it is used.

Once a week the usher agent wakes on its own for the weekly read: how the
user used Usher over the last 7 days (usage.py), the patterns it sees there,
and at most a few features that would help. That wake is a timer like any
other (timers.py), set by Usher itself the first time a hub runs with it, so
it outlasts restarts, is listed on the overview, and stays off once cancelled.

Each feature it suggests is a proposal to start a task in Usher's own repo,
editable, with the pattern that calls for it; nothing starts until the user
clicks. One the user turns down is a decision of theirs, and is remembered
where the agent remembers everything else: in its memory (memory.py), under
"Decisions", as a line Usher writes (`turned_down_line`). So it goes with
every message the agent gets, the user sees it on the memory page and may
take it out there (and with it the turning down), and there is one record of
what the user decided, not a table beside the memory. The agent may not take
such a line out or change it (`memory.taken_out`), as it prunes the rest. It
is not suggested again unless its pattern has grown markedly since: to at
least MARKEDLY times the count it had then, which `refused` holds it to,
reading the lines back (`turned_down`).
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Sequence
from dataclasses import dataclass

from usher.timers import DAY

SETTING = "weekly_read"  # the settings key that holds the weekly read's timer
WEEK = 7 * DAY
WEEKDAY, HOUR = 0, 9  # Mondays at 09:00, local time: the start of a working week
WEEKLY_TEXT = "Weekly read: how you used Usher, and what might help"
AT_ONCE = 3  # suggestions in one answer, at most
MARKEDLY = 2.0  # a turned-down pattern is made again once it is this many times what it was
HEADING = "Decisions"  # the memory's section a turned-down feature is kept under
# How each such line starts, which marks it as Usher's record of the user's
# decision: the agent may not take it out.
PREFIX = "- Turned down, a feature for Usher, "
_LINE = re.compile(
    r"^- Turned down, a feature for Usher, (\d{4}-\d{2}-\d{2}): \"(.+?)\""
    r"(?: \(count ([0-9]+(?:\.[0-9]+)?)\))?\.(?: |$)"
)

STARTED = "started"
TURNED_DOWN = "turned down"


@dataclass(frozen=True)
class TurnedDown:
    """A feature the user turned down, as its line in the memory has it."""

    day: str  # when, "2026-12-28"
    title: str
    count: float | None  # its pattern's number then, if it had one


def first_due(now: float) -> float:
    """The weekly read's first firing: the next Monday 09:00 after `now`."""
    today = dt.datetime.fromtimestamp(now).date()
    monday = today + dt.timedelta(days=(WEEKDAY - today.weekday()) % 7)
    at = dt.datetime.combine(monday, dt.time(HOUR)).timestamp()
    if at > now:
        return at
    # By the calendar: a week in which the clocks change is an hour off.
    return dt.datetime.combine(monday + dt.timedelta(days=7), dt.time(HOUR)).timestamp()


def same_title(a: str, b: str) -> bool:
    """Two suggestions' titles the same, but for case, spacing and punctuation."""

    def words(text: str) -> list[str]:
        return "".join(c if c.isalnum() else " " for c in text.lower()).split()

    return words(a) == words(b)


def turned_down_line(title: str, pattern: str, count: float | None, at: float) -> str:
    """The memory's line for a feature the user turned down: when, what, the
    pattern's number then, and the pattern in words."""
    day = dt.date.fromtimestamp(at).isoformat()
    number = f" (count {count:g})" if count is not None else ""
    seen = " ".join(pattern.split())
    return f'{PREFIX}{day}: "{" ".join(title.split())}"{number}. Seen then: {seen}'


def turned_down(memory: str) -> list[TurnedDown]:
    """The features the user turned down, from their lines in the memory,
    oldest first. A line the user rewrote past reading is no longer one."""
    found: list[TurnedDown] = []
    for line in memory.splitlines():
        m = _LINE.match(line.strip())
        if m is not None:
            count = float(m.group(3)) if m.group(3) is not None else None
            found.append(TurnedDown(m.group(1), m.group(2), count))
    return found


def refused(
    title: str, count: float | None, again: bool, turned: Sequence[TurnedDown]
) -> str | None:
    """Why a suggestion may not be made, or None if it may. One the user
    turned down (under its title, but for case, spacing and punctuation) is
    made again only when said to be (`again`), and, where it had a count,
    once its pattern is at least MARKEDLY times what it was."""
    same = next((t for t in reversed(turned) if same_title(t.title, title)), None)
    if same is None:
        return None
    then = f", when its pattern counted {same.count:g}" if same.count is not None else ""
    if not again:
        return (
            f'"{same.title}" was turned down on {same.day}{then} (your memory, under '
            f"{HEADING}). Suggest it again only once that pattern has grown markedly, to "
            f"{MARKEDLY:g} times what it was, with again: true and its count now."
        )
    if same.count is None:
        return None  # no number to set beside: the agent's to judge
    if count is None:
        return (
            f"count: the pattern's number now, to set beside {same.count:g}, its number when "
            "it was turned down."
        )
    if count < MARKEDLY * same.count:
        return (
            f'"{same.title}" was turned down on {same.day}{then}. It counts {count:g} now, '
            f"short of {MARKEDLY:g} times that, so do not suggest it again yet."
        )
    return None


def weekly_prompt(used: str) -> str:
    """What the weekly read's turn is told, after the memory and the state:
    the week's usage (`used`), and what to write."""
    return (
        f"<weekly_read>\n{used}\n</weekly_read>\n\n"
        "This is the weekly read, which Usher runs on its own once a week: the user did not "
        "ask for it now. Above is how they used Usher over the last 7 days. Write them a "
        "short read of their week with Usher.\n"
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
        f"user turned down (your memory, under {HEADING}) unless its pattern has grown "
        "markedly. Each shows above your answer, so name it by its title rather than repeat "
        "it.\n"
        "If nothing calls for a feature, say so in a line and suggest none. If Usher was "
        'hardly used this week, answer "Nothing to report." alone.'
    )
