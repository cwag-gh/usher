"""Recall: the usher agent's search of its past chats, for what its memory
does not hold and the conversation in view no longer shows.

Two sources. The chat as Usher keeps it (the database's `chat` table): every
message of the user's, every answer, and a line for each thing the agent did,
from every conversation since the first. And the transcripts the CLI keeps of
the agent's model sessions, one file each in the folder it names for the
agent's own folder (`folder_for`), for what the chat does not show: what the
agent read (a page, a search's results, a card, a session's turns), and the
summaries compaction left of the conversation. Their messages and answers
are the chat's own, so only those two are taken from them. Of the format,
only `type`, `timestamp`, `isSidechain`, `isCompactSummary` and the content
blocks are relied on (docs/sdk-notes.md, Step 2 note 20).

A search goes by words, not meaning: a passage scores one for each of the
query's words it has (a word matches at the start of one, so "engineer" finds
"engineers"), and more for the query whole as a phrase; the latest comes first
among equals. Pure functions, but `Transcripts`, which reads the files again
only when one changed.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import threading
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from usher.agent import projects_folder
from usher.db import ChatRow

HITS = 10  # passages a search returns, unless asked for another number
SNIPPET = 360  # characters of a passage shown with a hit
READ_SNIPPET = 900  # of a page or card it read, which the chat does not keep
SHORT = 200  # a tool's result shorter than this ("Done.") is not worth finding
# Results the chat or the state says again, or that are the search itself.
SKIPPED = frozenset(
    {
        "Read",
        "Grep",
        "Glob",
        "mcp__usher__state",
        "mcp__usher__read_backlog",
        "mcp__usher__usage",
        "mcp__usher__tokens",
        "mcp__usher__hub_log",
        "mcp__usher__recall",
        "mcp__usher__read_chat",
    }
)
READ_AS = {
    "WebFetch": "read a page",
    "WebSearch": "searched the web",
    "mcp__usher__read_card": "read a card",
    "mcp__usher__read_transcript": "read a session's turns",
    "mcp__usher__old_cards": "read the old cards",
}
SUMMARY = "a summary of the conversation before it"
# What a passage from the web is said to be: one recalled brings the page back
# into the agent's context, as reading it did. A summary may repeat a page, and
# does not say whether it does, so it counts as one.
FROM_WEB = frozenset({READ_AS["WebFetch"], READ_AS["WebSearch"], SUMMARY})
WHO = {
    "you": "the user",
    "usher": "you (the usher agent)",
    "tool": "you did",
    "proposal": "you proposed",
    "timer": "a timer fired",
    "note": "Usher noted",
}
_COMMON = """a about after again all also an and any are as at be been but by can could did do
    does doing for from get got had has have he her here him his how i if in into is it its
    just me more my no not now of on or our out over she so some than that the their them
    then there these they this those to up us very was we were what when where which while
    who whom why will with would you your yours"""
STOP = frozenset(_COMMON.split())  # words too common to tell passages apart


@dataclass(frozen=True)
class Passage:
    """One thing said, done or read in a past chat."""

    at: float
    who: str  # "the user", "you (the usher agent)", "read a page", "a summary", …
    text: str
    row: int | None = None  # its line in the chat, for one from the chat
    chat: int | None = None  # its conversation, for one from the chat


@dataclass(frozen=True)
class Hit:
    passage: Passage
    score: int
    snippet: str


def from_chat(rows: Iterable[ChatRow]) -> list[Passage]:
    """The chat's lines, as passages: a message waiting to go is not one yet."""
    out: list[Passage] = []
    for r in rows:
        if r.role not in WHO:
            continue
        text = r.text
        if r.role == "proposal":
            p = r.payload
            what = " ".join(str(p.get(k) or "") for k in ("kind", "project", "title", "said"))
            text = f"({' '.join(what.split())}, {p.get('status', '')}) {r.text}"
        out.append(Passage(r.at, WHO[r.role], text, r.id, r.chat))
    return out


