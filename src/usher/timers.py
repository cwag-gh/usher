"""Timers the usher agent sets: when one comes due, and how it is said.

A timer fires once, or repeats every so often, until a time or until it is
cancelled. A reminder shows its text to the user when it fires, in the bar
over every page and in the chat; one that wakes the agent runs a turn of its
own, with the text as what to do. The hub keeps timers in its database, so
they outlast a restart or an update, and the usher agent's loop fires those
due (`UsherAgent.tick`). Times are the hub's local time.
"""

from __future__ import annotations

import datetime as dt
import re

from usher import views

DAY = 86400.0
MIN_EVERY = 15 * 60.0  # seconds: the least a timer repeats by
MAX_AHEAD = 7 * DAY  # seconds: the furthest off a timer's first firing may be
MAX_PENDING = 20  # timers set at once
LATE = 120.0  # seconds: a firing this late says when it was due

_HOUR_MINUTE = re.compile(r"(\d{1,2}):(\d{2})")


def parse_at(text: str, now: float) -> float:
    """A local time: "HH:MM", the next time the clock shows it (today, or
    tomorrow once it has passed), or "YYYY-MM-DD HH:MM". A ValueError says
    what it takes."""
    text = text.strip()
    found = _HOUR_MINUTE.fullmatch(text)
    if found:
        hour, minute = int(found[1]), int(found[2])
        if hour > 23 or minute > 59:
            raise ValueError(f"{text} is not a time of day.")
        today = dt.datetime.fromtimestamp(now).date()
        at = dt.datetime.combine(today, dt.time(hour, minute)).timestamp()
        if at <= now:
            tomorrow = today + dt.timedelta(days=1)
            at = dt.datetime.combine(tomorrow, dt.time(hour, minute)).timestamp()
        return at
    try:
        return dt.datetime.strptime(text, "%Y-%m-%d %H:%M").timestamp()
    except ValueError:
        raise ValueError(f'{text!r}: a time as "HH:MM", or "YYYY-MM-DD HH:MM".') from None


def next_due(due: float, every: float, now: float) -> float:
    """A repeating timer's next firing after `now`, counted from `due` in
    steps of `every` seconds. Firings missed while nothing ran are not made
    up: it fires once for them, then keeps to its steps. A step of whole days
    keeps its time of day when the clocks change."""
    steps = max(1, int((now - due) // every) + 1)
    if every % DAY:
        return due + steps * every
    start, days = dt.datetime.fromtimestamp(due), int(every // DAY)
    steps = max(1, steps - 1)  # a change of the clocks moves a day by an hour
    while True:
        at = (start + dt.timedelta(days=days * steps)).timestamp()
        if at > now:
            return at
        steps += 1


def every_words(every: float) -> str:
    """How often a timer repeats: "every 15 min", "every hour", "every day",
    "every week"."""
    for unit, name in ((7 * DAY, "week"), (DAY, "day"), (3600.0, "hour")):
        if every % unit == 0:
            n = int(every // unit)
            return f"every {name}" if n == 1 else f"every {n} {name}s"
    return f"every {every / 60:g} min"


def schedule(due: float, every: float | None, until: float | None, now: float) -> str:
    """When a timer fires, in words: "at 12:00", or "every hour from 12:00
    until 18:00". A day other than today has its weekday ("Tue 09:00")."""
    if every is None:
        return f"at {views.when(due, now)}"
    words = f"{every_words(every)} from {views.when(due, now)}"
    return words + (f" until {views.when(until, now)}" if until is not None else "")
