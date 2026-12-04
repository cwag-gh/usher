"""Updating the hub from its bar: what was merged since it started, and the
button that takes it up.

The hub runs under the supervisor (supervisor.py), which tells it, in its
environment, its own pid and the branch an update moves to. "update" waits
until nothing is in the middle of anything (the usher agent answering, a
merge being checked, a message being handed over), then asks the supervisor,
which swaps in a new hub on the same port. A hub started without the
supervisor, such as a preview hub, offers no update.
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from usher import git
from usher.supervisor import BRANCH_ENV, FAILED_ENV, NOTE_ENV, SUPERVISOR_ENV, UPDATE_SIGNAL

log = logging.getLogger("usher.update")

# Where the hub's code is checked out: src/usher/update.py is three up.
CHECKOUT = Path(__file__).resolve().parents[2]
NEW_LIMIT = 20  # new commits listed in the button's tooltip
CACHE_SECONDS = 5.0  # how long a look at the branch is reused
QUIET_LIMIT = 120.0  # seconds "update" waits for a quiet moment before going anyway
QUIET_STEP = 0.5
# Files the running hub never reads: commits that change only these offer no update.
UNREAD = ("BACKLOG.md",)


def commit_of(checkout: Path) -> str | None:
    """The commit `checkout` is at, or None if it is not a git checkout."""
    try:
        done = subprocess.run(
            ["git", "-C", str(checkout), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0:
        return None
    return done.stdout.strip() or None


@dataclass
class Updates:
    """The running hub's commit, what is new on its branch, and the update."""

    commit: str | None
    checkout: Path = CHECKOUT
    supervisor: int | None = None  # its pid: None when the hub runs without one
    branch: str = "master"
    note: str | None = None  # why the last update did not take
    failed: str | None = None  # and the commit it did not take, if it got that far
    requested: bool = False
    clock: Callable[[], float] = time.monotonic
    _seen: tuple[float, list[tuple[str, str]]] | None = field(default=None, repr=False)
    _task: asyncio.Task[None] | None = field(default=None, repr=False)

    @classmethod
    def from_env(cls) -> Updates:
        """What the supervisor told this hub, taken out of the environment so
        that nothing the hub starts inherits it: not relays or sessions, nor a
        preview hub a session starts, which would then update this one. A
        supervisor that is not this hub's parent is no supervisor of its."""
        names = (SUPERVISOR_ENV, BRANCH_ENV, NOTE_ENV, FAILED_ENV)
        pid, branch, note, failed = (os.environ.pop(name, "") for name in names)
        return cls(
            commit=commit_of(CHECKOUT),
            supervisor=int(pid) if pid.isdigit() and int(pid) == os.getppid() else None,
            branch=branch or "master",
            note=note or None,
            failed=failed or None,
        )

    @property
    def offered(self) -> bool:
        """Whether this hub can be updated from its bar."""
        return self.supervisor is not None and self.commit is not None

    async def new(self) -> list[tuple[str, str]]:
        """The commits on the branch that the running hub lacks, newest
        first, each its hash and subject; looked at once every few seconds."""
        if not self.offered:
            return []
        now = self.clock()
        if self._seen is not None and now - self._seen[0] < CACHE_SECONDS:
            return self._seen[1]
        ok, out = await git.run(self.checkout, "log", "--format=%H %s", f"HEAD..{self.branch}")
        found = [
            (sha, subject) for sha, _, subject in (line.partition(" ") for line in out.splitlines())
        ]
        if ok and found:
            # Nothing to take up if they change only what the hub never reads,
            # such as an entry the usher agent filed in the backlog.
            exclude = [f":(exclude){name}" for name in UNREAD]
            same, _ = await git.run(
                self.checkout, "diff", "--quiet", "HEAD", self.branch, "--", ".", *exclude
            )
            found = [] if same else found
        self._seen = (now, found if ok else [])
        return self._seen[1]

    def known_new(self) -> list[tuple[str, str]]:
        """What `new` found when the bar last asked, with no git: for the
        usher agent's state, written where it cannot wait on git."""
        return self._seen[1] if self._seen is not None else []

    def request(self, quiet: Callable[[], bool]) -> None:
        """Update once `quiet()` says nothing is in the middle of anything,
        or after QUIET_LIMIT seconds whatever it says."""
        if not self.offered or self.requested:
            return
        self.requested = True
        self._task = asyncio.create_task(self._when_quiet(quiet), name="update")

    async def _when_quiet(self, quiet: Callable[[], bool]) -> None:
        deadline = self.clock() + QUIET_LIMIT
        # Polled: being quiet is many things at once, with no event for it.
        while not quiet() and self.clock() < deadline:  # noqa: ASYNC110
            await asyncio.sleep(QUIET_STEP)
        assert self.supervisor is not None
        log.info("asking the supervisor (pid %d) to update the hub", self.supervisor)
        try:
            if os.getppid() != self.supervisor:  # gone, and its pid perhaps another's
                raise ProcessLookupError("it is no longer this hub's parent")
            os.kill(self.supervisor, UPDATE_SIGNAL)
        except OSError as e:
            log.error("could not reach the supervisor: %s", e)
            self.requested = False
            self.note = f"Could not reach the supervisor to update: {e}"
