"""When the usher agent's timers come due, and how they are said."""

from __future__ import annotations

import datetime as dt
import time
from collections.abc import Iterator

import pytest

from usher import timers


@pytest.fixture
def new_york(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Local time with a change of the clocks: 2026-03-08, 02:00 becomes 03:00."""
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def local(text: str) -> float:
    return dt.datetime.strptime(text, "%Y-%m-%d %H:%M").timestamp()


def test_a_time_is_the_next_the_clock_shows_it(new_york: None) -> None:
    now = local("2026-12-07 11:30")
    assert timers.parse_at("12:00", now) == local("2026-12-07 12:00")
    assert timers.parse_at("9:05", now) == local("2026-12-08 09:05")  # passed: tomorrow
    assert timers.parse_at("11:30", now) == local("2026-12-08 11:30")  # now is not to come
    assert timers.parse_at(" 2026-12-09 08:00 ", now) == local("2026-12-09 08:00")
    for bad in ("noon", "25:00", "12:75", "2026-12-09"):
        with pytest.raises(ValueError):
            timers.parse_at(bad, now)


def test_a_repeating_timer_keeps_to_its_steps_and_makes_up_one_firing() -> None:
    due = 1_000_000.0
    assert timers.next_due(due, 3600, due) == due + 3600
    assert timers.next_due(due, 3600, due + 10) == due + 3600
    # Missed for three and a half hours: the next is the one after now.
    assert timers.next_due(due, 3600, due + 3.5 * 3600) == due + 4 * 3600


def test_a_daily_timer_keeps_its_time_when_the_clocks_change(new_york: None) -> None:
    due = local("2026-03-07 09:00")
    after = timers.next_due(due, timers.DAY, due + 1)
    assert dt.datetime.fromtimestamp(after) == dt.datetime(2026, 3, 8, 9, 0)
    assert after - due == 23 * 3600  # a short day
    later = timers.next_due(due, timers.DAY, local("2026-03-10 10:00"))
    assert dt.datetime.fromtimestamp(later) == dt.datetime(2026, 3, 11, 9, 0)
    weekly = timers.next_due(due, 7 * timers.DAY, due + 1)
    assert dt.datetime.fromtimestamp(weekly) == dt.datetime(2026, 3, 14, 9, 0)


def test_how_a_timer_is_said(new_york: None) -> None:
    every = (900, 5400, 3600, 7200, 86400, 172800, 604800, 1209600)
    assert [timers.every_words(s) for s in every] == [
        "every 15 min",
        "every 90 min",
        "every hour",
        "every 2 hours",
        "every day",
        "every 2 days",
        "every week",
        "every 2 weeks",
    ]
    now = local("2026-12-07 11:30")  # a Monday
    noon, tomorrow = local("2026-12-07 12:00"), local("2026-12-08 09:00")
    assert timers.schedule(noon, None, None, now) == "at 12:00"
    assert timers.schedule(tomorrow, None, None, now) == "at Tue 09:00"
    until = local("2026-12-07 18:00")
    assert timers.schedule(noon, 3600, until, now) == "every hour from 12:00 until 18:00"
    assert timers.schedule(tomorrow, 86400, None, now) == "every day from Tue 09:00"
