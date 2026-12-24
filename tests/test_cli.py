"""Which Claude Code runs Usher's sessions (cli.py): the newer of the
installed `claude` and the SDK's bundled one."""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest
from claude_agent_sdk import ClaudeAgentOptions
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

from usher.cli import (
    Choice,
    Cli,
    Watch,
    bundled_path,
    choose,
    is_newer,
    parse_version,
    read_version,
    warning,
)

INSTALLED = Path("/home/me/.local/bin/claude")
BUNDLED = Path("/venv/claude_agent_sdk/_bundled/claude")


def installed(version: str | None, error: str | None = None) -> Cli:
    return Cli("installed", INSTALLED, version, error)


def bundled(version: str | None, error: str | None = None) -> Cli:
    return Cli("bundled", BUNDLED, version, error)


@pytest.mark.parametrize(
    ("said", "version"),
    [
        ("2.1.357 (Claude Code)", (2, 1, 357)),
        ("2.1.357", (2, 1, 357)),
        ("claude 10.0.1-beta.2", (10, 0, 1)),
        ("Claude Code", None),
        ("", None),
    ],
)
def test_a_version_is_read_from_what_claude_says(said: str, version: object) -> None:
    assert parse_version(said) == version


def test_versions_compare_as_numbers_not_as_text() -> None:
    assert is_newer("2.1.357", "2.1.353")
    assert is_newer("2.10.0", "2.9.99")  # as text, "2.10" < "2.9"
    assert is_newer("3.0.0", "2.99.999")
    assert not is_newer("2.1.353", "2.1.357")
    assert not is_newer("2.1.357", "2.1.357")
    assert not is_newer(None, "2.1.357") and not is_newer("2.1.357", None)
    assert not is_newer("unknown", "2.1.357")


def test_the_newer_of_the_two_is_chosen() -> None:
    """The case of 2026-12-23 both ways: the SDK's bundled CLI older than the
    terminal's, and newer."""
    assert choose(installed("2.1.353"), bundled("2.1.332")) == installed("2.1.353")
    assert choose(installed("2.1.353"), bundled("2.1.357")) == bundled("2.1.357")


def test_the_installed_one_is_chosen_when_both_are_the_same() -> None:
    """Its link moves with each update, so a relay started later runs that."""
    assert choose(installed("2.1.357"), bundled("2.1.357")) == installed("2.1.357")


def test_one_that_does_not_run_is_never_chosen() -> None:
    broken = installed(None, "Permission denied")
    assert choose(broken, bundled("2.1.332")) == bundled("2.1.332")
    assert choose(None, bundled("2.1.332")) == bundled("2.1.332")  # no claude on PATH
    assert choose(installed("2.1.353"), None) == installed("2.1.353")
    assert choose(broken, bundled(None, "gone")) is None  # the SDK then looks itself
    assert choose(None, None) is None


def test_the_hub_logs_which_it_chose_and_the_other() -> None:
    level, line = Choice(bundled("2.1.357"), installed("2.1.353"), bundled("2.1.357")).report()
    assert level == logging.INFO
    assert line.startswith("sessions run Claude Code 2.1.357, the claude bundled with the SDK")
    assert "the installed claude (/home/me/.local/bin/claude) is 2.1.353" in line

    level, line = Choice(installed("2.1.357"), installed("2.1.357"), bundled("2.1.357")).report()
    assert "the installed claude" in line and "is 2.1.357 too" in line

    broken = installed(None, "exited 1")
    level, line = Choice(bundled("2.1.357"), broken, bundled("2.1.357")).report()
    assert level == logging.WARNING
    assert line.endswith("the installed claude (/home/me/.local/bin/claude) did not run: exited 1")

    level, line = Choice(bundled("2.1.357"), None, bundled("2.1.357")).report()
    assert level == logging.INFO and line.endswith("there is no claude on PATH")

    level, line = Choice(None, None, bundled(None, "gone")).report()
    assert level == logging.ERROR
    assert "no claude on PATH" in line and "did not run: gone" in line


def test_the_choice_gives_the_sdk_its_path_and_relays_its_version() -> None:
    choice = Choice(bundled("2.1.357"), installed("2.1.353"), bundled("2.1.357"))
    assert (choice.path, choice.version) == (BUNDLED, "2.1.357")
    assert (Choice(None, None, None).path, Choice(None, None, None).version) == (None, None)


