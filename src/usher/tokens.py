"""Where the tokens went: every Claude Code session's use over the last 5 hours
and 7 days, from the transcripts the CLI keeps, weighed by what it would cost
at the Claude API's list prices.

A guide to where usage goes, not a bill: a plan is not charged by the token,
and how its limits count is its own. List prices weigh what costs more the
same way everywhere: a heavier model, output, and writing the prompt cache
(which a session does again in full after an hour's pause) count for more,
reading the cache for little.

The transcripts are the CLI's own format (`~/.claude/projects/<folder>/<id>
.jsonl`, and each subagent's in `<id>/subagents/`). Only assistant entries
with a `usage` are read, and a response written as several entries (one per
content block, each with the same usage) is counted once, by its message id.
Files are read on from where they were last read, so a scan after the first
reads only what was written since; the first, of a week of transcripts, takes
a second or two. Sessions are told apart by their id and the folder they
began in; `report` says whose each is.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from usher.agent import transcript_file
from usher.db import ProjectRow

HOUR = 3600.0
RECENT = 5 * HOUR  # the last 5 hours, as a plan's session limit counts
WEEK = 7 * 24 * HOUR  # and the last 7 days, as its weekly limit does
BUCKET = 600.0  # use is kept in 10-minute buckets
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


@dataclass(frozen=True)
class Price:
    """Dollars per million tokens. Cache reads cost a tenth of input unless
    the model has its own price for them."""

    input: float
    output: float
    cache_read: float | None = None


# First match wins, so a family's newest model comes before the family. The
# Claude API's list prices, December 2026.
PRICES: tuple[tuple[re.Pattern[str], Price], ...] = (
    (re.compile(r"(fable|mythos)-5-2"), Price(8, 40, 0.20)),
    (re.compile(r"(fable|mythos)"), Price(10, 50)),
    (re.compile(r"opus-5-5"), Price(4, 20, 0.20)),
    (re.compile(r"opus"), Price(5, 25)),
    (re.compile(r"sonnet-5-5"), Price(2, 10, 0.10)),
    (re.compile(r"sonnet-5"), Price(2, 10)),
    (re.compile(r"sonnet"), Price(3, 15)),
    (re.compile(r"haiku-5-5"), Price(0.10, 0.50)),
    (re.compile(r"haiku"), Price(1, 5)),
)
# Claude Haiku 5.5 costs more for a prompt over 100K tokens.
HAIKU_LONG = Price(0.50, 2.50)
HAIKU_LONG_FROM = 100_000
WRITE_5M = 1.25  # writing the cache for 5 minutes, times input
WRITE_1H = 2.0  # for an hour
FAST = 2.0  # fast mode, times the whole


def price_of(model: str | None) -> Price | None:
    """A model's list price, by its name ("claude-opus-5-5[1m]" too); None
    for one not known, such as the CLI's own "<synthetic>" messages."""
    if not model:
        return None
    name = re.sub(r"\[[^\]]*\]$", "", model.lower())
    return next((p for pattern, p in PRICES if pattern.search(name)), None)


@dataclass
class Tokens:
    """Tokens of each kind, and what they would cost at list prices."""

    input: int = 0
    output: int = 0
    cache_write: int = 0
    cache_read: int = 0
    cost: float = 0.0  # dollars
    calls: int = 0  # model calls

    @property
    def total(self) -> int:
        return self.input + self.output + self.cache_write + self.cache_read

    def add(self, other: Tokens) -> None:
        self.input += other.input
        self.output += other.output
        self.cache_write += other.cache_write
        self.cache_read += other.cache_read
        self.cost += other.cost
        self.calls += other.calls


def _count(value: object) -> int:
    return value if isinstance(value, int) and value > 0 else 0


def tokens_of(model: str | None, usage: Mapping[str, Any]) -> Tokens:
    """One model call's tokens, from its `usage`, and their list price."""
    fresh = _count(usage.get("input_tokens"))
    output = _count(usage.get("output_tokens"))
    read = _count(usage.get("cache_read_input_tokens"))
    write = _count(usage.get("cache_creation_input_tokens"))
    split = usage.get("cache_creation")
    hour = 0
    if isinstance(split, dict):
        hour = min(write, _count(cast("dict[str, Any]", split).get("ephemeral_1h_input_tokens")))
    price = price_of(model)
    cost = 0.0
    if price is not None:
        if (model or "").lower().find("haiku-5-5") >= 0 and fresh + read + write > HAIKU_LONG_FROM:
            price = HAIKU_LONG
        reading = price.cache_read if price.cache_read is not None else price.input * 0.1
        cost = (
            fresh * price.input
            + (write - hour) * price.input * WRITE_5M
            + hour * price.input * WRITE_1H
            + read * reading
            + output * price.output
        ) / 1_000_000
        if usage.get("speed") == "fast":
            cost *= FAST
    return Tokens(fresh, output, write, read, cost, 1)


