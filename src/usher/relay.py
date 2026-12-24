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

- "attach": the relay answers with a hello (the note the last hub left, when
  the relay started, its protocol's version, whether an answer is still to
  come, and what its `claude` was started with: Usher's prompt's version,
  the model and Claude Code's version, as `spawned`), then
  each control request no hub has answered, then everything `claude` said
  that no hub has acknowledged, then the rest as it comes. Each
  of these is wrapped as a numbered "message"; the hub acknowledges each by
  number once it has handled it, and the relay forgets it then. So nothing
  `claude` says is lost between hubs, not even what it said to a hub in the
  moment that hub went away.
- "probe": the relay answers "alive" and hangs up, keeping what it holds.
- "stop": the relay ends `claude` and itself.

An attached hub sends the SDK's own lines, for `claude`, and two of its own:
"ack", and "state", a small note the relay keeps for the next hub (the
message awaiting its answer, the background work running). A hub that
attaches again repeats the SDK's initialize request; the relay answers it as
`claude` answered the first, since `claude` is set up already.

Relays outlive the hub that started them, so a hub speaks to relays of an
older or a newer version than its own: a field or event one side does not
know is left alone. Version 1 had no `version` and no `under_way`; version 2
had no `spawned`.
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
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any, Protocol, cast

from claude_agent_sdk import SystemMessage
from claude_agent_sdk._internal.transport import Transport

RELAY = "usher_relay"
VERSION = 3
# A system message `RelayTransport` puts after each numbered message, through
# the SDK to the hub: once the hub reads it, everything before it is handled.
HANDLED = "usher_relay_handled"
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

    def __init__(
        self,
        sock: Path,
        cli: Transport,
        detached_limit: float = DETACHED_LIMIT,
        spawned: Mapping[str, str | None] | None = None,
    ) -> None:
        self.sock = sock
        self.cli = cli
        self.detached_limit = detached_limit
        # What `claude` was started with (agent.Spawned: Usher's prompt's
        # version and the model), so a hub can tell an old one.
        self.spawned = dict(spawned) if spawned is not None else None
        self.client: asyncio.StreamWriter | None = None
        self.detached_at = time.time()
        self.seq = 0
        # What no hub has acknowledged, in order: number, line, message type.
        self.backlog: list[tuple[int, bytes, str]] = []
        self.unanswered: dict[str, tuple[int, bytes]] = {}  # `claude`'s open control requests
        self.init_id: str | None = None  # the first initialize request, passed to `claude`
        self.init_reply: dict[str, Any] | None = None  # and `claude`'s answer to it
        self.state: dict[str, Any] = {}
        self.started_at = time.time()
        # A turn `claude` started, as its session_state_changed frames say
        # ("running", "requires_action"), until its result. Not until it says
        # "idle": some CLIs say that just before the result.
        self.turn_open = False
        # A hub's message written to `claude` that it has not taken up yet.
        self.input_waiting = False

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

    def under_way(self) -> bool:
        """Whether an answer is still to come for a hub: `claude` is in a
        turn, or has a message it has not taken up, or said a result no hub
        has acknowledged. `claude` says its state only once a turn starts, so
        one that has said nothing has never been sent a message, and does
        not start a turn by itself; one that never says (a CLI from before
        session_state_changed) is under way for good once sent one."""
        results = any(kind == "result" for _, _, kind in self.backlog)
        return self.input_waiting or self.turn_open or results

    def _from_cli(self, message: dict[str, Any]) -> None:
        self.seq += 1
        line = _line("message", seq=self.seq, message=message)
        kind = str(message.get("type"))
        self.backlog.append((self.seq, line, kind))
        if kind == "control_request":
            self.unanswered[str(message.get("request_id"))] = (self.seq, line)
        elif kind == "control_cancel_request":
            self.unanswered.pop(str(message.get("request_id")), None)
        elif kind == "control_response" and self.init_reply is None:
            response = _dict(message.get("response"))
            if response.get("request_id") == self.init_id:
                self.init_reply = response
        elif kind == "system" and message.get("subtype") == "session_state_changed":
            if message.get("state") in ("running", "requires_action"):
                self.turn_open = True
                self.input_waiting = False  # taken up
        elif kind == "result":
            self.turn_open = False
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
        writer.write(
            _line(
                "hello",
                state=self.state,
                started_at=self.started_at,
                pid=os.getpid(),
                version=VERSION,
                under_way=self.under_way(),
                spawned=self.spawned,
            )
        )
        waiting = {seq for seq, _, _ in self.backlog}
        for seq, line in sorted(self.unanswered.values()):
            if seq not in waiting:  # taken by a hub that went away without answering
                writer.write(line)
        for _, line, _ in self.backlog:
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
                    self.backlog = [entry for entry in self.backlog if entry[0] > done]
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
            request_id = str(_dict(message.get("response")).get("request_id"))
            answered = self.unanswered.pop(request_id, None)
            if answered is not None:  # never asked again, acknowledged or not
                self.backlog = [entry for entry in self.backlog if entry[0] != answered[0]]
        elif kind == "user":
            self.input_waiting = True
        await self.cli.write(raw.decode())


def handled(message: object) -> int | None:
    """The number of the relay's message that `message` marks as handled, if
    it is `RelayTransport`'s marker and not a message of `claude`'s."""
    if isinstance(message, SystemMessage) and message.subtype == HANDLED:
        seq = message.data.get("seq")
        return seq if isinstance(seq, int) else None
    return None


class RelayTransport(Transport):
    """The SDK's transport to a relay: what `ClaudeSDKClient` would otherwise
    do with a `claude` of its own. Closing it lets go of the session; only a
    "stop" ends it.

    The SDK reads ahead of the hub, into a queue of its own, so a message the
    SDK has taken may not be handled yet when the hub stops. So each message
    is followed by a marker (HANDLED) that goes through the SDK as a system
    message: the hub acknowledges a message to the relay when it reads the
    marker after it (`ack`), and whatever it did not get to goes to the next
    hub."""

    def __init__(self, sock: Path) -> None:
        self.sock = sock
        self.hello: dict[str, Any] = {}
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._acked = 0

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
            yield _dict(line.get("message"))
            seq = line.get("seq")
            if isinstance(seq, int) and seq > 0:  # 0: the relay's own answer
                yield {"type": "system", "subtype": HANDLED, "seq": seq}

    def ack(self, seq: int) -> None:
        """Tell the relay that every message up to `seq` is handled, so it
        forgets them. Written at once, never waiting: the hub calls it right
        after handling, before anything can stop it in between."""
        writer = self._writer
        if seq > self._acked and writer is not None and not writer.is_closing():
            writer.write(_line("ack", seq=seq))
            self._acked = seq

    async def close(self) -> None:
        """Let go, leaving what was not handled with the relay."""
        if self._writer is not None:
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
    to resume, and the `claude` the hub chose, with its version, if it chose
    one) and wait until it listens."""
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

    from usher.agent import Spawned, relay_options

    sock, spec = Path(sys.argv[1]), json.loads(sys.argv[2])

    async def no_prompt() -> AsyncIterator[dict[str, Any]]:
        return
        yield {}

    cli = SubprocessCLITransport(prompt=no_prompt(), options=relay_options(spec))
    version = spec.get("cli_version")  # of the `claude` at spec["cli"], as the hub found it
    spawned = Spawned.now(str(spec["model"]), version if isinstance(version, str) else None)
    asyncio.run(Relay(sock, cli, spawned=spawned.json()).run())


if __name__ == "__main__":
    main()