def folder_for(cwd: Path, projects: Path | None = None) -> Path:
    """Where the CLI keeps the transcripts of sessions begun in `cwd`: under
    its projects folder (`CLAUDE_CONFIG_DIR`'s, if set, as it inherits ours),
    the path with each character but a letter or a digit made "-"."""
    return (projects or projects_folder()) / re.sub(r"[^A-Za-z0-9]", "-", str(cwd))


def _at(stamp: object) -> float | None:
    try:
        return dt.datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _text(content: object) -> str:
    """The text of a message's or a tool result's content: a string, or a
    list of blocks of which the text ones count."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    texts: list[str] = []
    for block in cast("list[Any]", content):
        if isinstance(block, dict):
            b = cast("dict[str, Any]", block)
            if b.get("type") == "text":
                texts.append(str(b.get("text") or ""))
    return "\n".join(texts)


def from_transcript(lines: Iterable[str]) -> list[Passage]:
    """What a transcript of the agent's has that the chat does not: the result
    of each tool call worth finding again, headed with what was asked of it
    (a page's address, a search's query), and each summary compaction wrote.
    Lines that are not whole JSON (the CLI may be writing the last) are left."""
    asked: dict[str, tuple[str, dict[str, Any]]] = {}  # a call's id: its tool and input
    out: list[Passage] = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        e = cast("dict[str, Any]", entry)
        if e.get("isSidechain") or e.get("type") not in ("user", "assistant"):
            continue
        at = _at(e.get("timestamp"))
        message: Any = e.get("message")
        if at is None or not isinstance(message, dict):
            continue
        content: Any = cast("dict[str, Any]", message).get("content")
        if e.get("type") == "user" and e.get("isCompactSummary"):
            out.append(Passage(at, SUMMARY, _text(content)))
            continue
        if not isinstance(content, list):
            continue
        for block in cast("list[Any]", content):
            if not isinstance(block, dict):
                continue
            b = cast("dict[str, Any]", block)
            if b.get("type") == "tool_use":
                given: Any = b.get("input")
                inputs = cast("dict[str, Any]", given) if isinstance(given, dict) else {}
                asked[str(b.get("id"))] = (str(b.get("name") or ""), inputs)
            elif b.get("type") == "tool_result" and not b.get("is_error"):
                name, inputs = asked.get(str(b.get("tool_use_id")), ("", {}))
                text = _text(b.get("content"))
                if name in SKIPPED or len(text) < SHORT:
                    continue
                head = inputs.get("url") or inputs.get("query") or ""
                if not head and inputs:
                    head = " ".join(f"{k}={v}" for k, v in inputs.items())
                who = READ_AS.get(name, f"used {name.removeprefix('mcp__usher__')}")
                out.append(Passage(at, who, f"{head}\n{text}" if head else text))
    return out


class Transcripts:
    """The passages of the agent's transcripts, each file read again only
    when it changed. Read off the event loop: a week's files are a few MB."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self._read: dict[Path, tuple[tuple[int, int], list[Passage]]] = {}
        self._lock = threading.Lock()

    def passages(self) -> list[Passage]:
        with self._lock:
            try:
                files = sorted(self.folder.glob("*.jsonl"))
            except OSError:
                return []
            out: list[Passage] = []
            for path in files:
                try:
                    st = path.stat()
                    stamp = (st.st_mtime_ns, st.st_size)
                    known = self._read.get(path)
                    if known is None or known[0] != stamp:
                        data = path.read_bytes()
                        # Split at "\n" alone: a page's text may hold the
                        # other line breaks `splitlines` cuts at, as they are.
                        whole = data[: data.rfind(b"\n") + 1].decode("utf-8", errors="replace")
                        known = (stamp, from_transcript(whole.split("\n")))
                        self._read[path] = known
                except OSError:
                    continue  # gone, or not readable now
                out += known[1]
            return out


