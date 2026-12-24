"""The relay that keeps a session going while no hub is attached, driven over a
real unix socket with a fake `claude` in place of the CLI."""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import SystemMessage

from usher import relay
from usher.relay import Relay, RelayTransport

from conftest import FakeCLI

pytestmark = pytest.mark.anyio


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


class Hub:
    """A hub's side of the relay, as the SDK and `SdkSession` use it: each
    message, then the marker that it was handled, which acknowledges it."""

    def __init__(self, transport: RelayTransport) -> None:
        self.transport = transport
        self.says = transport.read_messages()

    async def take(self, handle: bool = True) -> dict[str, Any]:
        """The next message; handled, it is acknowledged once its marker comes."""
        message = await anext(self.says)
        marker = await anext(self.says)
        assert marker["subtype"] == relay.HANDLED
        if handle:
            self.transport.ack(marker["seq"])
        return message


async def attach(sock: Path) -> tuple[RelayTransport, Hub]:
    transport = RelayTransport(sock)
    await transport.connect()
    return transport, Hub(transport)


def line(message: dict[str, Any]) -> str:
    return json.dumps(message) + "\n"


INITIALIZE = {"type": "control_request", "request_id": "i1", "request": {"subtype": "initialize"}}
GO = {"type": "user", "message": {"role": "user", "content": "go"}}


def state(name: str) -> dict[str, Any]:
    return {"type": "system", "subtype": "session_state_changed", "state": name}


async def test_a_hub_goes_and_the_next_takes_up_the_session(sock: Path) -> None:
    cli, task = await running(sock)
    a, a_hub = await attach(sock)
    assert a.hello["state"] == {}
    assert a.hello["version"] == relay.VERSION
    await a.write(line(INITIALIZE))
    assert (await a_hub.take())["type"] == "control_response"
    await a.write(line(GO))
    assert (await a_hub.take())["result"] == "echo: go"
    await a.save({"pending": "m2"})
    await a.close()

    # With no hub attached, `claude` goes on: a turn of its own.
    cli.say({"type": "result", "result": "The background shell finished."})
    await asyncio.sleep(0.05)

    b, b_hub = await attach(sock)
    assert b.hello["state"] == {"pending": "m2"}  # what A left for the next hub
    assert await b_hub.take() == {"type": "result", "result": "The background shell finished."}
    # B repeats the SDK's initialize; the relay answers it, `claude` never sees it.
    await b.write(line({**INITIALIZE, "request_id": "i2"}))
    answer = await anext(b_hub.says)
    assert answer["response"]["request_id"] == "i2"
    assert [m.get("request", {}).get("subtype") for m in cli.got].count("initialize") == 1
    await b.close()
    await cli.close()
    await task


async def test_the_hello_says_what_claude_was_started_with(sock: Path) -> None:
    """So a hub can tell a `claude` with an old prompt or another model; a
    relay not told says nothing, as one from before it said."""
    cli = FakeCLI()
    spawned = {"prompt": "0123456789ab", "model": "claude-opus-5-5"}
    task = asyncio.create_task(Relay(sock, cli, spawned=spawned).run())
    for _ in range(100):
        if await asyncio.to_thread(sock.exists):
            break
        await asyncio.sleep(0.01)
    transport, _ = await attach(sock)
    assert transport.hello["spawned"] == spawned
    assert transport.hello["version"] == 3
    await transport.close()
    await cli.close()
    await task

    cli, task = await running(sock)
    transport, _ = await attach(sock)
    assert transport.hello["spawned"] is None
    await transport.close()
    await cli.close()
    await task


