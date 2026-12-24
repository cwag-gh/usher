"""SQLite through the standard library: projects, cards and an append-only event log.

The hub uses one connection from the event loop's thread only, and every write
commits at once.
"""

from __future__ import annotations

import base64
import fcntl
import json
import sqlite3
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from usher.cards import CardState, Kind, RunState
from usher.config import ProjectConfig

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    name TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    model TEXT NOT NULL,
    weight INTEGER NOT NULL,
    session_id TEXT,
    state TEXT NOT NULL DEFAULT 'idle',
    last_instruction TEXT,
    last_activity_at REAL,
    progress TEXT,
    title TEXT,
    repo TEXT,
    branch TEXT,
    worktree INTEGER NOT NULL DEFAULT 0,
    finished_at REAL,
    colour INTEGER
);
CREATE TABLE IF NOT EXISTS cards (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project TEXT NOT NULL REFERENCES projects(name),
    kind TEXT NOT NULL,
    body TEXT NOT NULL,
    state TEXT NOT NULL,
    answer TEXT,
    created_at REAL NOT NULL,
    skipped_at REAL,
    answered_at REAL,
    snoozed_until REAL
);
CREATE INDEX IF NOT EXISTS cards_open ON cards(state) WHERE state = 'open';
CREATE TABLE IF NOT EXISTS chat (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat INTEGER NOT NULL,
    at REAL NOT NULL,
    role TEXT NOT NULL,
    text TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}'
);
-- Images the user posted in the chat. Kept, as the chat is, since the agent
-- passes one on by its id, the image's number, to a task or a proposal.
CREATE TABLE IF NOT EXISTS chat_images (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat INTEGER NOT NULL,
    media_type TEXT NOT NULL,
    data BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    project TEXT,
    type TEXT NOT NULL,
    payload TEXT NOT NULL
);
-- For when each project's work started, which the overview asks every poll.
CREATE INDEX IF NOT EXISTS events_by_project ON events(project, type, at);
-- Timers the usher agent set (timers.py), kept so they outlast a restart.
CREATE TABLE IF NOT EXISTS timers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    set_at REAL NOT NULL,
    due_at REAL NOT NULL,
    text TEXT NOT NULL,
    wake INTEGER NOT NULL DEFAULT 0,
    every REAL,
    until_at REAL,
    state TEXT NOT NULL DEFAULT 'pending',
    fired_at REAL,
    fired INTEGER NOT NULL DEFAULT 0,
    notice TEXT,
    notice_at REAL
);
-- Messages sent to a session while its turn ran, held until the turn ends
-- (Hub.send), then sent to it together. Kept, so they outlast a restart.
-- `images`: a JSON list of [media type, base64 data]. `state`: "queued",
-- then "sent", "taken back" (the user took it back to edit or drop) or
-- "dropped" (its task was removed). `heading`: what goes before it to the
-- session alone, for a message the usher agent sent with no click
-- (USHER_SENT); empty for the user's own.
CREATE TABLE IF NOT EXISTS queued (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project TEXT NOT NULL,
    at REAL NOT NULL,
    text TEXT NOT NULL,
    images TEXT NOT NULL DEFAULT '[]',
    state TEXT NOT NULL DEFAULT 'queued',
    done_at REAL,
    heading TEXT NOT NULL DEFAULT ''
);
-- Permission rules kept for a repo (rules.py), as "Always allow in this repo"
-- on a permission card saved them: what a session in the repo, or in one of
-- its tasks, may do without a card. `card`: the card it was saved from. A
-- rule removed keeps its row, with when.
CREATE TABLE IF NOT EXISTS allow_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo TEXT NOT NULL,
    rule TEXT NOT NULL,
    added_at REAL NOT NULL,
    card INTEGER,
    removed_at REAL
);
-- Features the usher agent suggested for Usher from how it was used
-- (suggest.py), each a proposal to start a task in Usher's repo: the
-- pattern it saw, with its number (`count`), and what came of it. `state`:
-- "open", then "started" (as `task`) or "turned down". `again_of`: the
-- turned-down suggestion this one makes again, its pattern having grown.
CREATE TABLE IF NOT EXISTS suggestions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    title TEXT NOT NULL,
    pattern TEXT NOT NULL,
    count REAL,
    state TEXT NOT NULL DEFAULT 'open',
    decided_at REAL,
    task TEXT,
    again_of INTEGER
);
"""
# Project columns added since the first release, and added to an older
# database when it is opened.
ADDED_COLUMNS = {
    "progress": "TEXT",
    "title": "TEXT",
    "repo": "TEXT",
    "branch": "TEXT",
    "worktree": "INTEGER NOT NULL DEFAULT 0",
    "finished_at": "REAL",
    "colour": "INTEGER",
}
# Card columns added since, likewise.
ADDED_CARD_COLUMNS = {
    "snoozed_until": "REAL",
    "replies": "TEXT",
}
# And the held messages'.
ADDED_QUEUED_COLUMNS = {
    "heading": "TEXT NOT NULL DEFAULT ''",
}


@dataclass(frozen=True)
class ProjectRow:
    name: str
    path: Path
    model: str
    weight: int
    session_id: str | None
    state: RunState
    last_instruction: str | None
    last_activity_at: float | None
    # What the agent last said while its background work runs on, for the
    # overview. Cleared when the project's next card is raised.
    progress: str | None
    # A few words for the work, written by a model from the messages sent.
    title: str | None = None
    # A task: a session in a worktree Usher made from the project `repo`, on
    # `branch`. None for a project from usher.toml.
    repo: str | None = None
    branch: str | None = None
    worktree: bool = False  # Usher made the worktree, so finishing removes it
    finished_at: float | None = None
    # Its colour on every page, a place in views.PROJECT_HUES: given once,
    # and kept for good. None until the hub gives it one.
    colour: int | None = None

    @property
    def closed(self) -> bool:
        """A task whose work was closed: closing its last card cleared it,
        so it is off the overview (Hub.overview) until a card from it comes."""
        return self.repo is not None and self.last_instruction is None


@dataclass(frozen=True)
class CardRow:
    id: int
    project: str
    kind: Kind
    body: str
    state: CardState
    answer: str | None
    created_at: float
    skipped_at: float | None
    answered_at: float | None
    snoozed_until: float | None = None  # "not now": out of the queue until then
    # The likely answers the reply offers, each a button on the card
    # (agent.split_replies); none for most cards.
    replies: tuple[str, ...] = ()


@dataclass(frozen=True)
class ChatRow:
    """One line of the chat with the usher agent: what the user said ("you"),
    its answer ("usher"), what it changed ("tool"), what it proposes
    ("proposal", with the proposal in `payload`) or a note from Usher."""

    id: int
    chat: int  # which conversation: one goes on from day to day, until "new chat"
    at: float
    role: str
    text: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class ChatImageRow:
    """An image posted in the chat. Its id is its number, which the agent
    sees it by and passes it on by."""

    id: int
    chat: int
    media_type: str
    data: bytes


@dataclass(frozen=True)
class TimerRow:
    """A timer the usher agent set (timers.py): a reminder for the user, or,
    with `wake`, a turn of the agent's own."""

    id: int
    set_at: float
    due_at: float  # its next firing
    text: str
    wake: bool
    every: float | None  # seconds between firings; None: it fires once
    until: float | None  # it fires no later than this
    state: str  # "pending", "done" (its last firing came) or "cancelled"
    fired_at: float | None  # its latest firing
    fired: int  # how many times it has fired
    # What the bar shows of its latest firing, until the user dismisses it.
    notice: str | None
    notice_at: float | None


