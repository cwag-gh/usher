"""Merging a branch and pushing it, and opening a pull request for it: the
buttons in the Changes tab. The hub runs git and gh itself, with no turn of
the project's session; only a pull request's first draft comes from a model,
in a one-off call, for you to edit before it is created.

And "push" in the bar over every page (`PushOffer`): a repo's main branch,
Usher's own master for now, pushed to its upstream when it is ahead, by the
same `merge_and_push`, but never brought up to date first."""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from usher import git
from usher.views import home_path

NETWORK_LIMIT = 120.0  # seconds a fetch, a push or a call to GitHub may take
# The bar's push: how long a look at the branch is reused, how many of the
# commits it would push its button lists, and how long it says one went.
OFFER_SECONDS = 5.0
OFFER_LISTED = 20
PUSHED_SECONDS = 60.0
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
    upstream = await _upstream(home, into)
    found = Target(branch, into, home, *upstream) if upstream else Target(branch, into, home)
    if not found.merges and found.upstream is None:
        return None
    return found


async def branch_target(checkout: Path, branch: str) -> Target | None:
    """`branch` itself, to push from `checkout` to its upstream, whether or
    not it is the branch checked out there: None if it has no upstream."""
    upstream = await _upstream(checkout, branch)
    return Target(branch, branch, checkout, *upstream) if upstream else None


async def _upstream(path: Path, branch: str) -> tuple[str, str] | None:
    """The remote `branch` tracks and the branch there, or None."""
    remote = await _config(path, f"branch.{branch}.remote")
    merge = await _config(path, f"branch.{branch}.merge")
    if remote is None or remote == "." or merge is None:  # "." is a branch of this repo
        return None
    return remote, merge.removeprefix("refs/heads/")


async def merge_and_push(t: Target, shown: Path, fast_forward: bool = True) -> str:
    """Bring `t.into` up to date with its upstream (fast-forward only), merge
    `t.branch` into it (fast-forward when it can, else a merge commit), and
    push it. Without a branch to merge, just the first and last steps. Stops
    at the first thing that goes wrong, and a merge that conflicts is undone.
    Says what was done.

    Without `fast_forward`, `t.into` is not brought up to date: if its
    upstream has commits it lacks, behind or parted, nothing is pushed (or
    merged), and the error says so. The bar's push is this way: a click on
    "push" sends the branch as it is, and never moves it or the files of
    the checkout it is checked out in."""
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
    synced = await _sync(t, fast_forward)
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
    return f"{done} Pushed {commit_count(ahead)} to {t.upstream}.".strip()


async def _sync(t: Target, fast_forward: bool = True) -> str:
    """Fetch, then fast-forward `t.into` to its upstream, as a pull would but
    never with a merge or a rebase of its own; or, without `fast_forward`,
    stop if it is behind."""
    if t.upstream is None:
        return ""
    ok, out = await git.run(t.checkout, "fetch", t.remote or "", limit=NETWORK_LIMIT)
    if not ok:
        nothing = "merged or pushed" if t.merges else "pushed"
        raise PushError(f"Could not fetch from {t.remote}, so nothing was {nothing}: {out.strip()}")
    behind = await _count(t.checkout, f"{t.into}..{t.upstream}")
    if not behind:
        return ""
    if not fast_forward:
        ahead = await _count(t.checkout, f"{t.upstream}..{t.into}")
        nothing = "merged or pushed" if t.merges else "pushed"
        if ahead:
            raise PushError(
                f"{t.into} and {t.upstream} have each moved on: {t.into} has {commit_count(ahead)}"
                f" that {t.upstream} lacks, and {t.upstream} has {commit_count(behind)} that"
                f" {t.into} lacks. Nothing was {nothing}. Merge {t.upstream} into {t.into}"
                " first, then push."
            )
        raise PushError(
            f"{t.into} is {commit_count(behind)} behind {t.upstream}, with nothing of its own"
            f" to push. Nothing was {nothing}."
        )
    ok, out = await git.run(t.checkout, "merge", "--ff-only", t.upstream)
    if not ok:
        raise PushError(
            f"{t.into} and {t.upstream} have each moved on, so {t.into} cannot simply be"
            f" brought up to date. Nothing was merged or pushed. {out.strip()}"
        )
    return f"Brought {t.into} up to date with {t.upstream} ({commit_count(behind)})."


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


@dataclass(frozen=True)
class Standing:
    """How a branch stands against its upstream as last fetched, read with
    no fetch: the commits it would push, the newest `OFFER_LISTED` of them
    each its hash and subject, how many its upstream has that it lacks, and
    the commit each is at."""

    target: Target
    url: str  # where the remote is, with no password in it
    ahead: int
    behind: int
    commits: tuple[tuple[str, str], ...]
    heads: tuple[str | None, str | None]

    @property
    def parted(self) -> bool:
        """Each has commits the other lacks: no push until they are merged."""
        return self.ahead > 0 and self.behind > 0


