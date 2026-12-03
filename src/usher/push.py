"""Merging a branch and pushing it, and opening a pull request for it: the
buttons in the Changes tab. The hub runs git and gh itself, with no turn of
the project's session; only a pull request's first draft comes from a model,
in a one-off call, for you to edit before it is created."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from usher import git
from usher.views import home_path

NETWORK_LIMIT = 120.0  # seconds a fetch, a push or a call to GitHub may take
GH = "gh"
# What the drafter reads: the diff up to this many characters, and the latest
# of your messages to the session, each cut to a length.
DRAFT_DIFF_LIMIT = 60_000
DRAFT_MESSAGES = 10
DRAFT_MESSAGE_LIMIT = 2000
DRAFT_SYSTEM = (
    "You write the pull request for a branch of software work, from its commits, "
    "its diff and the messages its author sent the agent that did the work. "
    "Reply with the title on the first line (under 70 characters, no full stop), "
    "then a blank line, then the description in GitHub Markdown: what changed and "
    "why, then how it was checked, if the commits or messages say. Plain and short: "
    "no headings for a small change, nothing the material does not support, and "
    "nothing about how the pull request was written."
)


class PushError(Exception):
    """Why a merge, a push or a pull request stopped, to show beside its button."""


@dataclass(frozen=True)
class Target:
    """Where the work on `branch` goes: into `into`, which is checked out at
    `checkout`, and from there to `remote`'s `remote_branch` when `into` has
    an upstream. With `branch` the same as `into`, there is nothing to merge,
    only `into` to bring up to date and push."""

    branch: str
    into: str
    checkout: Path
    remote: str | None = None
    remote_branch: str | None = None

    @property
    def merges(self) -> bool:
        return self.branch != self.into

    @property
    def upstream(self) -> str | None:
        """`into`'s upstream, such as `origin/main`."""
        if self.remote is None or self.remote_branch is None:
            return None
        return f"{self.remote}/{self.remote_branch}"


@dataclass(frozen=True)
class PullRequest:
    number: int
    title: str
    url: str
    state: str  # OPEN, CLOSED or MERGED, as GitHub says
    head: str = ""  # the sha of its branch's last commit, as GitHub has it


@dataclass(frozen=True)
class Draft:
    """A pull request's title and description, drafted or as you edited them."""

    title: str
    body: str


async def target(shown: Path, home: Path) -> Target | None:
    """Where the branch checked out at `shown` goes: into the branch checked
    out at `home`, the checkout the work came from (for a task, the one it was
    started from). None if either is not on a branch, or if they are on the
    same branch and it has no upstream to push to."""
    branch = await git.current_branch(shown)
    into = await git.current_branch(home)
    if branch is None or into is None:
        return None
    remote = await _config(home, f"branch.{into}.remote")
    merge = await _config(home, f"branch.{into}.merge")
    if remote is None or remote == "." or merge is None:  # "." is a branch of this repo
        found = Target(branch, into, home)
    else:
        found = Target(branch, into, home, remote, merge.removeprefix("refs/heads/"))
    if not found.merges and found.upstream is None:
        return None
    return found


async def merge_and_push(t: Target, shown: Path) -> str:
    """Bring `t.into` up to date with its upstream (fast-forward only), merge
    `t.branch` into it (fast-forward when it can, else a merge commit), and
    push it. Without a branch to merge, just the first and last steps. Stops
    at the first thing that goes wrong, and a merge that conflicts is undone.
    Says what was done."""
    if t.merges:
        if not await git.is_clean(shown):
            raise PushError(f"{t.branch} has changes that are not committed. Commit them first.")
        # Undoing a merge that conflicts would take staged changes with it.
        # Edits not staged may stay, as a notes file kept uncommitted in a
        # main checkout does: git refuses a merge that would overwrite one,
        # and undoing a merge keeps them.
        ok, _ = await git.run(t.checkout, "diff", "--cached", "--quiet")
        if not ok:
            where = home_path(t.checkout)
            raise PushError(f"{where} has changes staged to commit, so nothing was merged.")
    synced = await _sync(t)
    merged = await _merge(t) if t.merges else ""
    done = " ".join(s for s in (synced, merged) if s)
    if t.upstream is None:
        return f"{done} {t.into} has no upstream, so nothing was pushed.".strip()
    ahead = await _count(t.checkout, f"{t.upstream}..{t.into}")
    if not ahead:
        return f"{done} Nothing to push: {t.upstream} has all of {t.into}.".strip()
    ok, out = await git.run(
        t.checkout, "push", t.remote or "", f"{t.into}:{t.remote_branch}", limit=NETWORK_LIMIT
    )
    if not ok:
        raise PushError(f"{done} The push to {t.remote} failed: {out.strip()}".strip())
    return f"{done} Pushed {_commits(ahead)} to {t.upstream}.".strip()


