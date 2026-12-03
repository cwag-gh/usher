"""The supervisor that holds the hub's port and swaps in a new hub, driven with
a stand-in hub (a few lines that answer /healthz) on scratch git checkouts."""

from __future__ import annotations

import json
import os
import signal
import socket
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from usher.supervisor import UPDATE_SIGNAL, Supervisor, listen

from conftest import commit, git_out, make_repo, run_git

# A hub as far as the supervisor can tell: it notes how it was started, then
# answers every request with the commit it runs, until told to stop. One
# whose checkout has a file named BROKEN fails as it starts.
FAKE_HUB = """\
import json, os, signal, socket, subprocess, sys
from pathlib import Path
fd = int(sys.argv[sys.argv.index("--fd") + 1])
if Path("BROKEN").exists():
    print("Traceback (most recent call last):", file=sys.stderr)
    print("RuntimeError: broken on purpose", file=sys.stderr)
    sys.exit(3)
commit = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
started = {"commit": commit, "args": sys.argv[1:], "pid": os.getpid()}
for name in ("USHER_SUPERVISOR", "USHER_BRANCH", "USHER_UPDATE_NOTE", "USHER_UPDATE_FAILED"):
    started[name] = os.environ.get(name)
with open(os.environ["FAKE_HUB_LOG"], "a") as log:
    log.write(json.dumps(started) + "\\n")
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
sock = socket.socket(fileno=fd)
while True:
    conn, _ = sock.accept()
    with conn:
        conn.recv(65536)
        body = json.dumps({"commit": commit}).encode()
        head = f"HTTP/1.1 200 OK\\r\\nContent-Length: {len(body)}\\r\\n\\r\\n"
        conn.sendall(head.encode() + body)
"""


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Path, Path, Path]]:
    """The main checkout on master, the hub's checkout detached at it (as
    `usher-run` is), and the log the stand-in hub writes."""
    (tmp_path / "main").mkdir()
    main = make_repo(tmp_path / "main")
    run_git(main, "branch", "-m", "master")
    run = tmp_path / "main-run"
    run_git(main, "worktree", "add", "-q", "--detach", str(run), "master")
    log = tmp_path / "hub.log"
    monkeypatch.setenv("FAKE_HUB_LOG", str(log))
    yield main, run, log


def supervisor(run: Path, tmp_path: Path) -> Supervisor:
    hub = tmp_path / "fake_hub.py"
    hub.write_text(FAKE_HUB)
    command = [sys.executable, str(hub), "--config", "usher.toml"]
    return Supervisor(run, "master", listen(0), command, health_limit=10, stop_limit=5)