@dataclass
class _File:
    """A transcript as read so far."""

    session: str
    main: bool  # the session's own, not a subagent's
    offset: int = 0  # bytes read, always at the start of a line
    size: int = -1
    mtime: int = -1
    cwd: str | None = None  # the folder the session began in
    seen: set[str] = field(default_factory=set[str])  # message ids counted
    buckets: dict[float, Tokens] = field(default_factory=dict[float, Tokens])
    model: str | None = None  # of its latest call
    context: int = 0  # the latest call's prompt, all of it: how full its context is
    last_at: float = 0.0


@dataclass(frozen=True)
class SessionTokens:
    """One session's use (its subagents' included)."""

    session: str
    cwd: str | None
    recent: Tokens
    week: Tokens
    model: str | None
    context: int
    last_at: float


class TokenIndex:
    """Every session's use over the last week, read on from where each
    transcript was last read. Scans run in worker threads, one at a time."""

    def __init__(
        self, projects_dir: Path | None = None, clock: Callable[[], float] = time.time
    ) -> None:
        config = os.environ.get("CLAUDE_CONFIG_DIR")  # the CLI's, as it inherits ours
        home = Path(config) if config else Path.home() / ".claude"
        self.projects_dir = projects_dir or home / "projects"
        self.clock = clock
        self._files: dict[Path, _File] = {}
        self._lock = threading.Lock()

    def sessions(self, now: float | None = None) -> list[SessionTokens]:
        """Read what is new, then each session's use, the most used first."""
        now = self.clock() if now is None else now
        with self._lock:
            self._scan(now)
            return self._sessions(now)

    def _scan(self, now: float) -> None:
        found = dict(self._transcripts(now - WEEK))
        for path in [p for p in self._files if p not in found]:
            del self._files[path]
        for path, (session, main) in found.items():
            try:
                self._read(path, session, main)
            except OSError:
                continue  # gone, or not readable now: the next scan tries again
        oldest = now - WEEK
        for f in self._files.values():
            for at in [b for b in f.buckets if b + BUCKET <= oldest]:
                del f.buckets[at]

    def _transcripts(self, since: float) -> Iterable[tuple[Path, tuple[str, bool]]]:
        """Each transcript written to since `since`: its session, and whether
        it is the session's own or a subagent's."""
        try:
            folders = [f for f in self.projects_dir.iterdir() if f.is_dir()]
        except OSError:
            return
        for folder in folders:
            try:
                entries = list(os.scandir(folder))
            except OSError:
                continue
            for e in entries:
                name = e.name
                if e.is_file() and name.endswith(".jsonl") and _UUID.match(name[:-6]):
                    candidates = [(Path(e.path), name[:-6], True)]
                elif e.is_dir() and _UUID.match(name):
                    subagents = Path(e.path) / "subagents"
                    try:
                        candidates = [
                            (p, name, False) for p in subagents.iterdir() if p.suffix == ".jsonl"
                        ]
                    except OSError:
                        continue
                else:
                    continue
                for path, session, main in candidates:
                    try:
                        if path.stat().st_mtime >= since:
                            yield path, (session, main)
                    except OSError:
                        continue

    def _read(self, path: Path, session: str, main: bool) -> None:
        st = path.stat()
        f = self._files.get(path)
        if f is not None and st.st_size < f.offset:  # written anew: start over
            f = None
        if f is not None and (st.st_size, st.st_mtime_ns) == (f.size, f.mtime):
            return
        if f is None:
            f = self._files[path] = _File(session, main)
        with path.open("rb") as handle:
            handle.seek(f.offset)
            data = handle.read()
        end = data.rfind(b"\n") + 1  # a last line still being written waits
        for raw in data[:end].split(b"\n"):
            self._line(raw, f)
        f.offset += end
        f.size, f.mtime = st.st_size, st.st_mtime_ns

    def _line(self, raw: bytes, f: _File) -> None:
        wanted = b'"usage"' in raw and b'"assistant"' in raw
        if not wanted and (f.cwd is not None or b'"cwd"' not in raw):
            return
        try:
            entry = json.loads(raw)
        except ValueError:
            return
        if not isinstance(entry, dict):
            return
        e = cast("dict[str, Any]", entry)
        cwd = e.get("cwd")
        if f.cwd is None and isinstance(cwd, str) and cwd:
            f.cwd = cwd
        message = e.get("message")
        if e.get("type") != "assistant" or not isinstance(message, dict):
            return
        m = cast("dict[str, Any]", message)
        usage = m.get("usage")
        stamp = e.get("timestamp")
        if not isinstance(usage, dict) or not isinstance(stamp, str):
            return
        key = m.get("id") or e.get("requestId")
        if isinstance(key, str):
            if key in f.seen:
                return  # another content block of a response counted already
            f.seen.add(key)
        try:
            at = datetime.fromisoformat(stamp).timestamp()
        except ValueError:
            return
        model = m.get("model") if isinstance(m.get("model"), str) else None
        used = tokens_of(model, cast("dict[str, Any]", usage))
        bucket = at - at % BUCKET
        f.buckets.setdefault(bucket, Tokens()).add(used)
        if at >= f.last_at and model != "<synthetic>":
            f.last_at = at
            f.model = model or f.model
            if f.main and not e.get("isSidechain"):
                f.context = used.input + used.cache_read + used.cache_write

    def _sessions(self, now: float) -> list[SessionTokens]:
        by: dict[str, list[_File]] = {}
        for f in self._files.values():
            by.setdefault(f.session, []).append(f)
        out: list[SessionTokens] = []
        for session, files in by.items():
            recent, week = Tokens(), Tokens()
            for f in files:
                for at, used in f.buckets.items():
                    if at + BUCKET > now - WEEK:
                        week.add(used)
                    if at + BUCKET > now - RECENT:
                        recent.add(used)
            if not week.calls:
                continue
            own = next((f for f in files if f.main), files[0])
            cwd = next((f.cwd for f in [own, *files] if f.cwd), None)
            last = max(files, key=lambda f: f.last_at)
            context = own.context if own.main else 0
            out.append(SessionTokens(session, cwd, recent, week, last.model, context, last.last_at))
        return sorted(out, key=lambda s: s.week.cost, reverse=True)