async def _sync(t: Target) -> str:
    """Fetch, then fast-forward `t.into` to its upstream, as a pull would but
    never with a merge or a rebase of its own."""
    if t.upstream is None:
        return ""
    ok, out = await git.run(t.checkout, "fetch", t.remote or "", limit=NETWORK_LIMIT)
    if not ok:
        raise PushError(f"Could not fetch from {t.remote}, so nothing was merged: {out.strip()}")
    behind = await _count(t.checkout, f"{t.into}..{t.upstream}")
    if not behind:
        return ""
    ok, out = await git.run(t.checkout, "merge", "--ff-only", t.upstream)
    if not ok:
        raise PushError(
            f"{t.into} and {t.upstream} have each moved on, so {t.into} cannot simply be"
            f" brought up to date. Nothing was merged or pushed. {out.strip()}"
        )
    return f"Brought {t.into} up to date with {t.upstream} ({_commits(behind)})."


async def _merge(t: Target) -> str:
    before = await _rev(t.checkout, "HEAD")
    ok, out = await git.run(
        t.checkout, "merge", "--ff", "--no-edit", "-m", f"Merge {t.branch} into {t.into}", t.branch
    )
    if not ok:
        _, conflicted = await git.run(t.checkout, "diff", "--name-only", "--diff-filter=U")
        await git.run(t.checkout, "merge", "--abort")
        files = ", ".join(conflicted.split())
        if files:
            raise PushError(
                f"Merging {t.branch} into {t.into} conflicts in {files}, so it was undone. Ask"
                f" the session to merge {t.into} into {t.branch} and settle them, then try again."
            )
        raise PushError(f"Could not merge {t.branch} into {t.into}: {out.strip()}")
    after = await _rev(t.checkout, "HEAD")
    if after == before:
        return f"{t.branch} was already in {t.into}."
    if after == await _rev(t.checkout, t.branch):
        return f"Merged {t.branch} into {t.into} (a fast-forward)."
    return f"Merged {t.branch} into {t.into} with a merge commit."


async def find_pr(shown: Path, branch: str) -> PullRequest | None:
    """The pull request GitHub has for `branch`, open or not, or None."""
    fields = "number,title,url,state,headRefOid"
    ok, out = await gh(shown, "pr", "view", branch, "--json", fields)
    if not ok:
        if "no pull requests found" in out:
            return None
        raise PushError(out.strip())
    try:
        data = json.loads(out)
        number, title, url = int(data["number"]), str(data["title"]), str(data["url"])
        return PullRequest(number, title, url, str(data["state"]), str(data.get("headRefOid", "")))
    except (ValueError, KeyError, TypeError) as e:
        raise PushError(f"gh said something unexpected: {out.strip()[:200]}") from e


async def merged_upstream(shown: Path, home: Path) -> str | None:
    """Where the branch checked out at `shown` was merged, when it is not in
    any local branch: in the upstream of the branch at `home` once fetched,
    as when GitHub merged its pull request with a merge commit; or by a pull
    request GitHub merged whose last commit is the branch's here or comes
    after it, as a squash merge leaves it. So every commit the branch has
    here is on GitHub's main. None if neither, and never an error: with no
    remote, no network or no `gh`, it is simply not known to be merged."""
    t = await target(shown, home)
    if t is None or not t.merges or t.upstream is None:
        return None
    ok, _ = await git.run(home, "fetch", t.remote or "", limit=NETWORK_LIMIT)
    if ok and await git.merged_into(home, t.branch, [t.upstream]):
        return t.upstream
    try:
        pr = await find_pr(shown, t.branch)
    except PushError:
        return None
    if pr is None or pr.state != "MERGED" or not pr.head:
        return None
    head = await _rev(shown, t.branch)
    contained = (
        head == pr.head
        or (await git.run(shown, "merge-base", "--is-ancestor", t.branch, pr.head))[0]
    )
    return f"pull request #{pr.number}" if contained else None


async def push_branch(t: Target, shown: Path) -> str:
    """Push `t.branch` to `t.remote`, as for an open pull request's new commits."""
    if t.remote is None:
        raise PushError(f"{t.into} has no upstream, so there is no remote to push {t.branch} to.")
    if not await git.is_clean(shown):
        raise PushError(f"{t.branch} has changes that are not committed. Commit them first.")
    ok, out = await git.run(
        shown, "push", "--set-upstream", t.remote, t.branch, limit=NETWORK_LIMIT
    )
    if not ok:
        raise PushError(f"Could not push {t.branch} to {t.remote}: {out.strip()}")
    return f"Pushed {t.branch} to {t.remote}."


