"""Running git: for the diff page, tasks' worktrees, and merging and pushing."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

# git never asks for a password here: with no terminal to answer it, the
# question would wait for ever. It fails instead, and says why.
NO_PROMPT = {"GIT_TERMINAL_PROMPT": "0"}


async def run(path: Path, *args: str, limit: float | None = None) -> tuple[bool, str]:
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
        env={**os.environ, **NO_PROMPT},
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


async def branch_exists(path: Path, branch: str) -> bool:
    ok, _ = await run(path, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
    return ok


async def current_branch(path: Path) -> str | None:
    ok, name = await run(path, "symbolic-ref", "--quiet", "--short", "HEAD")
    return name.strip() if ok else None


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