def test_the_bar_warns_of_an_installed_claude_newer_than_the_one_chosen() -> None:
    """Updated in a terminal after the hub started: a restart takes it up."""
    choice = Choice(bundled("2.1.357"), installed("2.1.353"), bundled("2.1.357"))
    assert warning(choice, installed("2.1.353")) is None
    assert warning(choice, installed("2.1.357")) is None
    alert = warning(choice, installed("2.1.360"))
    assert alert is not None and alert.restart
    assert alert.short == "Claude Code 2.1.360 not in use"
    assert "sessions run 2.1.357" in alert.detail and "Restart Usher" in alert.detail
    assert warning(choice, None) is None  # taken off PATH: what runs still runs


def test_the_bar_warns_while_the_bundled_one_stands_in_for_one_that_does_not_run() -> None:
    broken = installed(None, "`claude --version` exited 1: no such file")
    choice = Choice(bundled("2.1.357"), broken, bundled("2.1.357"))
    alert = warning(choice, broken)
    assert alert is not None and not alert.restart  # it needs fixing first
    assert alert.short == "installed claude did not run"
    assert "exited 1: no such file" in alert.detail and "claude --version" in alert.detail
    # Fixed, and newer: a restart takes it up. Fixed, and older: nothing to do.
    fixed = warning(choice, installed("2.1.360"))
    assert fixed is not None and fixed.restart
    assert warning(choice, installed("2.1.350")) is None


def test_the_bar_warns_when_no_claude_runs() -> None:
    alert = warning(Choice(None, None, None), None)
    assert alert is not None and alert.short == "no Claude Code"


def test_the_bar_asks_claude_its_version_again_only_when_it_changed(tmp_path: Path) -> None:
    """A poll costs a lookup and a stat; an update moves the link or replaces
    the file, and only then is `claude --version` run again."""
    versions = tmp_path / "versions"
    versions.mkdir()
    (versions / "2.1.353").write_text("old")
    (versions / "2.1.360").write_text("new, and longer")
    link = tmp_path / "claude"
    link.symlink_to(versions / "2.1.353")
    asked: list[Path] = []

    def read(path: Path) -> Cli:
        asked.append(path)
        return Cli("installed", path, os.path.basename(os.path.realpath(path)))

    start = Cli("installed", link, "2.1.353")
    choice = Choice(bundled("2.1.357"), start, bundled("2.1.357"))
    watch = Watch(choice, find=lambda: link, read=read)
    assert watch.warning() is None
    assert watch.warning() is None
    assert asked == []  # as the hub found it at its start

    link.unlink()
    link.symlink_to(versions / "2.1.360")  # what the native installer's update does
    alert = watch.warning()
    assert alert is not None and alert.short == "Claude Code 2.1.360 not in use"
    assert watch.warning() == alert
    assert asked == [link]


def test_the_bar_forgets_an_installed_claude_taken_off_path(tmp_path: Path) -> None:
    choice = Choice(bundled("2.1.357"), installed("2.1.360"), bundled("2.1.357"))
    watch = Watch(choice, find=lambda: None, read=lambda path: None)
    assert watch.installed() is None
    assert watch.warning() is None


def _script(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return path


def test_a_claude_is_asked_its_version(tmp_path: Path) -> None:
    good = _script(tmp_path / "good", 'echo "2.1.357 (Claude Code)"\n')
    assert read_version(good) == ("2.1.357", None)
    failing = _script(tmp_path / "failing", 'echo "it broke" >&2\nexit 3\n')
    version, error = read_version(failing)
    assert version is None and error == "`claude --version` exited 3: it broke"
    mute = _script(tmp_path / "mute", "echo nothing to say\n")
    assert read_version(mute)[0] is None
    version, error = read_version(tmp_path / "missing")
    assert version is None and error


def test_the_bundled_path_is_the_one_the_sdk_compares_against() -> None:
    """The SDK gives a resumed `claude` `--await-initialize`, and runs other
    bundled-only steps, only when `cli_path` is exactly its own bundled
    path (docs/sdk-notes.md, Step 2 note 24); a path spelled another way
    would lose them."""
    sdk = SubprocessCLITransport(prompt="", options=ClaudeAgentOptions())
    found = sdk._find_bundled_cli()  # pyright: ignore[reportPrivateUsage]
    assert found is not None and str(bundled_path()) == found