@dataclass(frozen=True)
class QueuedRow:
    """A message held for a session until its turn ends (Hub.send)."""

    id: int
    project: str
    at: float
    text: str
    images: tuple[tuple[str, bytes], ...]  # (media type, data) of each
    state: str
    heading: str = ""  # the usher agent's (USHER_SENT), or empty: the user's own


@dataclass(frozen=True)
class RuleRow:
    """A permission rule kept for a repo (rules.py), as written."""

    id: int
    repo: str
    rule: str
    added_at: float
    card: int | None  # the permission card it was saved from


@dataclass(frozen=True)
class SuggestionRow:
    """A feature the usher agent suggested for Usher (suggest.py)."""

    id: int
    at: float
    title: str
    pattern: str  # what it saw that calls for it
    count: float | None  # the pattern's number then, to set the next week's beside
    state: str  # "open", "started" or "turned down"
    decided_at: float | None
    task: str | None  # the task started from it
    again_of: int | None  # the turned-down suggestion it made again


@dataclass(frozen=True)
class EventRow:
    id: int
    at: float
    project: str | None
    type: str
    payload: dict[str, Any]


class Store:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    @classmethod
    def open(cls, path: Path | str) -> Store:
        conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(SCHEMA)
        for table, added in (
            ("projects", ADDED_COLUMNS),
            ("cards", ADDED_CARD_COLUMNS),
            ("queued", ADDED_QUEUED_COLUMNS),
        ):
            columns = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
            for column, kind in added.items():
                if column not in columns:  # a database from before the column
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
        return cls(conn)

    def close(self) -> None:
        self._conn.close()

    # Projects

    def sync_projects(self, configs: Iterable[ProjectConfig]) -> None:
        """Add new projects with their starting weight. For known projects the
        config's path and model win; the weight, session and state are kept.
        A task that had its repo's model (as every task has, made with it)
        takes the repo's new one too, so a model changed in usher.toml, or
        the default's, reaches the tasks' sessions when they next start."""
        for c in configs:
            self._conn.execute(
                "UPDATE projects SET model = ? WHERE repo = ? "
                "AND model = (SELECT model FROM projects WHERE name = ?)",
                (c.model, c.name, c.name),
            )
            self._conn.execute(
                "INSERT INTO projects (name, path, model, weight) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(name) DO UPDATE SET path = excluded.path, model = excluded.model",
                (c.name, str(c.path), c.model, c.weight),
            )

    def projects(self) -> list[ProjectRow]:
        rows = self._conn.execute("SELECT * FROM projects ORDER BY weight DESC, name").fetchall()
        return [_project(r) for r in rows]

    def project(self, name: str) -> ProjectRow | None:
        row = self._conn.execute("SELECT * FROM projects WHERE name = ?", (name,)).fetchone()
        return _project(row) if row else None

    def set_weight(self, name: str, weight: int) -> None:
        self._conn.execute("UPDATE projects SET weight = ? WHERE name = ?", (weight, name))

    def set_session_id(self, name: str, session_id: str) -> None:
        self._conn.execute("UPDATE projects SET session_id = ? WHERE name = ?", (session_id, name))

    def set_state(self, name: str, state: RunState) -> None:
        self._conn.execute("UPDATE projects SET state = ? WHERE name = ?", (state.value, name))

    def set_last_instruction(self, name: str, text: str) -> None:
        self._conn.execute("UPDATE projects SET last_instruction = ? WHERE name = ?", (text, name))

    def set_progress(self, name: str, text: str | None) -> None:
        self._conn.execute("UPDATE projects SET progress = ? WHERE name = ?", (text, name))

    def set_colour(self, name: str, colour: int) -> None:
        self._conn.execute("UPDATE projects SET colour = ? WHERE name = ?", (colour, name))

    def set_title(self, name: str, title: str) -> None:
        self._conn.execute("UPDATE projects SET title = ? WHERE name = ?", (title, name))

    def clear_work(self, name: str) -> None:
        """Forget the project's last piece of work: its title, last message and
        progress, and an error it ended on. Its session is kept."""
        self._conn.execute(
            "UPDATE projects SET title = NULL, last_instruction = NULL, progress = NULL, "
            "state = ? WHERE name = ?",
            (RunState.IDLE.value, name),
        )

    def instructions(self, name: str, limit: int) -> list[str]:
        """The last `limit` messages sent to the project since its work was
        last cleared, oldest first."""
        rows = self._conn.execute(
            "SELECT payload FROM events WHERE project = ? AND type = 'instruction_sent' "
            "AND id > (SELECT COALESCE(MAX(id), 0) FROM events "
            "WHERE project = ? AND type = 'work_cleared') "
            "ORDER BY id DESC LIMIT ?",
            (name, name, limit),
        ).fetchall()
        texts = [json.loads(r["payload"]).get("text") for r in reversed(rows)]
        return [t for t in texts if isinstance(t, str)]

    # Tasks: sessions in worktrees Usher made

    def add_task(
        self, name: str, path: Path, model: str, weight: int, repo: str, branch: str
    ) -> None:
        self._conn.execute(
            "INSERT INTO projects (name, path, model, weight, repo, branch, worktree) "
            "VALUES (?, ?, ?, ?, ?, ?, 1)",
            (name, str(path), model, weight, repo, branch),
        )

    def tasks(self) -> list[ProjectRow]:
        """Tasks not yet finished, oldest first."""
        rows = self._conn.execute(
            "SELECT * FROM projects WHERE repo IS NOT NULL AND finished_at IS NULL ORDER BY rowid"
        ).fetchall()
        return [_project(r) for r in rows]

    def work_started(self) -> dict[str, float]:
        """When each project's current work started, for sorting the overview:
        a task's start, or, for a project from usher.toml, its first message
        since its row was last cleared (closing its last card ends a piece of
        work). Projects with no such time are left out."""
        rows = self._conn.execute(
            "SELECT e.project AS project, MIN(e.at) AS at FROM events e "
            "JOIN projects p ON p.name = e.project "
            "WHERE (p.repo IS NOT NULL AND e.type = 'task_started') "
            "OR (p.repo IS NULL AND e.type = 'instruction_sent' AND e.at > COALESCE("
            "(SELECT MAX(c.at) FROM events c WHERE c.project = e.project "
            "AND c.type = 'work_cleared'), 0)) "
            "GROUP BY e.project"
        )
        return {r["project"]: r["at"] for r in rows.fetchall()}

    def finish_task(self, name: str, at: float) -> None:
        self._conn.execute("UPDATE projects SET finished_at = ? WHERE name = ?", (at, name))

    def touch(self, name: str, at: float) -> None:
        self._conn.execute("UPDATE projects SET last_activity_at = ? WHERE name = ?", (at, name))

    # Cards

    def add_card(
        self, project: str, kind: Kind, body: str, at: float, replies: Iterable[str] = ()
    ) -> int:
        offered = list(replies)
        cur = self._conn.execute(
            "INSERT INTO cards (project, kind, body, state, created_at, replies)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                project,
                kind.value,
                body,
                CardState.OPEN.value,
                at,
                json.dumps(offered) if offered else None,
            ),
        )
        assert cur.lastrowid is not None
        return cur.lastrowid

    def card(self, card_id: int) -> CardRow | None:
        row = self._conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        return _card(row) if row else None

    def open_cards(self, project: str | None = None) -> list[CardRow]:
        if project is None:
            rows = self._conn.execute("SELECT * FROM cards WHERE state = 'open' ORDER BY id")
        else:
            rows = self._conn.execute(
                "SELECT * FROM cards WHERE state = 'open' AND project = ? ORDER BY id", (project,)
            )
        return [_card(r) for r in rows.fetchall()]

    def open_counts(self) -> dict[str, int]:
        """How many open cards each project has; projects with none are left out."""
        rows = self._conn.execute(
            "SELECT project, COUNT(*) AS n FROM cards WHERE state = 'open' GROUP BY project"
        )
        return {r["project"]: r["n"] for r in rows.fetchall()}

    def finish_card(self, card_id: int, state: CardState, answer: str | None, at: float) -> None:
        self._conn.execute(
            "UPDATE cards SET state = ?, answer = ?, answered_at = ? WHERE id = ?",
            (state.value, answer, at, card_id),
        )

    def old_cards(self, limit: int = 500) -> list[CardRow]:
        """Cards no longer open, the latest first by when they were answered,
        closed or went stale."""
        rows = self._conn.execute(
            "SELECT * FROM cards WHERE state != 'open' "
            "ORDER BY COALESCE(answered_at, created_at) DESC, id DESC LIMIT ?",
            (limit,),
        )
        return [_card(r) for r in rows.fetchall()]

    def cards_since(self, at: float) -> list[CardRow]:
        """Cards raised at or after `at`, oldest first."""
        rows = self._conn.execute("SELECT * FROM cards WHERE created_at >= ? ORDER BY id", (at,))
        return [_card(r) for r in rows.fetchall()]

    def last_card(self, project: str) -> CardRow | None:
        row = self._conn.execute(
            "SELECT * FROM cards WHERE project = ? ORDER BY id DESC LIMIT 1", (project,)
        ).fetchone()
        return _card(row) if row else None

    def titles(self) -> dict[str, list[tuple[float, str]]]:
        """Each project's titles as they were written, oldest first, with when."""
        rows = self._conn.execute(
            "SELECT at, project, payload FROM events WHERE type = 'titled' ORDER BY id"
        )
        out: dict[str, list[tuple[float, str]]] = {}
        for r in rows.fetchall():
            title = json.loads(r["payload"]).get("title")
            if isinstance(title, str) and r["project"]:
                out.setdefault(r["project"], []).append((r["at"], title))
        return out

    def skip_card(self, card_id: int, at: float | None) -> None:
        """Send a card to the back of the queue, skipped at `at`, or put it
        back in its place (None)."""
        self._conn.execute("UPDATE cards SET skipped_at = ? WHERE id = ?", (at, card_id))

    def snooze_card(self, card_id: int, until: float | None) -> None:
        """Park a card until `until`, or bring it back (None). Either way it
        takes its place again as if never skipped."""
        self._conn.execute(
            "UPDATE cards SET snoozed_until = ?, skipped_at = NULL WHERE id = ?", (until, card_id)
        )

    # The usher agent's chat

    def add_chat(
        self, chat: int, role: str, text: str, at: float, payload: dict[str, Any] | None = None
    ) -> int:
        cur = self._conn.execute(
            "INSERT INTO chat (chat, at, role, text, payload) VALUES (?, ?, ?, ?, ?)",
            (chat, at, role, text, json.dumps(payload or {})),
        )
        assert cur.lastrowid is not None
        return cur.lastrowid

    def chat_rows(self, chat: int, after: int = 0) -> list[ChatRow]:
        """A conversation's rows, oldest first; with `after`, those after that row."""
        rows = self._conn.execute(
            "SELECT * FROM chat WHERE chat = ? AND id > ? ORDER BY id", (chat, after)
        )
        return [_chat(r) for r in rows.fetchall()]

    def chat_tail(self, chat: int, limit: int) -> list[ChatRow]:
        """A conversation's latest `limit` rows, oldest first."""
        rows = self._conn.execute(
            "SELECT * FROM (SELECT * FROM chat WHERE chat = ? ORDER BY id DESC LIMIT ?) "
            "ORDER BY id",
            (chat, limit),
        )
        return [_chat(r) for r in rows.fetchall()]

    def chat_from(self, start: int) -> list[ChatRow]:
        """Every conversation's rows from row `start` on, oldest first."""
        rows = self._conn.execute("SELECT * FROM chat WHERE id >= ? ORDER BY id", (start,))
        return [_chat(r) for r in rows.fetchall()]

    def chat_page_before(self, before: int | None, limit: int) -> int | None:
        """Where the `limit` rows before row `before` (None: before none, so
        the last `limit`) start, in any conversation; None if there are none."""
        row = self._conn.execute(
            "SELECT MIN(id) AS start FROM (SELECT id FROM chat WHERE id < ? "
            "ORDER BY id DESC LIMIT ?)",
            (before if before is not None else 2**62, limit),
        ).fetchone()
        return int(row["start"]) if row["start"] is not None else None

    def chat_history(self, since: float = 0, until: float | None = None) -> list[ChatRow]:
        """Every conversation's rows from `since` until `until`, oldest first."""
        rows = self._conn.execute(
            "SELECT * FROM chat WHERE at >= ? AND at < ? ORDER BY id",
            (since, until if until is not None else 1e300),
        )
        return [_chat(r) for r in rows.fetchall()]

    def chat_row(self, row_id: int) -> ChatRow | None:
        row = self._conn.execute("SELECT * FROM chat WHERE id = ?", (row_id,)).fetchone()
        return _chat(row) if row else None

    def set_chat_payload(self, row_id: int, payload: dict[str, Any]) -> None:
        self._conn.execute(
            "UPDATE chat SET payload = ? WHERE id = ?", (json.dumps(payload), row_id)
        )

    def rows_with_role(self, role: str) -> list[ChatRow]:
        """Every chat's rows in one role, oldest first."""
        rows = self._conn.execute("SELECT * FROM chat WHERE role = ? ORDER BY id", (role,))
        return [_chat(r) for r in rows.fetchall()]

    def delete_chat_row(self, row_id: int) -> None:
        self._conn.execute("DELETE FROM chat WHERE id = ?", (row_id,))

    def add_chat_image(self, chat: int, media_type: str, data: bytes) -> int:
        cur = self._conn.execute(
            "INSERT INTO chat_images (chat, media_type, data) VALUES (?, ?, ?)",
            (chat, media_type, data),
        )
        assert cur.lastrowid is not None
        return cur.lastrowid

    def chat_image(self, image_id: int) -> ChatImageRow | None:
        r = self._conn.execute("SELECT * FROM chat_images WHERE id = ?", (image_id,)).fetchone()
        return ChatImageRow(r["id"], r["chat"], r["media_type"], r["data"]) if r else None

    def events_after(self, event_id: int, limit: int = 200) -> list[EventRow]:
        """Events since `event_id`, oldest first, at most the latest `limit`."""
        rows = self._conn.execute(
            "SELECT * FROM (SELECT * FROM events WHERE id > ? ORDER BY id DESC LIMIT ?) "
            "ORDER BY id",
            (event_id, limit),
        )
        return [
            EventRow(r["id"], r["at"], r["project"], r["type"], json.loads(r["payload"]))
            for r in rows.fetchall()
        ]

    def events_since(self, at: float) -> list[EventRow]:
        """Events at or after `at`, oldest first."""
        rows = self._conn.execute("SELECT * FROM events WHERE at >= ? ORDER BY id", (at,))
        return [
            EventRow(r["id"], r["at"], r["project"], r["type"], json.loads(r["payload"]))
            for r in rows.fetchall()
        ]

    def last_event_id(self) -> int:
        row = self._conn.execute("SELECT COALESCE(MAX(id), 0) AS n FROM events").fetchone()
        return int(row["n"])

    # The usher agent's timers

    def add_timer(
        self,
        set_at: float,
        due_at: float,
        text: str,
        wake: bool,
        every: float | None = None,
        until: float | None = None,
    ) -> int:
        cur = self._conn.execute(
            "INSERT INTO timers (set_at, due_at, text, wake, every, until_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (set_at, due_at, text, int(wake), every, until),
        )
        assert cur.lastrowid is not None
        return cur.lastrowid

    def timer(self, timer_id: int) -> TimerRow | None:
        row = self._conn.execute("SELECT * FROM timers WHERE id = ?", (timer_id,)).fetchone()
        return _timer(row) if row else None

    def timers(self, due_by: float | None = None) -> list[TimerRow]:
        """The timers still to fire, the next first; with `due_by`, those due
        by then."""
        query = "SELECT * FROM timers WHERE state = 'pending'"
        if due_by is None:
            rows = self._conn.execute(query + " ORDER BY due_at, id")
        else:
            rows = self._conn.execute(query + " AND due_at <= ? ORDER BY due_at, id", (due_by,))
        return [_timer(r) for r in rows.fetchall()]

    def timer_fired(self, timer_id: int, at: float, next_due: float | None) -> None:
        """It fired at `at`: it comes again at `next_due`, or, with None, it is done."""
        self._conn.execute(
            "UPDATE timers SET fired_at = ?, fired = fired + 1, due_at = COALESCE(?, due_at), "
            "state = CASE WHEN ? IS NULL THEN 'done' ELSE state END WHERE id = ?",
            (at, next_due, next_due, timer_id),
        )

    def cancel_timer(self, timer_id: int) -> None:
        self._conn.execute(
            "UPDATE timers SET state = 'cancelled' WHERE id = ? AND state = 'pending'",
            (timer_id,),
        )

    def set_timer_notice(self, timer_id: int, notice: str | None, at: float) -> None:
        self._conn.execute(
            "UPDATE timers SET notice = ?, notice_at = ? WHERE id = ?",
            (notice, at if notice is not None else None, timer_id),
        )

    def timer_notices(self) -> list[TimerRow]:
        """Timers whose latest firing the bar shows, the latest first."""
        rows = self._conn.execute(
            "SELECT * FROM timers WHERE notice IS NOT NULL ORDER BY notice_at DESC, id DESC"
        )
        return [_timer(r) for r in rows.fetchall()]

    def session_ids(self) -> dict[str, str]:
        """Every session id a project or task has had, each to its project:
        its current one, and those the events say it had before."""
        found: dict[str, str] = {}
        rows = self._conn.execute(
            "SELECT project, payload FROM events WHERE type = 'session_id' ORDER BY id"
        )
        for r in rows.fetchall():
            session = json.loads(r["payload"]).get("session_id")
            if isinstance(session, str) and r["project"]:
                found[session] = r["project"]
        for p in self.projects():
            if p.session_id:
                found[p.session_id] = p.name
        return found

    # Messages held for a session until its turn ends

    def add_queued(
        self,
        project: str,
        text: str,
        images: Iterable[tuple[str, bytes]],
        at: float,
        heading: str = "",
    ) -> int:
        kept = [[media_type, base64.b64encode(data).decode("ascii")] for media_type, data in images]
        cur = self._conn.execute(
            "INSERT INTO queued (project, at, text, images, heading) VALUES (?, ?, ?, ?, ?)",
            (project, at, text, json.dumps(kept), heading),
        )
        return int(cur.lastrowid or 0)

    def queued(self, project: str | None = None) -> list[QueuedRow]:
        """The messages still held, oldest first: a project's, or every one."""
        if project is None:
            rows = self._conn.execute("SELECT * FROM queued WHERE state = 'queued' ORDER BY id")
        else:
            rows = self._conn.execute(
                "SELECT * FROM queued WHERE state = 'queued' AND project = ? ORDER BY id",
                (project,),
            )
        return [_queued(r) for r in rows.fetchall()]

    def queued_message(self, queued_id: int) -> QueuedRow | None:
        row = self._conn.execute("SELECT * FROM queued WHERE id = ?", (queued_id,)).fetchone()
        return _queued(row) if row else None

    def set_queued(self, ids: Iterable[int], state: str, at: float) -> None:
        """Let messages go: "sent", "taken back" or "dropped"."""
        self._conn.executemany(
            "UPDATE queued SET state = ?, done_at = ? WHERE id = ? AND state = 'queued'",
            [(state, at, i) for i in ids],
        )

    # Permission rules kept for a repo

    def add_rule(self, repo: str, rule: str, at: float, card: int | None) -> int:
        cur = self._conn.execute(
            "INSERT INTO allow_rules (repo, rule, added_at, card) VALUES (?, ?, ?, ?)",
            (repo, rule, at, card),
        )
        return int(cur.lastrowid or 0)

    def rules(self, repo: str) -> list[RuleRow]:
        """A repo's rules not removed, in the order they were saved."""
        rows = self._conn.execute(
            "SELECT * FROM allow_rules WHERE repo = ? AND removed_at IS NULL ORDER BY id",
            (repo,),
        )
        return [_rule(r) for r in rows.fetchall()]

    def rule(self, rule_id: int) -> RuleRow | None:
        """A rule not removed, by its id."""
        row = self._conn.execute(
            "SELECT * FROM allow_rules WHERE id = ? AND removed_at IS NULL", (rule_id,)
        ).fetchone()
        return _rule(row) if row else None

    def remove_rule(self, rule_id: int, at: float) -> None:
        self._conn.execute(
            "UPDATE allow_rules SET removed_at = ? WHERE id = ? AND removed_at IS NULL",
            (at, rule_id),
        )

    # Features the usher agent suggested for Usher

    def add_suggestion(
        self, at: float, title: str, pattern: str, count: float | None, again_of: int | None
    ) -> int:
        cur = self._conn.execute(
            "INSERT INTO suggestions (at, title, pattern, count, again_of) VALUES (?, ?, ?, ?, ?)",
            (at, title, pattern, count, again_of),
        )
        return int(cur.lastrowid or 0)

    def suggestions(self) -> list[SuggestionRow]:
        """Every suggestion, oldest first."""
        rows = self._conn.execute("SELECT * FROM suggestions ORDER BY id")
        return [_suggestion(r) for r in rows.fetchall()]

    def suggestion(self, suggestion_id: int) -> SuggestionRow | None:
        row = self._conn.execute(
            "SELECT * FROM suggestions WHERE id = ?", (suggestion_id,)
        ).fetchone()
        return _suggestion(row) if row else None

    def decide_suggestion(
        self, suggestion_id: int, state: str, at: float, task: str | None = None
    ) -> None:
        """What came of a suggestion still open: "started", or "turned down"."""
        self._conn.execute(
            "UPDATE suggestions SET state = ?, decided_at = ?, task = ? "
            "WHERE id = ? AND state = 'open'",
            (state, at, task, suggestion_id),
        )

    # Settings: a few values the hub keeps, as JSON

    def setting(self, key: str) -> Any:
        row = self._conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else None

    def set_setting(self, key: str, value: Any) -> None:
        if value is None:
            self._conn.execute("DELETE FROM settings WHERE key = ?", (key,))
            return
        self._conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value)),
        )

    # Events

    def log(self, project: str | None, type: str, payload: dict[str, Any], at: float) -> None:
        self._conn.execute(
            "INSERT INTO events (at, project, type, payload) VALUES (?, ?, ?, ?)",
            (at, project, type, json.dumps(payload, default=str)),
        )

    def events_of(self, type: str) -> list[EventRow]:
        """Every event of one type, oldest first."""
        rows = self._conn.execute("SELECT * FROM events WHERE type = ? ORDER BY id", (type,))
        return [
            EventRow(r["id"], r["at"], r["project"], r["type"], json.loads(r["payload"]))
            for r in rows.fetchall()
        ]

    def last_event(self, type: str) -> EventRow | None:
        """The latest event of one type, if there is one."""
        r = self._conn.execute(
            "SELECT * FROM events WHERE type = ? ORDER BY id DESC LIMIT 1", (type,)
        ).fetchone()
        if r is None:
            return None
        return EventRow(r["id"], r["at"], r["project"], r["type"], json.loads(r["payload"]))

    def events(self, project: str | None = None) -> list[EventRow]:
        if project is None:
            rows = self._conn.execute("SELECT * FROM events ORDER BY id")
        else:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE project = ? ORDER BY id", (project,)
            )
        return [
            EventRow(r["id"], r["at"], r["project"], r["type"], json.loads(r["payload"]))
            for r in rows.fetchall()
        ]


