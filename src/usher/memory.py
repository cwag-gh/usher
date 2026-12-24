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


def edit(text: str, old: str, new: str, under: str = "") -> str:
    """`text` with the passage `old` made `new`: `old` must be found in it
    exactly once, as it is written there; empty, `new` is added, under the
    heading `under` (add_under), or at the end with none, unless the memory
    has it already. An empty `new` takes the passage out. Raises ValueError,
    saying why, for an edit that cannot be made."""
    if not old.strip():
        if not new.strip():
            raise ValueError("Give old and new (or memory, the whole file).")
        if f"\n{new.strip()}\n" in f"\n{text}\n":  # whole lines: "likes tea" is not "likes teal"
            return text
        if under.strip():
            return add_under(text, under, new)
        return tidy(text.rstrip("\n") + "\n" + new.strip("\n") + "\n")
    found = text.count(old)
    if found == 0:
        raise ValueError(
            "old is not in the memory as written: copy it exactly from <memory>, as it is now."
        )
    if found > 1:
        raise ValueError(f"old is in the memory {found} times: give more of it, to name one.")
    return tidy(text.replace(old, new, 1))


def add_under(text: str, heading: str, lines: str) -> str:
    """`text` with `lines` added at the end of the section headed `heading`
    ("## Decisions", named without its marks, any case), which is made at
    the end if there is none: so a preference lands among the preferences,
    not after the last heading."""
    name = heading.strip().lstrip("#").strip()
    rows = text.rstrip("\n").split("\n") if text.strip() else []
    at = next(
        (
            i
            for i, r in enumerate(rows)
            if r.startswith("## ") and r[3:].strip().lower() == name.lower()
        ),
        None,
    )
    if at is None:
        rows += ["", f"## {name}", ""]
        end = len(rows)
    else:
        end = next((i for i in range(at + 1, len(rows)) if rows[i].startswith("#")), len(rows))
        while end > at + 1 and not rows[end - 1].strip():
            end -= 1  # after its last line, before the blank line that ends it
    added = lines.strip("\n").split("\n")
    if at is not None and end == at + 1:
        added = ["", *added]  # the first line of a section is set off from its heading, as seed's
    return tidy("\n".join([*rows[:end], *added, *rows[end:]]))


def taken_out(before: str, after: str, prefix: str) -> list[str]:
    """The lines starting with `prefix` that `before` has and `after` lacks:
    lines Usher writes for a decision of the user's (a feature for Usher they
    turned down, suggest.py), which the agent may not take out or change as
    it prunes; the user may, on the memory page."""
    kept = {line.strip() for line in after.splitlines()}
    return [
        line.strip()
        for line in before.splitlines()
        if line.strip().startswith(prefix) and line.strip() not in kept
    ]


def stale(seen: str | None, now: str) -> str | None:
    """Why the agent may not rewrite the memory whole, or None: it changed
    since the version the agent last saw (`seen`), so a rewrite from that
    would undo what the user wrote meanwhile."""
    if seen is None or seen == version(now):
        return None
    return (
        "The memory changed since you last saw it (the user edited it on its page). It is "
        f"now:\n<memory>\n{now.strip()}\n</memory>\nMake your change to that: a passage "
        "(old and new), or the whole file rewritten from it."
    )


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
