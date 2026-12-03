"""Runs the hub, and swaps in a new one to take up what was merged.

`scripts/start-hub.sh` starts this, not the hub itself. It holds the hub's
port and runs the hub as its child, on the listening socket it hands it.
Asked to update (UPDATE_SIGNAL, which the hub sends once "update" is clicked
in its bar and nothing is in the middle of anything), it stops the hub, moves
the hub's checkout (`usher-run`) to the branch it follows, and starts a new
hub on the same socket. A request in the gap is not refused: it waits in the
socket's queue, and the new hub answers it. Sessions run on in their relays
throughout, and the new hub takes them up.

If the new hub does not come up, the supervisor moves the checkout back to
the commit that ran and starts it again, telling it why in USHER_UPDATE_NOTE,
which its bar shows: a broken commit must not take Usher down, since Usher is
where it gets fixed.

The standard library only, so that nothing an update changes can break it.
Ctrl-C, SIGTERM or the terminal closing (SIGHUP) stops the hub, then the
supervisor.
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Sequence
from pathlib import Path
from types import FrameType

HOST = "127.0.0.1"
HEALTH_LIMIT = 60.0  # seconds a new hub has to answer /healthz
STOP_LIMIT = 120.0  # seconds a hub has to stop, as for a push in flight
# The signal that asks for an update. Not SIGHUP: a terminal closing sends it.
UPDATE_SIGNAL = signal.SIGUSR1
# What the supervisor tells the hub it runs, in its environment. The hub
# takes them out of it, so nothing it starts inherits them (update.py).
SUPERVISOR_ENV = "USHER_SUPERVISOR"  # the supervisor's pid, to signal
BRANCH_ENV = "USHER_BRANCH"  # the branch an update moves to
NOTE_ENV = "USHER_UPDATE_NOTE"  # why the last update did not take
FAILED_ENV = "USHER_UPDATE_FAILED"  # and the commit it did not take
SAID_LINES = 20  # of a hub's error output kept, to say why it did not start


def listen(port: int) -> socket.socket:
    """A listening socket on the loopback address, set up as uvicorn sets up
    its own, that a child process can be handed."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((HOST, port))
        sock.listen(128)
    except OSError:
        sock.close()
        raise
    sock.set_inheritable(True)
    return sock


def say(text: str) -> None:
    with contextlib.suppress(OSError):  # its terminal may be gone
        print(f"supervisor: {text}", file=sys.stderr, flush=True)


