"""Sessions that outlive the hub.

A session's `claude` used to be the hub's child, on pipes, so stopping the hub
(or Ctrl-C in its terminal, which reaches the whole process group) ended every
turn, background agent and shell. Now a small relay process per session starts
`claude`, holds its pipes, and lives in a process session of its own. The hub
reaches it over a unix socket through `RelayTransport`, which the SDK's
`ClaudeSDKClient` takes in place of starting `claude` itself. When the hub goes
away the relay keeps what `claude` says, and gives it to the next hub that
attaches (docs/sdk-notes.md, Step 2 note 8).

The protocol is newline-delimited JSON. A client's first line says what it
wants, as a line of type "usher_relay":

- "attach": the relay answers with a hello (the note the last hub left, and
  when the relay started), then each control request no hub has answered,
  then everything `claude` said that no hub has acknowledged, then the rest
  as it comes. Each of these is wrapped as a numbered "message"; the hub
  acknowledges each by number once it has taken it, and the relay forgets it
  then. So nothing `claude` says is lost between hubs, not even what it said
  to a hub in the moment that hub went away.
- "probe": the relay answers "alive" and hangs up, keeping what it holds.
- "stop": the relay ends `claude` and itself.

An attached hub sends the SDK's own lines, for `claude`, and two of its own:
"ack", and "state", a small note the relay keeps for the next hub (the
message awaiting its answer, the background agents at work). A hub that
attaches again repeats the SDK's initialize request; the relay answers it as
`claude` answered the first, since `claude` is set up already.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Protocol, cast

from claude_agent_sdk._internal.transport import Transport

RELAY = "usher_relay"
LINE_LIMIT = 64 * 1024 * 1024  # one message, images included (Step 2 note 1)
DEFAULT_HOME = Path.home() / ".cache" / "usher" / "relays" / "default"
DETACHED_LIMIT = 24 * 3600  # seconds with no hub, after which a relay ends its session
START_LIMIT = 30.0  # seconds a new relay has to start listening


def home_for(db: Path) -> Path:
    """Where a hub's relays listen: one folder per database, so a preview hub on
    a copy of the database never attaches to the running hub's sessions."""
    key = hashlib.sha1(str(db.resolve()).encode()).hexdigest()[:10]
    return Path.home() / ".cache" / "usher" / "relays" / key


def socket_for(home: Path, cwd: Path) -> Path:
    """The socket of the relay for the session in `cwd`. Kept short: a unix
    socket's path has a limit of about 100 bytes."""
    return home / f"{hashlib.sha1(str(cwd).encode()).hexdigest()[:12]}.sock"


def _dict(value: object) -> dict[str, Any]:
    return cast("dict[str, Any]", value) if isinstance(value, dict) else {}


def _line(event: str, **fields: Any) -> bytes:
    return (json.dumps({"type": RELAY, "event": event, **fields}) + "\n").encode()


