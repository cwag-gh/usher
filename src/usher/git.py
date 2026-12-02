"""Running git: for the diff page, and for tasks' worktrees."""

from __future__ import annotations

import asyncio
from pathlib import Path


async def run(path: Path, *args: str) -> tuple[bool, str]:
    """Run git in `path`: whether it succeeded, and its output (or its error)."""
    proc = await asyncio.create_subprocess_exec(
        "git",
        "-C",
        str(path),
        "--no-pager",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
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