class DatabaseBusy(Exception):
    """Another hub has the database."""


def lock(path: Path, wait: float = 30.0) -> IO[bytes]:
    """Hold the database at `path` for this process alone, waiting up to
    `wait` seconds for another hub to let go of it. Two hubs on one database
    would both take up its sessions. The lock lasts while the file returned
    is open, and ends with the process however it ends; the processes it
    starts do not inherit it."""
    f = open(path.with_name(path.name + ".lock"), "a+b")  # noqa: SIM115  (kept open: it is the lock)
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except BlockingIOError:
            if time.monotonic() >= deadline:
                f.close()
                raise DatabaseBusy(f"another hub has {path} open") from None
            time.sleep(0.1)


def _queued(r: sqlite3.Row) -> QueuedRow:
    kept = json.loads(r["images"])
    images = tuple((str(m), base64.b64decode(d)) for m, d in kept)
    return QueuedRow(
        r["id"], r["project"], r["at"], r["text"], images, r["state"], r["heading"] or ""
    )


def _suggestion(r: sqlite3.Row) -> SuggestionRow:
    return SuggestionRow(
        id=r["id"],
        at=r["at"],
        title=r["title"],
        pattern=r["pattern"],
        count=r["count"],
        state=r["state"],
        decided_at=r["decided_at"],
        task=r["task"],
        again_of=r["again_of"],
    )


