"""The relay that keeps a session going while no hub is attached, driven over a
real unix socket with a fake `claude` in place of the CLI."""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest

from usher import relay
from usher.relay import Relay, RelayTransport

pytestmark = pytest.mark.anyio


class FakeCLI(relay.Transport):
    """Answers initialize and every user message; says more when told to."""

    def __init__(self) -> None:
        self.out: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self.got: list[dict[str, Any]] = []
        self.closed = False

    def say(self, message: dict[str, Any]) -> None:
        self.out.put_nowait(message)

    async def connect(self) -> None:
        pass

    async def write(self, data: str) -> None:
        message = json.loads(data)
        self.got.append(message)
        if message.get("type") == "control_request":
            reply: dict[str, Any] = {
                "subtype": "success",
                "request_id": message["request_id"],
                "response": {},
            }
            self.say({"type": "control_response", "response": reply})
        elif message.get("type") == "user":
            self.say({"type": "result", "result": f"echo: {message['message']['content']}"})

    async def read_messages(self) -> AsyncIterator[dict[str, Any]]:
        while (message := await self.out.get()) is not None:
            yield message

    async def close(self) -> None:
        self.closed = True
        self.out.put_nowait(None)

    def is_ready(self) -> bool:
        return not self.closed

    async def end_input(self) -> None:
        pass


@pytest.fixture
def sock() -> Iterator[Path]:
    """A short path: a unix socket's has a limit of about 100 bytes."""
    folder = Path(tempfile.mkdtemp(prefix="ur", dir="/tmp"))
    yield folder / "s.sock"
    shutil.rmtree(folder, ignore_errors=True)


async def running(sock: Path) -> tuple[FakeCLI, asyncio.Task[None]]:
    cli = FakeCLI()
    task = asyncio.create_task(Relay(sock, cli).run())
    for _ in range(100):
        if await asyncio.to_thread(sock.exists):
            break
        await asyncio.sleep(0.01)
    return cli, task


async def attach(sock: Path) -> tuple[RelayTransport, AsyncIterator[dict[str, Any]]]:
    hub = RelayTransport(sock)
    await hub.connect()
    return hub, hub.read_messages()


def line(message: dict[str, Any]) -> str:
    return json.dumps(message) + "\n"


INITIALIZE = {"type": "control_request", "request_id": "i1", "request": {"subtype": "initialize"}}


async def test_a_hub_goes_and_the_next_takes_up_the_session(sock: Path) -> None:
    cli, task = await running(sock)
    a, a_says = await attach(sock)
    assert a.hello["state"] == {}
    await a.write(line(INITIALIZE))
    assert (await anext(a_says))["type"] == "control_response"
    await a.write(line({"type": "user", "message": {"role": "user", "content": "go"}}))
    assert await anext(a_says) == {"type": "result", "result": "echo: go"}
    await a.save({"pending": "m2"})
    await a.close()

    # With no hub attached, `claude` goes on: a turn of its own.
    cli.say({"type": "result", "result": "The background shell finished."})
    await asyncio.sleep(0.05)

    b, b_says = await attach(sock)
    assert b.hello["state"] == {"pending": "m2"}  # what A left for the next hub
    assert await anext(b_says) == {"type": "result", "result": "The background shell finished."}
    # B repeats the SDK's initialize; the relay answers it, `claude` never sees it.
    await b.write(line({**INITIALIZE, "request_id": "i2"}))
    answer = await anext(b_says)
    assert answer["response"]["request_id"] == "i2"
    assert [m.get("request", {}).get("subtype") for m in cli.got].count("initialize") == 1
    await b.close()
    await cli.close()
    await task


async def test_what_a_hub_did_not_take_goes_to_the_next(sock: Path) -> None:
    """Said in the moment a hub went away: written to it, never taken, so
    never acknowledged. The next hub gets it."""
    cli, task = await running(sock)
    a, a_says = await attach(sock)
    cli.say({"type": "result", "result": "first"})
    assert await anext(a_says) == {"type": "result", "result": "first"}
    cli.say({"type": "result", "result": "second"})  # A never reads this one
    await asyncio.sleep(0.05)
    await a.close()  # acknowledges "first", the one it took
    await asyncio.sleep(0.05)

    b, b_says = await attach(sock)
    assert await anext(b_says) == {"type": "result", "result": "second"}
    await b.close()
    await cli.close()
    await task


async def test_a_question_no_hub_answered_is_asked_again(sock: Path) -> None:
    cli, task = await running(sock)
    question = {
        "type": "control_request",
        "request_id": "q1",
        "request": {"subtype": "can_use_tool"},
    }
    a, a_says = await attach(sock)
    cli.say(question)
    assert await anext(a_says) == question
    await a.close()  # gone without an answer
    await asyncio.sleep(0.05)

    b, b_says = await attach(sock)
    assert await anext(b_says) == question
    answer = {"subtype": "success", "request_id": "q1", "response": {"behavior": "allow"}}
    await b.write(line({"type": "control_response", "response": answer}))
    await asyncio.sleep(0.05)
    assert cli.got[-1]["response"]["request_id"] == "q1"
    await b.close()
    await asyncio.sleep(0.05)

    c, c_says = await attach(sock)
    cli.say({"type": "result", "result": "done"})
    assert await anext(c_says) == {"type": "result", "result": "done"}  # not q1 again
    await c.close()
    await cli.close()
    await task


async def test_a_probe_takes_nothing_and_stop_ends_it(sock: Path) -> None:
    cli, task = await running(sock)
    cli.say({"type": "result", "result": "kept"})
    await asyncio.sleep(0.05)
    assert await asyncio.to_thread(relay.probe, sock)
    a, a_says = await attach(sock)
    assert await anext(a_says) == {"type": "result", "result": "kept"}
    await a.close()

    await asyncio.to_thread(relay.stop, sock)
    await asyncio.wait_for(task, 5)
    assert cli.closed
    assert not await asyncio.to_thread(sock.exists)
    assert not await asyncio.to_thread(relay.probe, sock)


async def test_the_end_of_claude_ends_the_hubs_stream(sock: Path) -> None:
    cli, task = await running(sock)
    a, a_says = await attach(sock)
    await cli.close()  # `claude` exits
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(anext(a_says), 5)
    await task
    await a.close()


def test_each_database_has_its_relays_and_each_folder_its_socket(tmp_path: Path) -> None:
    home = relay.home_for(tmp_path / "usher.db")
    assert home != relay.home_for(tmp_path / "other.db")  # a preview never takes the hub's
    sock = relay.socket_for(home, Path("/Users/me/dev/project"))
    assert sock != relay.socket_for(home, Path("/Users/me/dev/project_worktrees/fix"))
    assert len(str(sock)) < 100