async def create_pr(t: Target, shown: Path, draft: Draft) -> PullRequest:
    """Push `t.branch` and open a pull request for it into `t.remote_branch`."""
    if not draft.title.strip():
        raise PushError("Give the pull request a title.")
    await push_branch(t, shown)
    ok, out = await gh(
        shown,
        "pr",
        "create",
        "--base",
        t.remote_branch or "",
        "--head",
        t.branch,
        "--title",
        draft.title.strip(),
        "--body-file",
        "-",
        given=draft.body.strip(),
    )
    if not ok:
        raise PushError(f"Pushed {t.branch}, but the pull request was not created: {out.strip()}")
    made = await find_pr(shown, t.branch)
    if made is None:  # created a moment ago, but not found yet: its address will do
        url = out.strip().splitlines()[-1] if out.strip() else ""
        return PullRequest(0, draft.title.strip(), url, "OPEN")
    return made


async def ahead(t: Target, shown: Path) -> int:
    """How many commits `t.branch` has that `t.into` (or its upstream) lacks:
    with none, there is nothing for a pull request."""
    return await _count(shown, f"{t.upstream or t.into}..{t.branch}")


async def draft_request(t: Target, shown: Path, asked: Sequence[str]) -> str:
    """What the drafter reads: the branch's commits, its diff, and your latest
    messages to the session that did the work."""
    base = t.upstream or t.into
    _, log = await git.run(shown, "log", "--reverse", "--format=%s%n%n%b", f"{base}..{t.branch}")
    _, stat = await git.run(shown, "diff", "--stat", f"{base}...{t.branch}")
    _, diff = await git.run(shown, "diff", f"{base}...{t.branch}")
    if len(diff) > DRAFT_DIFF_LIMIT:
        diff = diff[:DRAFT_DIFF_LIMIT] + "\n[the rest of the diff is left out]\n"
    messages = "\n\n".join(
        f"{i}. {m[:DRAFT_MESSAGE_LIMIT]}" for i, m in enumerate(asked[-DRAFT_MESSAGES:], 1)
    )
    return (
        f"The branch {t.branch}, to be merged into {t.remote_branch or t.into}.\n\n"
        f"Its commits, oldest first:\n\n{log.strip()}\n\n"
        f"The files it changes:\n\n{stat.strip()}\n\n"
        f"The author's latest messages to the agent, oldest first (some may be about "
        f"other work):\n\n{messages or '(none)'}\n\n"
        f"The diff:\n\n{diff}"
    )


def parse_draft(answer: str) -> Draft:
    """A drafter's answer as a title and a description: its first line, without
    a "Title:" label, a heading's # or quotes, and the rest."""
    lines = answer.strip().splitlines()
    first = lines[0] if lines else ""
    title = first.strip().lstrip("#").strip().removeprefix("Title:").strip().strip("\"'“”*")
    body = "\n".join(lines[1:]).strip()
    return Draft(title, body)


async def gh(path: Path, *args: str, given: str | None = None) -> tuple[bool, str]:
    """Run GitHub's CLI in `path`, with `given` on its input: whether it
    succeeded, and its output (or its error). It never asks a question."""
    env = {**os.environ, **git.NO_PROMPT, "GH_PROMPT_DISABLED": "1", "NO_COLOR": "1"}
    try:
        proc = await asyncio.create_subprocess_exec(
            GH,
            *args,
            cwd=path,
            stdin=asyncio.subprocess.DEVNULL if given is None else asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
    except FileNotFoundError:
        return False, "GitHub's gh is not installed: brew install gh, then gh auth login."
    data = given.encode() if given is not None else None
    try:
        out, err = await asyncio.wait_for(proc.communicate(data), NETWORK_LIMIT)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return False, f"gh {' '.join(args[:2])} took longer than {NETWORK_LIMIT:g} seconds."
    ok = proc.returncode == 0
    return ok, (out if ok else err).decode(errors="replace")


async def _config(path: Path, key: str) -> str | None:
    ok, value = await git.run(path, "config", "--get", key)
    return (value.strip() or None) if ok else None


async def _rev(path: Path, name: str) -> str | None:
    ok, sha = await git.run(path, "rev-parse", "--verify", "--quiet", name)
    return sha.strip() if ok else None


async def _count(path: Path, span: str) -> int:
    ok, n = await git.run(path, "rev-list", "--count", span)
    return int(n.strip()) if ok and n.strip().isdigit() else 0


def _commits(n: int) -> str:
    return f"{n} commit{'' if n == 1 else 's'}"