async def test_what_a_hub_did_not_handle_goes_to_the_next(sock: Path) -> None:
    """Said in the moment a hub went away: written to it, perhaps taken by the
    SDK, but never handled, so never acknowledged. The next hub gets it."""
    cli, task = await running(sock)
    a, a_hub = await attach(sock)
    cli.say({"type": "result", "result": "first"})
    assert await a_hub.take() == {"type": "result", "result": "first"}
    cli.say({"type": "result", "result": "second"})
    assert await a_hub.take(handle=False) == {"type": "result", "result": "second"}
    cli.say({"type": "result", "result": "third"})  # A never reads this one
    await asyncio.sleep(0.05)
    await a.close()
    await asyncio.sleep(0.05)

    b, b_hub = await attach(sock)
    assert await b_hub.take() == {"type": "result", "result": "second"}
    assert await b_hub.take() == {"type": "result", "result": "third"}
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
    a, a_hub = await attach(sock)
    cli.say(question)
    assert await a_hub.take(handle=False) == question
    await a.close()  # gone without an answer
    await asyncio.sleep(0.05)

    b, b_hub = await attach(sock)
    assert await b_hub.take(handle=False) == question
    answer = {"subtype": "success", "request_id": "q1", "response": {"behavior": "allow"}}
    await b.write(line({"type": "control_response", "response": answer}))
    await asyncio.sleep(0.05)
    assert cli.got[-1]["response"]["request_id"] == "q1"
    await b.close()  # answered, though never acknowledged
    await asyncio.sleep(0.05)

    c, c_hub = await attach(sock)
    cli.say({"type": "result", "result": "done"})
    assert await c_hub.take() == {"type": "result", "result": "done"}  # not q1 again
    await c.close()
    await cli.close()
    await task


async def test_the_relay_says_whether_an_answer_is_still_to_come(sock: Path) -> None:
    """For a hub that takes up a session it was waiting on: if nothing is
    under way, the message it waits on never reached `claude`."""
    cli, task = await running(sock)
    cli.answers = False

    async def under_way() -> bool:
        transport, _ = await attach(sock)
        await transport.close()
        return transport.hello["under_way"]

    assert await under_way() is False  # never sent a message: it has said no state yet
    cli.say(state("idle"))
    await asyncio.sleep(0.05)
    assert await under_way() is False

    a, _ = await attach(sock)
    await a.write(line(GO))  # written, not yet taken up
    await asyncio.sleep(0.05)
    await a.close()
    assert await under_way() is True
    cli.say(state("running"))
    await asyncio.sleep(0.05)
    assert await under_way() is True
    cli.say(state("idle"))  # some CLIs say so just before the result
    await asyncio.sleep(0.05)
    assert await under_way() is True
    cli.say({"type": "result", "result": "the answer"})
    await asyncio.sleep(0.05)
    assert await under_way() is True  # its result waits for a hub

    b, b_hub = await attach(sock)
    states = [(await b_hub.take())["state"] for _ in range(3)]  # none acknowledged yet
    assert states == ["idle", "running", "idle"]
    assert await b_hub.take() == {"type": "result", "result": "the answer"}
    await asyncio.sleep(0.05)
    await b.close()
    assert await under_way() is False
    await cli.close()
    await task


async def test_a_probe_takes_nothing_and_stop_ends_it(sock: Path) -> None:
    cli, task = await running(sock)
    cli.say({"type": "result", "result": "kept"})
    await asyncio.sleep(0.05)
    assert await asyncio.to_thread(relay.probe, sock)
    a, a_hub = await attach(sock)
    assert await a_hub.take() == {"type": "result", "result": "kept"}
    await a.close()

    await asyncio.to_thread(relay.stop, sock)
    await asyncio.wait_for(task, 5)
    assert cli.closed
    assert not await asyncio.to_thread(sock.exists)
    assert not await asyncio.to_thread(relay.probe, sock)


async def test_the_end_of_claude_ends_the_hubs_stream(sock: Path) -> None:
    cli, task = await running(sock)
    a, a_hub = await attach(sock)
    await cli.close()  # `claude` exits
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(anext(a_hub.says), 5)
    await task
    await a.close()


def test_the_marker_is_known_only_for_what_it_is() -> None:
    assert relay.handled(SystemMessage(subtype=relay.HANDLED, data={"seq": 4})) == 4
    assert relay.handled(SystemMessage(subtype="init", data={"seq": 4})) is None
    assert relay.handled({"type": "system", "subtype": relay.HANDLED, "seq": 4}) is None


def test_each_database_has_its_relays_and_each_folder_its_socket(tmp_path: Path) -> None:
    home = relay.home_for(tmp_path / "usher.db")
    assert home != relay.home_for(tmp_path / "other.db")  # a preview never takes the hub's
    sock = relay.socket_for(home, Path("/Users/me/dev/project"))
    assert sock != relay.socket_for(home, Path("/Users/me/dev/project_worktrees/fix"))
    assert len(str(sock)) < 100
