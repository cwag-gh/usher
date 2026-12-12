"""Check 10: what an interrupt does in a session the SDK drives, as Usher's
Stop sends it (a plain `interrupt` control request, through
`ClaudeSDKClient`): the control response, the frames that follow, the
result's subtype, `terminal_reason` and `user_message_uuids`; what becomes of
a message sent while the turn ran; what becomes of background work, in a
turn and between turns; and whether the next message is answered with the
conversation intact (docs/sdk-notes.md, Step 2 note 18).

Run from the repo root: uv run python spike/check10_interrupt.py"""

from __future__ import annotations

import asyncio
import sys
import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeSDKClient,
    ResultMessage,
    SystemMessage,
    TaskStartedMessage,
    TextBlock,
    ToolUseBlock,
    UserMessage,
)
from claude_agent_sdk.types import PermissionResultAllow, ToolPermissionContext

from common import log, make_options, scrub_env

MODEL = "claude-haiku-5-5"  # the cheapest: what is checked is the CLI, not the model


def message(text: str) -> tuple[str, dict[str, Any]]:
    """A user message as Usher's `agent.user_message` makes it."""
    mid = str(uuid.uuid4())
    return mid, {
        "type": "user",
        "uuid": mid,
        "message": {"role": "user", "content": text},
        "parent_tool_use_id": None,
    }