class Relay:
    """The relay process's work: one `claude`, and one hub at a time."""

    def __init__(self, sock: Path, cli: Transport, detached_limit: float = DETACHED_LIMIT) -> None:
        self.sock = sock
        self.cli = cli
        self.detached_limit = detached_limit
        self.client: asyncio.StreamWriter | None = None
        self.detached_at = time.time()
        self.seq = 0
        self.backlog: list[tuple[int, bytes]] = []  # what no hub has acknowledged, in order
        self.unanswered: dict[str, tuple[int, bytes]] = {}  # `claude`'s open control requests
        self.init_id: str | None = None  # the first initialize request, passed to `claude`
        self.init_reply: dict[str, Any] | None = None  # and `claude`'s answer to it
        self.state: dict[str, Any] = {}
        self.started_at = time.time()

    async def run(self) -> None:
        """Start `claude`, listen, and relay until `claude` ends."""
        await self.cli.connect()
        self.sock.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileNotFoundError):
            self.sock.unlink()  # one left by a relay that died
        server = await asyncio.start_unix_server(self._client, path=self.sock, limit=LINE_LIMIT)
        mine = self.sock.stat().st_ino
        watchdog = asyncio.create_task(self._watch())
        try:
            async for message in self.cli.read_messages():
                self._from_cli(message)
        finally:
            watchdog.cancel()
            client = self.client  # the hub may let go while this waits
            if client is not None:
                client.write(_line("exit"))
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(client.drain(), 2)
                client.close()
            server.close()
            # Only its own: a new relay for the same session may listen there now.
            with contextlib.suppress(FileNotFoundError):
                if self.sock.stat().st_ino == mine:
                    self.sock.unlink()

    async def _watch(self) -> None:
        """End the session once no hub has been attached for a long time, as
        when Usher was stopped for good."""
        while True:
            await asyncio.sleep(60)
            if self.client is None and time.time() - self.detached_at > self.detached_limit:
                await self.cli.close()
                return

    def _from_cli(self, message: dict[str, Any]) -> None:
        self.seq += 1
        line = _line("message", seq=self.seq, message=message)
        self.backlog.append((self.seq, line))
        kind = message.get("type")
        if kind == "control_request":
            self.unanswered[str(message.get("request_id"))] = (self.seq, line)
        elif kind == "control_cancel_request":
            self.unanswered.pop(str(message.get("request_id")), None)
        elif kind == "control_response" and self.init_reply is None:
            response = _dict(message.get("response"))
            if response.get("request_id") == self.init_id:
                self.init_reply = response
        if self.client is not None:
            self.client.write(line)

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            first = _dict(json.loads(await reader.readline() or b"{}"))
        except json.JSONDecodeError:
            first = {}
        event = first.get("event") if first.get("type") == RELAY else None
        if event == "probe":
            writer.write(_line("alive"))
            await writer.drain()
            writer.close()
        elif event == "stop":
            writer.close()
            await self.cli.close()
        elif event == "attach":
            await self._attach(reader, writer)
        else:
            writer.close()

    async def _attach(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self.client is not None:
            self.client.close()  # the newest hub wins; what it did not acknowledge is replayed
        writer.write(_line("hello", state=self.state, started_at=self.started_at, pid=os.getpid()))
        waiting = {seq for seq, _ in self.backlog}
        for seq, line in sorted(self.unanswered.values()):
            if seq not in waiting:  # taken by a hub that went away without answering
                writer.write(line)
        for _, line in self.backlog:
            writer.write(line)
        self.client = writer
        try:
            while raw := await reader.readline():
                await self._from_hub(_dict(json.loads(raw)), raw, writer)
        except (ConnectionError, json.JSONDecodeError):
            pass
        finally:
            if self.client is writer:
                self.client = None
                self.detached_at = time.time()

    async def _from_hub(
        self, message: dict[str, Any], raw: bytes, writer: asyncio.StreamWriter
    ) -> None:
        kind = message.get("type")
        if kind == RELAY:
            event = message.get("event")
            if event == "ack" and writer is self.client:
                done = message.get("seq")
                if isinstance(done, int):
                    self.backlog = [(seq, line) for seq, line in self.backlog if seq > done]
            elif event == "state":
                self.state = _dict(message.get("state"))
            return
        request = _dict(message.get("request"))
        if kind == "control_request" and request.get("subtype") == "initialize":
            if self.init_reply is not None:
                reply = {
                    "type": "control_response",
                    "response": {**self.init_reply, "request_id": message.get("request_id")},
                }
                writer.write(_line("message", seq=0, message=reply))  # from the relay: 0
                return
            self.init_id = str(message.get("request_id"))
        elif kind == "control_response":
            self.unanswered.pop(str(_dict(message.get("response")).get("request_id")), None)
        await self.cli.write(raw.decode())


class RelayTransport(Transport):
    """The SDK's transport to a relay: what `ClaudeSDKClient` would otherwise
    do with a `claude` of its own. Closing it lets go of the session; only a
    "stop" ends it."""

    def __init__(self, sock: Path) -> None:
        self.sock = sock
        self.hello: dict[str, Any] = {}
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._taken = 0  # the last message the SDK took, not yet acknowledged

    async def connect(self) -> None:
        self._reader, self._writer = await asyncio.open_unix_connection(
            str(self.sock), limit=LINE_LIMIT
        )
        self._writer.write(_line("attach"))
        await self._writer.drain()
        hello = _dict(json.loads(await self._reader.readline() or b"{}"))
        if hello.get("event") != "hello":
            raise ConnectionError(f"the relay at {self.sock} did not say hello")
        self.hello = hello

    async def write(self, data: str) -> None:
        if self._writer is None:
            raise ConnectionError("not attached to a relay")
        self._writer.write(data.encode())
        await self._writer.drain()

    async def save(self, state: dict[str, Any]) -> None:
        """Leave a note with the relay for the next hub."""
        await self.write(_line("state", state=state).decode())

    async def read_messages(self) -> AsyncIterator[dict[str, Any]]:
        if self._reader is None:
            return
        while raw := await self._reader.readline():
            line = _dict(json.loads(raw))
            event = line.get("event") if line.get("type") == RELAY else None
            if event == "exit":
                return  # `claude` ended
            if event != "message":
                continue
            seq = line.get("seq")
            self._taken = seq if isinstance(seq, int) else 0
            yield _dict(line.get("message"))
            # The SDK came back for the next one, so it has taken this one.
            await self._ack()

    async def _ack(self) -> None:
        if self._taken > 0 and self._writer is not None:
            with contextlib.suppress(ConnectionError):
                await self.write(_line("ack", seq=self._taken).decode())
        self._taken = 0

    async def close(self) -> None:
        """Let go: acknowledge what was taken, so the next hub is not given
        it again, and leave the rest with the relay."""
        if self._writer is not None:
            await self._ack()
            self._writer.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._writer.wait_closed(), 2)
            self._writer = None

    def is_ready(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    async def end_input(self) -> None:
        """Never close `claude`'s input from a hub: the relay owns it."""


def probe(sock: Path, timeout: float = 2.0) -> bool:
    """Whether a relay listens at `sock`, without taking what it keeps.
    Blocking; call it off the event loop where that matters."""
    if not sock.exists():
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(str(sock))
            s.sendall(_line("probe"))
            answer = s.makefile("rb").readline()
    except OSError:
        return False
    return answer.strip() == _line("alive").strip()


def stop(sock: Path, timeout: float = 2.0, wait: float = 10.0) -> None:
    """Ask the relay at `sock`, if any, to end its session, and wait until it
    has, so a new one can start there. Blocking."""
    with contextlib.suppress(OSError), socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(str(sock))
        s.sendall(_line("stop"))
    deadline = time.monotonic() + wait
    while sock.exists() and time.monotonic() < deadline:
        time.sleep(0.05)


class Spawner(Protocol):
    def __call__(self, argv: list[str], log: Path) -> None: ...


def _spawn(argv: list[str], log: Path) -> None:
    """Start a process that outlives this one: its own process session, so
    Ctrl-C in the hub's terminal does not reach it."""
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "ab") as out:
        subprocess.Popen(
            argv, start_new_session=True, stdin=subprocess.DEVNULL, stdout=out, stderr=out
        )


async def start(sock: Path, spec: dict[str, Any], spawn: Spawner = _spawn) -> None:
    """Start a relay for a session (`spec`: its cwd, model and the session id
    to resume) and wait until it listens."""
    argv = [sys.executable, "-m", "usher.relay", str(sock), json.dumps(spec)]
    spawn(argv, sock.with_suffix(".log"))
    deadline = time.monotonic() + START_LIMIT
    while time.monotonic() < deadline:
        if await asyncio.to_thread(probe, sock):
            return
        await asyncio.sleep(0.1)
    raise ConnectionError(
        f"the relay for {spec.get('cwd')} did not start; see {sock.with_suffix('.log')}"
    )


def main() -> None:
    """The relay process: `python -m usher.relay <socket> <spec>`."""
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

    from usher.agent import relay_options

    sock, spec = Path(sys.argv[1]), json.loads(sys.argv[2])

    async def no_prompt() -> AsyncIterator[dict[str, Any]]:
        return
        yield {}

    cli = SubprocessCLITransport(prompt=no_prompt(), options=relay_options(spec))
    asyncio.run(Relay(sock, cli).run())


if __name__ == "__main__":
    main()
