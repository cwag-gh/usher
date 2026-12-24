"""Which Claude Code runs Usher's sessions: the newer of two.

The SDK bundles a `claude` of its own and, given no `cli_path`, always runs
it, so updating Claude Code in a terminal never reached Usher: on 2026-12-23
its sessions stayed on Opus 5.5 while the terminal's ran Opus 5.6, since a
model alias is resolved by the CLI (docs/sdk-notes.md, Step 2 notes 21 and
24). So the hub compares the installed `claude` on PATH with the bundled one
as it starts, and gives the newer to the SDK as `cli_path`, for every
session's relay, title, one-off call and the usher agent alike; the
installed one when both are the same. It logs which, and the bar warns
(`Watch`) when the installed one becomes newer than the one chosen, or the
installed one does not run, so that a restart takes it up.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import claude_agent_sdk

log = logging.getLogger("usher.cli")

VERSION_LIMIT = 10.0  # seconds `claude --version` has to answer
_VERSION = re.compile(r"(\d{1,9})\.(\d{1,9})\.(\d{1,9})")

Source = Literal["installed", "bundled"]


def parse_version(text: str) -> tuple[int, int, int] | None:
    """The version in what `claude --version` says ("2.1.357 (Claude Code)"),
    as numbers to compare; None if it says none."""
    found = _VERSION.search(text)
    if found is None:
        return None
    major, minor, patch = (int(part) for part in found.groups())
    return major, minor, patch


def is_newer(version: str | None, than: str | None) -> bool:
    """Whether `version` is a later Claude Code than `than`; never when
    either cannot be read."""
    a, b = parse_version(version or ""), parse_version(than or "")
    return a is not None and b is not None and a > b


def home_path(path: Path) -> str:
    """A path as you would type it, as views.home_path has it (views imports
    agent, which this must not)."""
    home = Path.home()
    return f"~/{path.relative_to(home)}" if path.is_relative_to(home) else str(path)


@dataclass(frozen=True)
class Cli:
    """One `claude`: where, as found (the installed one's link, not what it
    points to, so a relay started later runs what an update put there), and
    the version it said, or why it said none."""

    source: Source
    path: Path
    version: str | None
    error: str | None = None

    @property
    def usable(self) -> bool:
        return parse_version(self.version or "") is not None

    def named(self) -> str:
        """It in a few words, for the log and the bar."""
        where = home_path(self.path)
        if self.source == "installed":
            return f"the installed claude ({where})"
        return f"the claude bundled with the SDK ({where})"


def installed_path() -> Path | None:
    """The `claude` a terminal runs: the first on PATH."""
    found = shutil.which("claude")
    return Path(found) if found else None


def bundled_path() -> Path | None:
    """The `claude` the SDK bundles, where it looks for it itself."""
    name = "claude.exe" if os.name == "nt" else "claude"
    path = Path(claude_agent_sdk.__file__).parent / "_bundled" / name
    return path if path.is_file() else None


def read_version(path: Path) -> tuple[str | None, str | None]:
    """What `<path> --version` says, as "2.1.357", or why it said nothing:
    (version, None) or (None, why)."""
    try:
        done = subprocess.run(
            [str(path), "--version"],
            capture_output=True,
            text=True,
            timeout=VERSION_LIMIT,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return None, f"`claude --version` gave no answer in {VERSION_LIMIT:.0f} seconds"
    except OSError as e:
        return None, e.strerror or str(e)
    said = done.stdout.strip()
    found = parse_version(said)
    if done.returncode != 0 or found is None:
        why = (done.stderr.strip() or said).splitlines()
        return None, f"`claude --version` exited {done.returncode}" + (
            f": {why[-1][:200]}" if why else ""
        )
    return ".".join(str(part) for part in found), None


def probe(source: Source, path: Path | None) -> Cli | None:
    if path is None:
        return None
    version, error = read_version(path)
    return Cli(source, path, version, error)


def choose(installed: Cli | None, bundled: Cli | None) -> Cli | None:
    """The newer of the two that said a version; the installed one when both
    are the same; None if neither did (the SDK then looks for one itself)."""
    usable = [cli for cli in (installed, bundled) if cli is not None and cli.usable]
    if not usable:
        return None
    # The first, the installed one, on a tie.
    return max(usable, key=lambda cli: parse_version(cli.version or "") or (0, 0, 0))


@dataclass(frozen=True)
class Choice:
    """The `claude` chosen as the hub started, and the two it was chosen from."""

    chosen: Cli | None
    installed: Cli | None
    bundled: Cli | None

    @classmethod
    def now(cls) -> Choice:
        installed = probe("installed", installed_path())
        bundled = probe("bundled", bundled_path())
        return cls(choose(installed, bundled), installed, bundled)

    @property
    def path(self) -> Path | None:
        """For `ClaudeAgentOptions.cli_path`: None leaves it to the SDK."""
        return self.chosen.path if self.chosen is not None else None

    @property
    def version(self) -> str | None:
        """The chosen one's version, which a relay records (agent.Spawned)."""
        return self.chosen.version if self.chosen is not None else None

    def report(self) -> tuple[int, str]:
        """What the hub logs as it starts: a level, and the line."""
        chosen, installed = self.chosen, self.installed
        if chosen is None:
            return logging.ERROR, (
                "found no Claude Code that runs: "
                + "; ".join(_tried(cli, what) for cli, what in self._candidates())
                + ". Sessions cannot start until one is installed."
            )
        other = self.bundled if chosen.source == "installed" else installed
        line = f"sessions run Claude Code {chosen.version}, {chosen.named()}"
        if other is None:
            line += "; there is no claude on PATH" if chosen.source == "bundled" else ""
            return logging.INFO, line
        if other.usable:
            same = other.version == chosen.version
            return (
                logging.INFO,
                f"{line}; {other.named()} is {other.version}{' too' if same else ''}",
            )
        level = logging.WARNING if other.source == "installed" else logging.INFO
        return level, f"{line}; {other.named()} did not run: {other.error}"

    def _candidates(self) -> list[tuple[Cli | None, str]]:
        return [(self.installed, "no claude on PATH"), (self.bundled, "none bundled with the SDK")]