def words(query: str) -> list[str]:
    """The words of a query that count: each once, lower case, with no
    words too common to tell passages apart."""
    found = re.findall(r"\w+", query.lower())
    return list(dict.fromkeys(w for w in found if w not in STOP and (len(w) > 1 or w.isdigit())))


def search(passages: Sequence[Passage], query: str, limit: int = HITS) -> list[Hit]:
    """The passages that best match `query`, the best first: the most of its
    words, then the query whole as a phrase, then the latest."""
    wanted = words(query)
    if not wanted:
        return []
    patterns = [re.compile(rf"\b{re.escape(w)}", re.IGNORECASE) for w in wanted]
    phrase = " ".join(query.lower().split())
    scored: list[tuple[int, float, Passage, list[int]]] = []
    for p in passages:
        where = [m.start() for m in (pat.search(p.text) for pat in patterns) if m]
        if not where:
            continue
        score = len(where) * 2 + (1 if len(wanted) > 1 and phrase in p.text.lower() else 0)
        scored.append((score, p.at, p, where))
    scored.sort(key=lambda s: (s[0], s[1]), reverse=True)
    hits: list[Hit] = []
    for score, _, p, where in scored[:limit]:
        width = SNIPPET if p.row is not None else READ_SNIPPET
        hits.append(Hit(p, score, snippet(p.text, min(where), width)))
    return hits


def snippet(text: str, at: int, width: int = SNIPPET) -> str:
    """About `width` characters of `text` around position `at`, on one line,
    with "…" where it was cut."""
    start = max(0, at - width // 3)
    end = min(len(text), start + width)
    start = max(0, min(start, end - width))
    cut = " ".join(text[start:end].split())
    return ("…" if start > 0 else "") + cut + ("…" if end < len(text) else "")


def when(at: float) -> str:
    """A past moment as a hit names it: "Wed 16 Dec 2026, 09:10"."""
    return time.strftime("%a %-d %b %Y, %H:%M", time.localtime(at))


def day_of(at: float) -> str:
    """The local day of a moment, as read_chat takes it: "2026-12-16"."""
    return time.strftime("%Y-%m-%d", time.localtime(at))


def render(hits: Sequence[Hit], query: str) -> str:
    """Hits as the agent reads them, each with its day to read whole."""
    if not hits:
        return (
            f'Nothing in the past chats matches "{query}". Try other words: the ones the user '
            "would have used then, or fewer of them."
        )
    lines = [f'Found {len(hits)} for "{query}", the best first:']
    for h in hits:
        p = h.passage
        where = f", chat row {p.row}" if p.row is not None else ", from your transcript"
        lines.append(f"- {when(p.at)}{where}, {p.who}: {h.snippet}")
    days = list(dict.fromkeys(day_of(h.passage.at) for h in hits))
    lines.append(f"Read a day's chat whole with read_chat (day: {', '.join(days[:5])}).")
    return "\n".join(lines)


def chat_line(row: ChatRow) -> str | None:
    """One line of a past chat, as read_chat gives it."""
    clock = time.strftime("%H:%M", time.localtime(row.at))
    images = row.payload.get("images")
    shown = f" [images {', '.join(map(str, cast('list[Any]', images)))}]" if images else ""
    if row.role == "you":
        return f"{clock} The user: {row.text}{shown}"
    if row.role == "usher":
        return f"{clock} You: {row.text}"
    if row.role == "tool":
        return f"{clock} → {row.text}{shown}"
    if row.role == "proposal":
        p = row.payload
        what = p.get("title") or p.get("project") or ""
        result = f" → {p['result']}" if p.get("result") else ""
        status = p.get("status", "")
        return f"{clock} You proposed ({p.get('kind', '')} {what}, {status}): {row.text}{result}"
    if row.role == "timer":
        return f"{clock} Timer {row.payload.get('timer', '')} fired: {row.text}"
    if row.role == "note":
        return f"{clock} Usher: {row.text}"
    return None
