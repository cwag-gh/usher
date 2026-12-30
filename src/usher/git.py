"""Running git: for the diff page, tasks' worktrees, and merging and pushing."""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import quote

# git never asks for a password here: with no terminal to answer it, the
# question would wait for ever. It fails instead, and says why.
NO_PROMPT = {"GIT_TERMINAL_PROMPT": "0"}


async def run(
    path: Path, *args: str, limit: float | None = None, env: Mapping[str, str] | None = None
) -> tuple[bool, str]:
    """Run git in `path`: whether it succeeded, and its output (or its error).
    With `limit`, as for a fetch or a push, it is stopped after that many
    seconds and counts as failed."""
    proc = await asyncio.create_subprocess_exec(
        "git",
        "-C",
        str(path),
        "--no-pager",
        *args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={**os.environ, **NO_PROMPT, **(env or {})},
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), limit)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return False, f"git {args[0]} took longer than {limit:g} seconds, so it was stopped."
    ok = proc.returncode == 0
    return ok, (out if ok else err).decode(errors="replace")


async def main_checkout(path: Path) -> Path | None:
    """The repo's main checkout, for a path in it or in any of its worktrees."""
    ok, common = await run(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not ok:
        return None
    git_dir = Path(common.strip())
    return git_dir.parent if git_dir.name == ".git" else git_dir


async def worktrees(path: Path) -> list[Path]:
    """Every checkout of the repo at `path`: its main checkout and its
    worktrees, as the absolute paths git keeps."""
    ok, listing = await run(path, "worktree", "list", "--porcelain")
    if not ok:
        return []
    return [
        Path(line.removeprefix("worktree "))
        for line in listing.splitlines()
        if line.startswith("worktree ")
    ]


# Untracked files kept in a snapshot: as many as this, and none larger, so a
# folder nobody ignored is not copied into the repo with each message.
SNAPSHOT_FILES = 2_000
SNAPSHOT_FILE_BYTES = 5_000_000
SNAPSHOT_LIMIT = 20.0  # seconds for any one step of it


async def snapshot(path: Path) -> tuple[str | None, int]:
    """The checkout at `path` as it stands, changes not committed and files
    not tracked included, as a tree in the repo: its id, or None if git could
    not make it; and how many untracked files it leaves out. It is made in an
    index of its own, so the branch, the index and the files stay as they are."""
    ok, places = await run(
        path, "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-path", "index"
    )
    if not ok:
        return None, 0
    top, index = (Path(line) for line in places.splitlines()[:2])
    ok, names = await run(top, "ls-files", "--others", "--exclude-standard", "-z")
    if not ok:
        return None, 0
    found = [n for n in names.split("\0") if n]

    def small(name: str) -> bool:
        try:  # a folder ("x/") is another repo's checkout
            return not name.endswith("/") and (top / name).lstat().st_size <= SNAPSHOT_FILE_BYTES
        except OSError:
            return False

    kept = [n for n in found[:SNAPSHOT_FILES] if small(n)]
    with tempfile.TemporaryDirectory(prefix="usher-snapshot-") as folder:
        own = Path(folder) / "index"
        if index.exists():
            shutil.copyfile(index, own)
        env = {"GIT_INDEX_FILE": str(own), "GIT_LITERAL_PATHSPECS": "1"}
        ok, _ = await run(top, "add", "--update", limit=SNAPSHOT_LIMIT, env=env)
        if ok and kept:
            listed = Path(folder) / "untracked"
            listed.write_bytes("\0".join(kept).encode(errors="surrogateescape"))
            named = f"--pathspec-from-file={listed}"
            ok, _ = await run(
                top, "add", named, "--pathspec-file-nul", limit=SNAPSHOT_LIMIT, env=env
            )
        tree = ""
        if ok:
            ok, tree = await run(top, "write-tree", limit=SNAPSHOT_LIMIT, env=env)
    return (tree.strip() if ok else None), len(found) - len(kept)


def last_message_ref(project: str) -> str:
    """Where a project's snapshot from your last message is kept. It names a
    tree, not a commit, so no log or list of branches shows it."""
    return f"refs/usher/last-message/{quote(project, safe='')}"


async def keep_snapshot(path: Path, project: str) -> bool:
    tree, _ = await snapshot(path)
    return tree is not None and (await run(path, "update-ref", last_message_ref(project), tree))[0]


async def kept_snapshot(path: Path, project: str) -> str | None:
    """The tree kept for a project, if there is one."""
    ok, tree = await run(path, "rev-parse", "--verify", "--quiet", last_message_ref(project))
    return tree.strip() if ok else None


async def drop_snapshot(path: Path, project: str) -> None:
    await run(path, "update-ref", "-d", last_message_ref(project))


async def branch_exists(path: Path, branch: str) -> bool:
    ok, _ = await run(path, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
    return ok


async def current_branch(path: Path) -> str | None:
    ok, name = await run(path, "symbolic-ref", "--quiet", "--short", "HEAD")
    return name.strip() if ok else None


def checked_out(path: Path) -> str | None:
    """What the checkout at `path` has checked out, to say "on" it: its
    branch's name, "<commit> (detached)", or None where git keeps no HEAD
    there. Read from the HEAD file, with no git process, since the overview
    asks it for each repo every two seconds."""
    dot = path / ".git"
    try:
        git_dir = dot
        if dot.is_file():  # a worktree's or a submodule's: "gitdir: <its git dir>"
            text = dot.read_text(errors="replace").strip()
            if not text.startswith("gitdir:"):
                return None
            git_dir = path / text.removeprefix("gitdir:").strip()  # an absolute one stays
        head = (git_dir / "HEAD").read_text(errors="replace").strip()
    except OSError:
        return None
    if head.startswith("ref: "):
        branch = head.removeprefix("ref: ").removeprefix("refs/heads/")
        return None if branch == ".invalid" else branch  # a reftable repo's HEAD says no more
    if len(head) >= 40 and all(c in "0123456789abcdef" for c in head):
        return f"{head[:7]} (detached)"
    return None


async def is_clean(path: Path) -> bool:
    """No changes, staged or not, and no untracked files."""
    ok, status = await run(path, "status", "--porcelain")
    return ok and not status.strip()


async def merged_into(path: Path, branch: str, candidates: list[str]) -> str | None:
    """The first of `candidates` that has every commit of `branch`, or None."""
    for target in candidates:
        if target != branch and (await run(path, "merge-base", "--is-ancestor", branch, target))[0]:
            return target
    return None
