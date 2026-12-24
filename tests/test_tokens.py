"""Where the tokens went: transcripts in the CLI's layout, made up here."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from usher import tokens
from usher.cards import RunState
from usher.db import ProjectRow
from usher.hub import Hub
from usher.tokens import TokenIndex, Tokens, price_of, report, tokens_of
from usher.web import create_app

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC).timestamp()
A = "aaaaaaaa-0000-4000-8000-000000000001"
B = "bbbbbbbb-0000-4000-8000-000000000002"
C = "cccccccc-0000-4000-8000-000000000003"


def at(hours_ago: float) -> str:
    return datetime.fromtimestamp(NOW - hours_ago * 3600, UTC).isoformat().replace("+00:00", "Z")


def said(
    message_id: str,
    hours_ago: float,
    usage: dict[str, Any],
    model: str = "claude-opus-5-5",
    cwd: str = "/work/alpha",
    sidechain: bool = False,
) -> dict[str, Any]:
    """An assistant entry as the CLI writes it."""
    return {
        "type": "assistant",
        "cwd": cwd,
        "isSidechain": sidechain,
        "timestamp": at(hours_ago),
        "message": {"id": message_id, "model": model, "role": "assistant", "usage": usage},
    }


def write(path: Path, entries: list[dict[str, Any]], partial: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in entries) + partial)


USAGE = {
    "input_tokens": 10,
    "output_tokens": 1_000,
    "cache_read_input_tokens": 100_000,
    "cache_creation_input_tokens": 5_000,
    "cache_creation": {"ephemeral_1h_input_tokens": 5_000, "ephemeral_5m_input_tokens": 0},
}


def test_a_call_is_priced_at_list_prices() -> None:
    used = tokens_of("claude-opus-5-5", USAGE)
    assert (used.input, used.output, used.cache_read, used.cache_write) == (10, 1000, 100_000, 5000)
    # $4 input, $20 output, $0.20 cache reads, an hour's cache write at twice input.
    expected = (10 * 4 + 1000 * 20 + 100_000 * 0.20 + 5000 * 8) / 1e6
    assert used.cost == pytest.approx(expected)
    assert tokens_of("claude-opus-5-5", {**USAGE, "speed": "fast"}).cost == pytest.approx(
        2 * expected
    )
    five = {"input_tokens": 0, "cache_creation_input_tokens": 1_000_000}
    assert tokens_of("claude-sonnet-4-6", five).cost == pytest.approx(3 * 1.25)
    assert tokens_of("<synthetic>", USAGE).cost == 0
    assert price_of("claude-opus-5-5[1m]") == price_of("claude-opus-5-5")
    assert price_of("claude-opus-5-6") == price_of("claude-opus-5-5") != price_of("claude-opus-5")
    assert price_of("claude-sonnet-5-6") == price_of("claude-sonnet-5-5")
    assert price_of("claude-haiku-5-5") != price_of("claude-haiku-4-5")
    long = tokens_of("claude-haiku-5-5", {"input_tokens": 200_000})
    assert long.cost == pytest.approx(200_000 * 0.50 / 1e6)


def test_sessions_are_read_counting_each_response_once(tmp_path: Path) -> None:
    projects = tmp_path / "projects"
    entries = [
        {"type": "user", "cwd": "/work/alpha", "timestamp": at(3)},
        said("m1", 3, USAGE),
        said("m1", 3, USAGE),  # the same response's next content block
        said("m2", 1, USAGE),
        said("m3", 200, USAGE),  # more than a week ago
    ]
    write(projects / "-work-alpha" / f"{A}.jsonl", entries, partial='{"type": "assist')
    write(projects / "-work-alpha" / A / "subagents" / "agent-1.jsonl", [said("s1", 6, USAGE)])
    write(projects / "-elsewhere" / f"{B}.jsonl", [said("x1", 0.5, USAGE, cwd="/elsewhere")])
    write(projects / "-old" / f"{C}.jsonl", [said("o1", 300, USAGE)])
    os.utime(projects / "-old" / f"{C}.jsonl", (NOW - 300 * 3600, NOW - 300 * 3600))

    index = TokenIndex(projects)
    found = {s.session: s for s in index.sessions(NOW)}
    assert set(found) == {A, B}  # C was last written to weeks ago
    alpha = found[A]
    assert alpha.cwd == "/work/alpha"
    assert alpha.week.calls == 3  # m1 once, m2, and the subagent's; not m3
    assert alpha.recent.calls == 2  # the subagent's call was 6 hours ago
    assert alpha.week.output == 3000
    assert alpha.context == 105_010  # its own latest call's prompt
    assert alpha.model == "claude-opus-5-5"

    # Read on from where it left off: the line being written, now whole, and a new one.
    path = projects / "-work-alpha" / f"{A}.jsonl"
    text = path.read_text().removesuffix('{"type": "assist')
    path.write_text(text + json.dumps(said("m4", 0.1, USAGE)) + "\n")
    again = {s.session: s for s in index.sessions(NOW)}
    assert again[A].week.calls == 4
    assert found[B].week.calls == again[B].week.calls == 1


def project(name: str, path: str, session: str | None = None) -> ProjectRow:
    return ProjectRow(name, Path(path), "m", 1, session, RunState.IDLE, None, None, None)


def test_each_session_is_said_to_be_whose() -> None:
    def session(sid: str, cwd: str, cost: float) -> tokens.SessionTokens:
        used = Tokens(output=1, cost=cost, calls=1)
        return tokens.SessionTokens(sid, cwd, Tokens(), used, "claude-opus-5-5", 50_000, NOW)

    sessions = [
        session("s-alpha-old", "/somewhere", 1.0),  # an id alpha had before
        session("s-alpha", "/work/alpha", 2.0),
        session("s-task", "/work/alpha_worktrees/fix", 0.5),  # by its folder
        session("s-usher", "/home/.cache/usher/usher-agent", 0.25),
        session("s-out", "/work/alpha", 0.0),  # alpha's folder: alpha's, Usher's or not
        session("s-else", "/play", 3.0),
    ]
    projects = [
        project("alpha", "/work/alpha", "s-alpha"),
        project("fix", "/work/alpha_worktrees/fix"),
    ]
    named = {Path("/home/.cache/usher/usher-agent"): "the usher agent"}
    spent = report(sessions, projects, {"s-alpha-old": "alpha", "s-alpha": "alpha"}, named)
    assert [(s.who, s.kind, s.sessions, s.week.cost) for s in spent] == [
        ("alpha", "project", 3, 3.0),
        ("/play", "outside", 1, 3.0),
        ("fix", "project", 1, 0.5),
        ("the usher agent", "usher", 1, 0.25),
    ]  # the most used first; a tie in the order first seen
    text = tokens.summary(spent, {"fix": "Fix the login"})
    assert "- fix (Fix the login): 0% of the last 5 h, 7% of the week" in text
    assert "outside Usher, in /play" in text
    assert tokens.share(0.004, 1.0) == "<1%"


@pytest.mark.anyio
async def test_the_tokens_page_says_whose_each_is(hub: Hub, tmp_path: Path) -> None:
    alpha = hub.project("alpha")
    hub.store.set_session_id("alpha", A)
    hub.store.set_title("alpha", "Fix the login")
    projects = tmp_path / "transcripts"
    write(projects / "-a" / f"{A}.jsonl", [said("m1", 1, USAGE, cwd=str(alpha.path))])
    write(
        projects / "-b" / f"{B}.jsonl", [said("x1", 30, {"output_tokens": 100}, cwd="/play/thing")]
    )
    app = create_app(hub, token_index=TokenIndex(projects, clock=lambda: NOW))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
        page = (await c.get("/tokens")).text
        assert '<a href="/tokens"' in (await c.get("/overview")).text  # the bar's link
    assert '<a href="/projects/alpha">alpha</a> <span class="title">Fix the login</span>' in page
    assert '<span class="outside">outside Usher</span> <code>/play/thing</code>' in page
    assert "106K tokens in the last 7 days, 106K in the last 5 hours" in page
    assert page.index('href="/projects/alpha"') < page.index("/play/thing")  # the most used first


def test_a_sessions_latest_call_says_how_full_it_is(tmp_path: Path) -> None:
    """For idle compaction (Hub): the latest call of the session's own, how
    full its context is, and whether it keeps its cache for an hour, from
    the latest call that wrote to it."""
    path = tmp_path / "t.jsonl"
    reads = {"input_tokens": 3, "cache_read_input_tokens": 300_000, "output_tokens": 9}
    five = {**USAGE, "cache_creation": {"ephemeral_5m_input_tokens": 5_000}}
    write(
        path,
        [
            said("m1", 2, five),
            said("m2", 1.5, USAGE),  # an hour's cache write
            said("s1", 1.2, USAGE, sidechain=True),  # a subagent's, in the same file once
            said("m3", 1, reads),  # read only: the write before says how long
            {"type": "user", "timestamp": at(0.9)},
        ],
    )
    call = tokens.last_call_in(path)
    assert call is not None
    assert (call.context, call.one_hour) == (300_003, True)
    assert call.at == pytest.approx(NOW - 3600)

    write(path, [said("m1", 2, USAGE), said("m2", 1, five)])
    assert tokens.last_call_in(path) == tokens.LastCall(NOW - 3600, 105_010, False)

    # Compacted since: as short as the compaction left it.
    boundary = {
        "type": "system",
        "subtype": "compact_boundary",
        "timestamp": at(0.5),
        "compactMetadata": {"trigger": "manual", "preTokens": 105_010, "postTokens": 9_000},
    }
    write(path, [said("m1", 1, USAGE), boundary])
    assert tokens.last_call_in(path) == tokens.LastCall(NOW - 3600, 9_000, True)
    assert tokens.last_call_in(tmp_path / "missing.jsonl") is None