def starts(log: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def test_an_update_starts_a_hub_on_the_branch_s_latest_commit(
    setup: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    main, run, log = setup
    sup = supervisor(run, tmp_path)
    try:
        assert sup.start() is None
        first = git_out(run, "rev-parse", "HEAD")
        commit(main, "new.txt", "new\n", "Something new")
        assert sup.update()
        latest = git_out(main, "rev-parse", "master")
        assert git_out(run, "rev-parse", "HEAD") == latest
        old, new = starts(log)
        assert (old["commit"], new["commit"]) == (first, latest)
        assert new["args"][:2] == ["--config", "usher.toml"]
        assert new["args"][2] == "--fd"  # the socket it is handed
        assert new["USHER_SUPERVISOR"] == str(os.getpid())
        assert new["USHER_BRANCH"] == "master"
        assert new["USHER_UPDATE_NOTE"] is None
    finally:
        sup.stop()


def test_a_commit_that_does_not_start_goes_back_to_the_one_that_ran(
    setup: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    main, run, log = setup
    sup = supervisor(run, tmp_path)
    try:
        assert sup.start() is None
        first = git_out(run, "rev-parse", "HEAD")
        commit(main, "BROKEN", "x\n", "A broken commit")
        broken = git_out(main, "rev-parse", "--short=7", "master")
        assert not sup.update()
        assert git_out(run, "rev-parse", "HEAD") == first
        *_, again = starts(log)
        assert again["commit"] == first
        assert again["USHER_UPDATE_FAILED"] == git_out(main, "rev-parse", "master")
        assert again["USHER_UPDATE_NOTE"] == (
            f"Could not update to {broken}: the new hub quit as it started (exit code 3): "
            f"RuntimeError: broken on purpose. Still on {first[:7]}; the terminal running "
            "start-hub.sh has the rest."
        )
    finally:
        sup.stop()


def test_a_checkout_with_changes_of_its_own_is_left_alone(
    setup: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    """The hub comes back on the same commit, and its bar says why."""
    main, run, log = setup
    sup = supervisor(run, tmp_path)
    try:
        assert sup.start() is None
        first = git_out(run, "rev-parse", "HEAD")
        (run / "README.md").write_text("changed by hand\n")
        commit(main, "new.txt", "new\n")
        assert not sup.update()
        assert git_out(run, "rev-parse", "HEAD") == first
        assert "has changes of its own" in starts(log)[-1]["USHER_UPDATE_NOTE"]
    finally:
        sup.stop()


def test_a_request_in_the_gap_waits_for_the_next_hub(
    setup: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    """The supervisor keeps the port open while no hub is up: a request then
    is answered by the next hub, not refused."""
    _, run, _ = setup
    sup = supervisor(run, tmp_path)
    try:
        assert sup.start() is None
        sup.stop()
        port = sup.sock.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port), timeout=10) as client:
            client.sendall(b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            assert sup.start() is None
            answer = client.recv(65536)
        assert answer.startswith(b"HTTP/1.1 200 OK")
    finally:
        sup.stop()


def test_ctrl_c_while_the_hub_stops_for_an_update_starts_none(
    setup: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    """Asked to stop as well, it leaves the hub stopped and the checkout
    where it was, rather than start one only to kill it."""
    main, run, log = setup
    sup = supervisor(run, tmp_path)
    assert sup.start() is None
    first = git_out(run, "rev-parse", "HEAD")
    commit(main, "new.txt", "new\n")
    sup.wanted = "stop"  # as Ctrl-C would, mid-update
    assert not sup.update()
    assert sup.hub is None and len(starts(log)) == 1
    assert git_out(run, "rev-parse", "HEAD") == first


SIGNALS = (UPDATE_SIGNAL, signal.SIGHUP, signal.SIGINT, signal.SIGTERM)


@pytest.mark.parametrize("stop", [signal.SIGTERM, signal.SIGHUP])
def test_a_signal_updates_and_another_stops(
    setup: tuple[Path, Path, Path], tmp_path: Path, stop: signal.Signals
) -> None:
    """UPDATE_SIGNAL, as the hub sends it, swaps the hub; SIGTERM, Ctrl-C or
    the terminal closing (SIGHUP) stops the hub and then the supervisor."""
    main, run, log = setup
    sup = supervisor(run, tmp_path)
    me = os.getpid()

    def drive() -> None:
        deadline = time.monotonic() + 20
        while len(starts(log)) < 1 and time.monotonic() < deadline:
            time.sleep(0.05)
        commit(main, "new.txt", "new\n")
        os.kill(me, UPDATE_SIGNAL)
        while len(starts(log)) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        os.kill(me, stop)

    kept = {s: signal.getsignal(s) for s in SIGNALS}
    driver = threading.Thread(target=drive)
    driver.start()
    try:
        assert sup.run() == 0
    finally:
        driver.join()  # before the handlers go back, as it signals this process
        for s, handler in kept.items():
            signal.signal(s, handler)
        sup.stop()
    old, new = starts(log)
    assert new["commit"] == git_out(main, "rev-parse", "master") != old["commit"]
    assert sup.hub is None
    with pytest.raises(ProcessLookupError):
        os.kill(new["pid"], 0)  # stopped
