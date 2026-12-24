"""The usher agent's memory: one Markdown file it keeps itself, of what should
last beyond the conversation in view: lasting facts about the user and their
work, their preferences, ongoing threads and the decisions made in them,
people and projects. It goes with every message the agent gets, so it is kept
short: an edit of the agent's that would leave it over LIMIT characters, and
longer than it was, is refused, and the agent prunes it instead. The user
reads and edits it on its page (/usher/memory), with no limit; what they write
stands.

It lives beside the hub's database, one per database as the relays are
(`usher.db` keeps `usher.memory.md`), so a preview hub has its own. It took
the place of the standing note on 2026-12-23: a note kept then is the first
line of its preferences (`seed`)."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

LIMIT = 8000  # characters the agent may leave in it
SUFFIX = ".memory.md"
HEADINGS = ("Preferences", "People", "Projects", "Ongoing threads", "Decisions")


def path_for(db_path: Path) -> Path:
    """The memory beside a database: `usher.db` keeps `usher.memory.md`."""
    return db_path.with_suffix(SUFFIX)


def seed(note: str | None = None) -> str:
    """A new memory: a heading for each kind of thing it keeps, with the
    standing note it takes the place of, if one was kept, as its first
    preference."""
    parts = ["# Memory", ""]
    for heading in HEADINGS:
        parts += [f"## {heading}", ""]
        if heading == "Preferences" and note and note.strip():
            parts += [f"- {' '.join(note.split())}", ""]
    return "\n".join(parts)


def read(path: Path) -> str | None:
    """The memory's text, or None where there is none yet."""
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def write(path: Path, text: str) -> None:
    """Put the memory in place whole, so a reader never sees half of it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    part.write_text(text, encoding="utf-8")
    os.replace(part, path)


def version(text: str) -> str:
    """Changes when the text does: the page sends it back with an edit, so
    one made over a change of the agent's is refused, not lost."""
    return hashlib.sha1(text.encode()).hexdigest()[:12]


def tidy(text: str) -> str:
    """As kept: no trailing spaces on a line, and one newline at the end."""
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").split("\n")]
    return "\n".join(lines).strip("\n") + "\n" if any(lines) else ""


def edit(text: str, old: str, new: str) -> str:
    """`text` with the passage `old` made `new`: `old` must be found in it
    exactly once, as it is written there; empty, `new` is added at the end,
    unless the memory has it already. An empty `new` takes the passage out.
    Raises ValueError, saying why, for an edit that cannot be made."""
    if not old.strip():
        if not new.strip():
            raise ValueError("Give old and new (or memory, the whole file).")
        if new.strip() in text:
            return text
        return tidy(text.rstrip("\n") + "\n" + new.strip("\n") + "\n")
    found = text.count(old)
    if found == 0:
        raise ValueError(
            "old is not in the memory as written: copy it exactly from <memory>, as it is now."
        )
    if found > 1:
        raise ValueError(f"old is in the memory {found} times: give more of it, to name one.")
    return tidy(text.replace(old, new, 1))


def too_long(before: str, after: str) -> str | None:
    """Why the agent may not leave the memory as `after`, or None: over
    LIMIT, and longer than it was. One the user made long may still be cut."""
    if len(after) <= LIMIT or len(after) <= len(before):
        return None
    return (
        f"That leaves the memory {len(after)} characters long, over its {LIMIT}. Prune it "
        "first: take out what is done or stale, or say it in fewer words (memory, the "
        "whole file rewritten shorter)."
    )