def _tried(cli: Cli | None, missing: str) -> str:
    if cli is None:
        return missing
    return f"{cli.named()} did not run: {cli.error}"


@dataclass(frozen=True)
class Alert:
    """The bar's word on Claude Code: a few words, what they mean and what to
    do (its tooltip), and whether a restart of Usher is that."""

    short: str
    detail: str
    restart: bool


def warning(choice: Choice, installed: Cli | None) -> Alert | None:
    """What the bar warns of, given the installed `claude` as it is now: one
    newer than the one sessions run, which a restart takes up; or the
    installed one not running while the bundled one stands in; or none that
    runs at all."""
    chosen = choice.chosen
    if chosen is None:
        return Alert(
            "no Claude Code",
            "Usher found no Claude Code that runs as it started, so sessions cannot start. "
            "Install Claude Code, check that `claude --version` works in a terminal, then "
            "restart Usher.",
            restart=True,
        )
    if installed is not None and is_newer(installed.version, chosen.version):
        return Alert(
            f"Claude Code {installed.version} not in use",
            f"Claude Code {installed.version} is installed "
            f"({home_path(installed.path)}), but Usher's sessions run "
            f"{chosen.version}, {chosen.named()}, chosen as Usher started. Restart Usher "
            "to use it: sessions run on through the restart, and each one's claude starts "
            "again on the new one, resuming its conversation, once the session is at rest.",
            restart=True,
        )
    if chosen.source == "bundled" and installed is not None and not installed.usable:
        return Alert(
            "installed claude did not run",
            f"Usher's sessions run Claude Code {chosen.version}, {chosen.named()}, because "
            f"{installed.named()} did not run: {installed.error}. Run `claude --version` in "
            "a terminal to see why; once it works, restart Usher, which takes it up if it "
            "is newer.",
            restart=False,
        )
    return None


def stamp(path: Path | None) -> tuple[str, int, int] | None:
    """What changes when an update replaces a `claude` or moves its link."""
    if path is None:
        return None
    try:
        real = os.path.realpath(path)
        st = os.stat(real)
    except OSError:
        return None
    return real, st.st_mtime_ns, st.st_size


class Watch:
    """The bar's look at the installed `claude`, against the one chosen as
    the hub started. It asks `claude --version` again only when what PATH
    finds has changed, so a poll costs a lookup and a stat."""

    def __init__(
        self,
        choice: Choice,
        find: Callable[[], Path | None] = installed_path,
        read: Callable[[Path], Cli | None] = lambda path: probe("installed", path),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.choice = choice
        self._find = find
        self._read = read
        installed = choice.installed
        self._seen = (installed.path if installed else None, stamp(installed and installed.path))
        self._installed = installed

    def installed(self) -> Cli | None:
        """The installed `claude` as it is now. Blocks while it asks its
        version, so call it off the event loop."""
        path = self._find()
        seen = (path, stamp(path))
        if seen != self._seen:
            self._installed = self._read(path) if path is not None else None
            self._seen = seen
        return self._installed

    def warning(self) -> Alert | None:
        return warning(self.choice, self.installed())