async def one(m: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
    yield m


async def allow(
    tool_name: str, tool_input: dict[str, Any], ctx: ToolPermissionContext
) -> PermissionResultAllow:
    log(f"allow {tool_name}: {json.dumps(tool_input)[:200]}")
    return PermissionResultAllow(updated_input=tool_input)


async def send(client: ClaudeSDKClient, text: str) -> str:
    mid, m = message(text)
    log(f"send {text[:80]!r} as {mid}")
    await client.query(one(m))
    return mid


async def interrupt(client: ClaudeSDKClient) -> None:
    """The interrupt `ClaudeSDKClient.interrupt` sends, but keeping the
    response, which the client throws away."""
    query = client._query  # pyright: ignore[reportPrivateUsage]
    assert query is not None
    log("INTERRUPT")
    response = await query._send_control_request({"subtype": "interrupt"})  # pyright: ignore[reportPrivateUsage]
    log(f"interrupt response: {json.dumps(response, default=str)}")


def show(msg: object) -> None:
    if isinstance(msg, SystemMessage):
        if msg.subtype == "init":
            caps = msg.data.get("capabilities")
            log(f"system/init session={msg.data.get('session_id')} capabilities={caps}")
        else:
            log(f"system/{msg.subtype}: {json.dumps(msg.data, default=str)[:600]}")
    elif isinstance(msg, UserMessage):
        content = msg.content if isinstance(msg.content, str) else repr(msg.content)
        log(f"user (uuid {msg.uuid}): {content[:300]!r}")
    elif isinstance(msg, AssistantMessage):
        parts = [
            b.text if isinstance(b, TextBlock) else f"<{b.name} {json.dumps(b.input)[:120]}>"
            for b in msg.content
            if isinstance(b, TextBlock | ToolUseBlock)
        ]
        log(f"assistant (parent {msg.parent_tool_use_id}): {parts!r}")
    elif isinstance(msg, ResultMessage):
        log(
            f"RESULT subtype={msg.subtype} is_error={msg.is_error} result={msg.result!r} "
            f"terminal_reason={msg.terminal_reason} errors={msg.errors} "
            f"uuid={msg.user_message_uuid} uuids={msg.user_message_uuids} origin={msg.origin}"
        )
    else:
        log(f"other {type(msg).__name__}: {str(msg)[:300]}")


class Reader:
    """Reads every message, as Usher's session does, and lets a step wait
    for one."""

    def __init__(self, client: ClaudeSDKClient) -> None:
        self.client = client
        self.seen: list[object] = []
        self.changed = asyncio.Event()

    async def run(self) -> None:
        async for msg in self.client.receive_messages():
            show(msg)
            self.seen.append(msg)
            self.changed.set()

    async def wait_for(self, test: Any, timeout: float = 120.0) -> object:
        start = len(self.seen)

        async def find() -> object:
            i = start
            while True:
                while i < len(self.seen):
                    if test(self.seen[i]):
                        return self.seen[i]
                    i += 1
                self.changed.clear()
                await self.changed.wait()

        return await asyncio.wait_for(find(), timeout)

    async def quiet(self, seconds: float) -> None:
        log(f"(watching {seconds:.0f}s)")
        await asyncio.sleep(seconds)


def is_result(msg: object) -> bool:
    return isinstance(msg, ResultMessage)


def calls(name: str) -> Any:
    def test(msg: object) -> bool:
        return isinstance(msg, AssistantMessage) and any(
            isinstance(b, ToolUseBlock) and b.name == name for b in msg.content
        )

    return test


async def main() -> None:
    scrub_env()
    options = make_options(model=MODEL, can_use_tool=allow, permission_mode="default")
    async with ClaudeSDKClient(options=options) as client:
        reader = Reader(client)
        task = asyncio.create_task(reader.run())

        log("== A: the codeword, for later")
        await send(client, "Remember the codeword MARIGOLD for later. Reply with just OK.")
        await reader.wait_for(is_result)

        log("== B: stop a turn in a foreground tool call, with a second message sent meanwhile")
        await send(
            client,
            'With the Bash tool in the foreground, run `python3 -c "import time; time.sleep(40)"; echo SLEPT`, then reply SLEPT.',
        )
        await reader.wait_for(calls("Bash"))
        await asyncio.sleep(3)
        await send(client, "When you can, reply with just the word SECOND.")
        await asyncio.sleep(1)
        await interrupt(client)
        await reader.wait_for(is_result)
        await reader.quiet(20)  # does the second message run by itself?

        log("== C: stop a turn while the model writes")
        await send(client, "Write the numbers from 1 to 300, each on its own line, as words.")
        await asyncio.sleep(4)
        await interrupt(client)
        await reader.wait_for(is_result)
        await reader.quiet(5)

        log("== D: background work, then a stop between turns")
        await send(
            client,
            "Do two things, then reply with exactly STARTED and end your turn. "
            "1. With the Bash tool and run_in_background set to true, start "
            "`sleep 90; echo BG_DONE`. "
            "2. With the Agent tool and run_in_background set to true, start a "
            'general-purpose agent whose task is: run `python3 -c "import time; time.sleep(90)"` with the Bash tool '
            "in the foreground, then reply DONE. "
            "Do not wait for either.",
        )
        await reader.wait_for(is_result)
        await asyncio.sleep(5)
        await interrupt(client)
        await reader.quiet(25)

        log("== E: background work, then a stop in a turn")
        await send(
            client,
            "With the Bash tool and run_in_background set to true, start "
            "`sleep 120; echo BG2_DONE`. Then, with the Bash tool in the foreground, "
            'run `python3 -c "import time; time.sleep(40)"`. Then reply DONE.',
        )
        await reader.wait_for(calls("Bash"))
        await asyncio.sleep(8)
        await interrupt(client)
        await reader.wait_for(is_result)
        await reader.quiet(15)

        log("== F: stop with nothing under way")
        await interrupt(client)
        await reader.quiet(8)

        log("== G: the conversation goes on")
        await send(
            client,
            "Which codeword did I ask you to remember, and which of my requests were cut "
            "short? Reply in two short lines.",
        )
        await reader.wait_for(is_result)
        task.cancel()


async def shells() -> None:
    """H: a stop between turns leaves a background shell running (D), so
    Usher's Stop also stops each task still running: what `stop_task` does
    to a main-thread shell, and whether its end wakes the agent."""
    scrub_env()
    options = make_options(model=MODEL, can_use_tool=allow, permission_mode="default")
    async with ClaudeSDKClient(options=options) as client:
        reader = Reader(client)
        task = asyncio.create_task(reader.run())
        log("== H: a background shell, then a stop between turns that stops it too")
        await send(
            client,
            "With the Bash tool and run_in_background set to true, start "
            "`sleep 120; echo BG3_DONE`. Do not wait for it: reply with exactly STARTED "
            "and end your turn. When it finishes later, reply with exactly BG3_FINISHED.",
        )
        started = await reader.wait_for(lambda m: isinstance(m, TaskStartedMessage))
        await reader.wait_for(is_result)
        await asyncio.sleep(3)
        await interrupt(client)
        assert isinstance(started, TaskStartedMessage)
        log(f"STOP_TASK {started.task_id}")
        await client.stop_task(started.task_id)
        log("stop_task answered")
        await reader.quiet(20)  # does its end start a turn?
        await send(client, "Did the background command finish? Reply in one short line.")
        await reader.wait_for(is_result)
        task.cancel()


asyncio.run(shells() if "--shells" in sys.argv else main())
