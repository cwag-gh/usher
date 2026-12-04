"""Usher's backlog, `BACKLOG.md` in the main checkout of Usher's own repo:
what the usher agent reads of it, and the entries it files there.

An entry goes under "Needs a decision", which is not ordered, since the user
sets the order (`BACKLOG.md` says so at its top). Each is a commit of its own
on the branch the main checkout has out, `master`, so that no session has to
pick it up, and it reaches every task that merges `master` in.
"""

from __future__ import annotations

import re
from pathlib import Path

from usher import git
from usher.hub import HubError

FILE = "BACKLOG.md"
FILED_UNDER = "## Needs a decision"
DONE = "## Done"
TITLE = re.compile(r"^- \*\*(.+?)\*\*")


def outline(text: str) -> str:
    """The backlog as the usher agent reads it: all of it up to "Done", and
    of "Done" only the entries' titles, which are most of the file."""
    head, sep, done = text.partition(f"\n{DONE}\n")
    if not sep:
        return text
    titles = [m.group(1) for m in map(TITLE.match, done.splitlines()) if m]
    listed = "\n".join(f"- {t}" for t in titles)
    return f"{head.rstrip()}\n\n{DONE} (titles only)\n\n{listed}\n"


def _one_line(text: str) -> str:
    return " ".join(text.split())


def entry(title: str, said: str, note: str, day: str) -> str:
    """An entry as the backlog writes them: a bold title, then where it came
    from, the user's words quoted with the date, then what it would take."""
    title = _one_line(title).rstrip(".")
    if not title:
        raise HubError("An entry needs a title.")
    said = _one_line(said)
    if not said:
        raise HubError("An entry quotes what the user said.")
    line = f'- **{title}.** The user, {day}, in the usher agent\'s chat: "{said}"'
    note = _one_line(note)
    return f"{line} {note}" if note else line


def insert(text: str, line: str) -> str:
    """`text` with `line` as the last entry under "Needs a decision"."""
    lines = text.split("\n")
    start = next((i for i, s in enumerate(lines) if s.strip() == FILED_UNDER), None)
    if start is None:
        raise HubError(f'{FILE} has no "{FILED_UNDER.removeprefix("## ")}" section to file it in.')
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    at = end
    while at > start + 1 and not lines[at - 1].strip():
        at -= 1
    added = [line] if lines[at - 1].startswith("- ") else ["", line]  # a list, not the intro
    if at == end:  # the file or the section ends right after it
        added.append("")
    lines[at:at] = added
    return "\n".join(lines)


async def main_checkout(repo: Path | None) -> Path:
    """The main checkout of Usher's own repo, from any checkout of it."""
    found = await git.main_checkout(repo) if repo is not None else None
    if found is None or not (found / FILE).is_file():
        raise HubError(f"This hub does not know where Usher's own repo, and its {FILE}, are.")
    return found


async def read(repo: Path | None) -> str:
    main = await main_checkout(repo)
    return outline((main / FILE).read_text())


async def file(repo: Path | None, title: str, said: str, note: str, day: str) -> str:
    """File an entry, committed at once: refused while the backlog has changes
    not committed yet (Usher's own session, editing it), so that this commit
    holds only the entry. Returns where it was committed: "master abc1234"."""
    main = await main_checkout(repo)
    line = entry(title, said, note, day)
    branch = await git.current_branch(main)
    if branch is None:
        raise HubError("Usher's main checkout has no branch checked out, so nothing was filed.")
    ok, status = await git.run(main, "status", "--porcelain", "--", FILE)
    if not ok or status.strip():
        raise HubError(
            f"{FILE} has changes not committed yet in Usher's main checkout (its own "
            "session is editing it), so nothing was filed. Try again once they are."
        )
    path = main / FILE
    before = path.read_text()
    path.write_text(insert(before, line))
    message = f"Backlog: {_one_line(title).rstrip('.')}\n\nFiled by the usher agent, from its chat."
    ok, out = await git.run(main, "commit", "-q", "--only", "-m", message, "--", FILE)
    if not ok:
        path.write_text(before)
        raise HubError(f"git could not commit it, so nothing was filed: {out.strip()}")
    _, sha = await git.run(main, "rev-parse", "--short", "HEAD")
    return f"{branch} {sha.strip()}"