async def standing(t: Target) -> Standing:
    """How `t.into` stands against its upstream, as of the last fetch."""
    upstream = t.upstream or t.into
    _, counts = await git.run(
        t.checkout, "rev-list", "--left-right", "--count", f"{t.into}...{upstream}"
    )
    numbers = [int(n) for n in counts.split() if n.isdigit()]
    ahead, behind = (numbers[0], numbers[1]) if len(numbers) == 2 else (0, 0)
    _, out = await git.run(
        t.checkout, "log", f"-n{OFFER_LISTED}", "--format=%H %s", f"{upstream}..{t.into}"
    )
    commits = tuple(
        (sha, subject) for sha, _, subject in (line.partition(" ") for line in out.splitlines())
    )
    ok, url = await git.run(t.checkout, "remote", "get-url", t.remote or "")
    heads = (await _rev(t.checkout, t.into), await _rev(t.checkout, upstream))
    return Standing(t, _shown_url(url.strip()) if ok else "", ahead, behind, commits, heads)


def _shown_url(url: str) -> str:
    """A remote's address to show on a page: a password or token written
    into it (https://user:token@host/...) left out."""
    if "://" not in url:
        return url  # git@github.com:owner/repo.git, or a path
    parts = urlsplit(url)
    host = parts.netloc.rpartition("@")[2]
    return urlunsplit(parts._replace(netloc=host))


@dataclass(frozen=True)
class Outcome:
    """What the bar's latest push said, when, and where the branch and its
    upstream were once it was done."""

    ok: bool
    said: str
    at: float
    heads: tuple[str | None, str | None]


@dataclass
class PushOffer:
    """The bar's push of a repo's main branch: `branch` of the repo at
    `checkout`, `name`'s (Usher's own master for now; another repo's would
    be another offer). How it stands is looked at once every few seconds,
    and never fetched for, which the push does. The push is `merge_and_push`
    without its fast-forward: a branch behind its upstream is not pushed."""

    name: str
    checkout: Path
    branch: str = "master"
    clock: Callable[[], float] = time.monotonic
    pushing: bool = False
    outcome: Outcome | None = None
    _seen: tuple[float, Standing | None] | None = field(default=None, repr=False)
    _refs: str | None = field(default=None, repr=False)  # as `_seen` was read from

    async def look(self) -> Standing | None:
        """How the branch stands, or None if it has no upstream. Read again
        (seven runs of git) only once the branch, its upstream or a commit
        fetched has moved, which one run says."""
        now = self.clock()
        if self._seen is not None and now - self._seen[0] < OFFER_SECONDS:
            return self._seen[1]
        fields = "--format=%(refname) %(objectname) %(upstream)"
        ok, refs = await git.run(
            self.checkout, "for-each-ref", fields, f"refs/heads/{self.branch}", "refs/remotes"
        )
        if self._seen is not None and ok and refs == self._refs:
            found = self._seen[1]
        else:
            t = await branch_target(self.checkout, self.branch)
            found = await standing(t) if t is not None else None
        self._seen, self._refs = (now, found), refs if ok else None
        return found

    def known(self) -> Standing | None:
        """What `look` found last, with no git: for the usher agent's state."""
        return self._seen[1] if self._seen is not None else None

    async def push(self) -> Outcome | None:
        """Push the branch, and keep what was said; None, doing nothing, if
        a push is already under way."""
        if self.pushing:
            return None
        self.pushing = True
        try:
            t = await branch_target(self.checkout, self.branch)
            if t is None:
                ok, said = False, f"{self.branch} has no upstream, so there is nowhere to push it."
            else:
                try:
                    ok, said = True, await merge_and_push(t, self.checkout, fast_forward=False)
                except PushError as e:
                    ok, said = False, str(e)
            self._seen = None  # the fetch and the push have moved what it saw
            after = await self.look()
        finally:
            self.pushing = False
        heads = after.heads if after is not None else (None, None)
        self.outcome = Outcome(ok, said, self.clock(), heads)
        return self.outcome

    def failed(self, now: Standing | None) -> str | None:
        """Why the latest push did not go, while neither the branch nor its
        upstream has moved since: the next look after either moves, or the
        next push, puts it away."""
        o = self.outcome
        if o is None or o.ok:
            return None
        heads = now.heads if now is not None else (None, None)
        return o.said if heads == o.heads else None

    def pushed(self) -> str | None:
        """What the latest push did, for a minute after it went."""
        o = self.outcome
        if o is None or not o.ok or self.clock() - o.at >= PUSHED_SECONDS:
            return None
        return o.said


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


def commit_count(n: int) -> str:
    """ "1 commit", "3 commits"."""
    return f"{n} commit{'' if n == 1 else 's'}"