class Supervisor:
    """One hub at a time, on `sock`, from the checkout `run`.

    `command` starts a hub: the hub's arguments follow it, then `--fd` and
    the socket's number. `sync`, if given, is run in `run` before each start,
    to bring the checkout's environment in line with its lock file."""

    def __init__(
        self,
        run: Path,
        branch: str,
        sock: socket.socket,
        command: Sequence[str],
        sync: Sequence[str] = (),
        health_limit: float = HEALTH_LIMIT,
        stop_limit: float = STOP_LIMIT,
    ) -> None:
        self.run_dir = run
        self.branch = branch
        self.sock = sock
        self.command = list(command)
        self.sync = list(sync)
        self.health_limit = health_limit
        self.stop_limit = stop_limit
        self.hub: subprocess.Popen[bytes] | None = None
        self.wanted: str | None = None  # "update" or "stop", as signals ask
        self.said: deque[str] = deque(maxlen=SAID_LINES)  # the hub's last error output

    # The checkout

    def _run(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        """A command in the checkout, in a process group of its own, so that
        Ctrl-C does not cut a checkout or a sync off halfway."""
        return subprocess.run(
            argv, cwd=self.run_dir, capture_output=True, text=True, process_group=0
        )

    def git(self, *args: str) -> tuple[bool, str]:
        done = self._run(["git", *args])
        return done.returncode == 0, (done.stdout or done.stderr).strip()

    def head(self) -> str:
        ok, out = self.git("rev-parse", "HEAD")
        return out if ok else ""

    def checkout(self, ref: str) -> str | None:
        """Move the checkout to `ref`, detached. Why not, if it cannot."""
        ok, out = self.git("status", "--porcelain", "--untracked-files=no")
        if not ok:
            return out
        if out:
            return f"{self.run_dir} has changes of its own; it should only ever hold {self.branch}"
        ok, out = self.git("checkout", "--quiet", "--detach", ref)
        return None if ok else out

    # The hub

    def start(self, note: str | None = None, failed: str = "") -> str | None:
        """Start a hub and wait until it answers. Why not, if it does not.
        `note` and `failed`: why an update did not take, and its commit."""
        if self.sync:
            done = self._run(self.sync)
            if done.returncode != 0:
                return f"its environment could not be set up: {done.stderr.strip()[-300:]}"
        env = {**os.environ, SUPERVISOR_ENV: str(os.getpid()), BRANCH_ENV: self.branch}
        for name, value in ((NOTE_ENV, note), (FAILED_ENV, failed)):
            env.pop(name, None)
            if value:
                env[name] = value
        fd = self.sock.fileno()
        self.said.clear()
        self.hub = subprocess.Popen(
            [*self.command, "--fd", str(fd)],
            cwd=self.run_dir,
            env=env,
            pass_fds=(fd,),
            stderr=subprocess.PIPE,
            # Its own process group: Ctrl-C in the terminal reaches the
            # supervisor, which stops the hub once, as a signal.
            process_group=0,
        )
        threading.Thread(target=self._tee, args=(self.hub,), daemon=True).start()
        return self.healthy(self.head())

    def _tee(self, hub: subprocess.Popen[bytes]) -> None:
        """Pass the hub's error output on to the terminal, as if it wrote
        there itself, keeping its last lines in `said`."""
        assert hub.stderr is not None
        for line in hub.stderr:
            self.said.append(line.decode(errors="replace").rstrip())
            with contextlib.suppress(OSError):  # its terminal may be gone
                sys.stderr.buffer.write(line)
                sys.stderr.buffer.flush()

    def last_words(self) -> str:
        """The last line the hub wrote to its error output, as an error's."""
        return next((line.strip() for line in reversed(self.said) if line.strip()), "")

    def healthy(self, commit: str) -> str | None:
        """Wait until the hub answers /healthz from `commit`. Why not, if it
        ends first or is not ready in time. Ctrl-C meanwhile waits too: a hub
        is stopped well only once it is up."""
        port = self.sock.getsockname()[1]
        deadline = time.monotonic() + self.health_limit
        while time.monotonic() < deadline:
            if self.hub is None or self.hub.poll() is not None:
                code = self.hub.returncode if self.hub is not None else None
                return f"the new hub quit as it started (exit code {code})"
            connection = http.client.HTTPConnection(HOST, port, timeout=2)
            try:
                connection.request("GET", "/healthz", headers={"Host": HOST})
                answer = connection.getresponse()
                if answer.status == 200:
                    said = json.loads(answer.read() or b"{}")
                    if not commit or said.get("commit") == commit:
                        return None
                    return f"the new hub runs {said.get('commit')}, not {commit}"
            except (OSError, ValueError):
                pass
            finally:
                connection.close()
            time.sleep(0.2)
        return f"the new hub did not answer within {self.health_limit:.0f} seconds"

    def stop(self) -> None:
        """Stop the hub, as Ctrl-C would, and wait for it; kill it if it
        will not stop. It lets go of its sessions as it stops."""
        hub, self.hub = self.hub, None
        if hub is None or hub.poll() is not None:
            return
        hub.send_signal(signal.SIGTERM)
        try:
            hub.wait(self.stop_limit)
        except subprocess.TimeoutExpired:
            say(f"the hub did not stop within {self.stop_limit:.0f} seconds; killing it")
            hub.kill()
            hub.wait()

    def update(self) -> bool:
        """Swap the hub for one at the branch's latest commit; if that one
        does not come up, go back to the commit that ran. Whether it took."""
        previous = self.head()
        new = self.git("rev-parse", self.branch)[1]
        self.stop()
        if self.wanted == "stop":  # Ctrl-C while the hub stopped: leave it so
            return False
        why = self.checkout(self.branch)
        if why is None:
            say(f"updating {previous[:7]} to {new[:7]}")
            why = self.start()
            if why is None:
                say(f"updated to {self.git('log', '-1', '--format=%h %s')[1]}")
                return True
            self.stop()
        if self.wanted == "stop":
            return False
        say(f"could not update to {new[:7]}: {why}. Going back to {previous[:7]}")
        last = self.last_words()
        note = f"Could not update to {new[:7]}: {why}" + (f": {last}" if last else "") + "."
        note += f" Still on {previous[:7]}; the terminal running start-hub.sh has the rest."
        back = self.checkout(previous) if self.head() != previous else None
        failed = back or self.start(note, new)
        if failed:
            self.stop()
            say(f"could not start {previous[:7]} again either: {failed}")
            raise SystemExit(1)
        return False

    # Running

    def run(self) -> int:
        for sig in (UPDATE_SIGNAL, signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, self._signalled)
        why = self.start()
        if why is not None:
            self.stop()
            say(f"the hub did not start: {why}")
            return 1
        while True:
            if self.wanted == "stop":
                self.stop()
                return 0
            if self.wanted == "update":
                self.wanted = None
                self.update()
                continue
            hub = self.hub
            if hub is None:
                return 1
            with contextlib.suppress(subprocess.TimeoutExpired):
                code = hub.wait(0.2)
                if self.wanted is None:  # it ended by itself
                    say(f"the hub stopped (exit code {code})")
                    return code

    def _signalled(self, sig: int, frame: FrameType | None) -> None:
        if sig == UPDATE_SIGNAL:
            if self.wanted != "stop":
                self.wanted = "update"
        else:
            self.wanted = "stop"


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m usher.supervisor",
        description="Run the hub from RUN, and update it to BRANCH when it asks.",
    )
    parser.add_argument("--run", type=Path, required=True, help="the hub's checkout")
    parser.add_argument("--branch", default="master", help="the branch an update moves to")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("hub_args", nargs=argparse.REMAINDER, help="for the hub, after --")
    args = parser.parse_args(argv)
    hub_args = [a for a in args.hub_args if a != "--"]
    try:
        sock = listen(args.port)
    except OSError as e:
        parser.exit(2, f"supervisor: cannot listen on {HOST}:{args.port} ({e.strerror}).\n")
    run = args.run.resolve()
    python = run / ".venv" / "bin" / "python"
    uv = shutil.which("uv")
    sync = [uv, "sync", "--frozen", "--quiet"] if uv else []
    command = [str(python), "-m", "usher", *hub_args]
    raise SystemExit(Supervisor(run, args.branch, sock, command, sync).run())


if __name__ == "__main__":
    main()