def _rule(r: sqlite3.Row) -> RuleRow:
    return RuleRow(r["id"], r["repo"], r["rule"], r["added_at"], r["card"])


def _project(r: sqlite3.Row) -> ProjectRow:
    return ProjectRow(
        name=r["name"],
        path=Path(r["path"]),
        model=r["model"],
        weight=r["weight"],
        session_id=r["session_id"],
        state=RunState(r["state"]),
        last_instruction=r["last_instruction"],
        last_activity_at=r["last_activity_at"],
        progress=r["progress"],
        title=r["title"],
        repo=r["repo"],
        branch=r["branch"],
        worktree=bool(r["worktree"]),
        finished_at=r["finished_at"],
        colour=r["colour"],
    )


def _chat(r: sqlite3.Row) -> ChatRow:
    return ChatRow(r["id"], r["chat"], r["at"], r["role"], r["text"], json.loads(r["payload"]))


def _timer(r: sqlite3.Row) -> TimerRow:
    return TimerRow(
        id=r["id"],
        set_at=r["set_at"],
        due_at=r["due_at"],
        text=r["text"],
        wake=bool(r["wake"]),
        every=r["every"],
        until=r["until_at"],
        state=r["state"],
        fired_at=r["fired_at"],
        fired=r["fired"],
        notice=r["notice"],
        notice_at=r["notice_at"],
    )


def _card(r: sqlite3.Row) -> CardRow:
    return CardRow(
        id=r["id"],
        project=r["project"],
        kind=Kind(r["kind"]),
        body=r["body"],
        state=CardState(r["state"]),
        answer=r["answer"],
        created_at=r["created_at"],
        skipped_at=r["skipped_at"],
        answered_at=r["answered_at"],
        snoozed_until=r["snoozed_until"],
        replies=tuple(json.loads(r["replies"])) if r["replies"] else (),
    )