@dataclass(frozen=True)
class LastCall:
    """A session's own latest model call, as its transcript has it: for
    deciding whether to compact the session while it is idle (Hub)."""

    at: float  # when it was written
    context: int  # its whole prompt: how full the context is now
    one_hour: bool  # whether the session writes its prompt cache for an hour


TAIL = 4 * 1024 * 1024  # the end of a transcript read for its latest call


def last_call(session_id: str) -> LastCall | None:
    """The latest call of a session, wherever its transcript is; None if it
    has none yet. Reads the file, so call it off the event loop."""
    path = transcript_file(session_id)
    return last_call_in(path) if path is not None else None


def last_call_in(path: Path) -> LastCall | None:
    """The latest model call in a transcript, read from its end. A
    compaction written after it means the conversation is short again: its
    context is then what the compaction left. Whether the cache is kept for
    an hour is told by the latest call that wrote to it."""
    try:
        with path.open("rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            handle.seek(max(0, size - TAIL))
            data = handle.read()
    except OSError:
        return None
    found: LastCall | None = None
    compacted: int | None = None
    for raw in reversed(data.split(b"\n")):
        boundary = b'"compact_boundary"' in raw
        if not boundary and (b'"usage"' not in raw or b'"assistant"' not in raw):
            continue
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        e = cast("dict[str, Any]", entry)
        if boundary and e.get("subtype") == "compact_boundary":
            if found is None and compacted is None:
                meta = e.get("compactMetadata")
                after = (
                    cast("dict[str, Any]", meta).get("postTokens") if isinstance(meta, dict) else 0
                )
                compacted = after if isinstance(after, int) else 0
            continue
        message = e.get("message")
        stamp = e.get("timestamp")
        if e.get("type") != "assistant" or e.get("isSidechain") or not isinstance(message, dict):
            continue
        m = cast("dict[str, Any]", message)
        usage = m.get("usage")
        if (
            not isinstance(usage, dict)
            or not isinstance(stamp, str)
            or m.get("model") == "<synthetic>"
        ):
            continue
        u = cast("dict[str, Any]", usage)
        used = tokens_of(None, u)
        if found is None:
            try:
                at = datetime.fromisoformat(stamp).timestamp()
            except ValueError:
                continue
            context = used.input + used.cache_read + used.cache_write
            found = LastCall(at, context if compacted is None else compacted, False)
        if used.cache_write:
            split = u.get("cache_creation")
            hour = (
                cast("dict[str, Any]", split).get("ephemeral_1h_input_tokens")
                if isinstance(split, dict)
                else 0
            )
            return LastCall(found.at, found.context, isinstance(hour, int) and hour > 0)
    return found


@dataclass(frozen=True)
class Spent:
    """What one of Usher's projects or tasks used, its sessions' together;
    or the usher agent, or Usher's one-off calls; or the sessions outside
    Usher that began in one folder."""

    who: str  # a project's or task's name; else a name for it, or the folder
    kind: str  # "project", "usher" (Usher's own calls) or "outside"
    recent: Tokens
    week: Tokens
    sessions: int
    model: str | None  # of its latest call
    context: int  # how full its latest session's context is, in tokens
    last_at: float


def report(
    sessions: Iterable[SessionTokens],
    projects: Iterable[ProjectRow],
    session_ids: Mapping[str, str],
    named: Mapping[Path, str],
) -> list[Spent]:
    """Whose each session is: a project's or task's, by its session ids
    (`session_ids`, each id to the project) or else the folder it began in;
    one of Usher's own (`named`: a folder to its name, as the usher agent's);
    or one outside Usher, by its folder. Each with its sessions' use
    together, the most used this week first."""
    folders = {str(p.path): p.name for p in projects}
    own = {str(path): name for path, name in named.items()}
    groups: dict[tuple[str, str], list[SessionTokens]] = {}
    for s in sessions:
        if s.session in session_ids:
            key = (session_ids[s.session], "project")
        elif s.cwd in folders:
            key = (folders[s.cwd], "project")
        elif s.cwd in own:
            key = (own[s.cwd], "usher")
        else:
            key = (s.cwd or "an unknown folder", "outside")
        groups.setdefault(key, []).append(s)
    out: list[Spent] = []
    for (who, kind), group in groups.items():
        recent, week = Tokens(), Tokens()
        for s in group:
            recent.add(s.recent)
            week.add(s.week)
        latest = max(group, key=lambda s: s.last_at)
        out.append(
            Spent(who, kind, recent, week, len(group), latest.model, latest.context, latest.last_at)
        )
    return sorted(out, key=lambda s: s.week.cost, reverse=True)


def share(part: float, whole: float) -> str:
    """A part of a whole as a percentage, "<1%" for a sliver."""
    if whole <= 0 or part <= 0:
        return "0%"
    p = 100 * part / whole
    return "<1%" if p < 1 else f"{p:.0f}%"


def dollars(cost: float) -> str:
    """Dollars at list prices: whole ones, cents under ten."""
    return f"${cost:,.0f}" if cost >= 10 else f"${cost:.2f}"


def amount(tokens: int) -> str:
    """Tokens, short: 950, 12K, 3.4M."""
    if tokens >= 1_000_000:
        return f"{tokens / 1_000_000:.1f}M"
    if tokens >= 1_000:
        return f"{tokens / 1_000:.0f}K"
    return str(tokens)


def summary(spent: Iterable[Spent], titles: Mapping[str, str], limit: int = 15) -> str:
    """Where the tokens went, as text for the usher agent: each who, the most
    used this week first, with its share of the last 5 hours and of the
    week, by list price."""
    rows = list(spent)
    if not rows:
        return "No Claude Code session used any tokens in the last 7 days."
    recent = sum(s.recent.cost for s in rows)
    week = sum(s.week.cost for s in rows)
    lines = [
        "Tokens over the last 5 hours and 7 days, every Claude Code session on this "
        "machine, weighed by API list prices (a guide to where usage goes, not a bill: "
        f"{dollars(recent)} and {dollars(week)} at list prices).",
    ]
    for s in rows[:limit]:
        name = s.who if s.kind != "outside" else f"outside Usher, in {s.who}"
        if s.who in titles:
            name += f" ({titles[s.who]})"
        w = s.week
        lines.append(
            f"- {name}: {share(s.recent.cost, recent)} of the last 5 h, "
            f"{share(w.cost, week)} of the week ({amount(w.total)} tokens: "
            f"{amount(w.output)} output, {amount(w.cache_write)} written to the cache, "
            f"{amount(w.cache_read)} read from it, {amount(w.input)} other input; "
            f"{s.sessions} session(s), {s.model or 'model unknown'}, "
            f"context now {amount(s.context)})."
        )
    if len(rows) > limit:
        lines.append(f"- and {len(rows) - limit} more, using less.")
    return "\n".join(lines)
