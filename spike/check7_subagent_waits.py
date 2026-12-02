"""Check 7: a background subagent that ends its turn while a shell it started
still runs. Logs every task frame the stream delivers, raw, to see how the CLI
reports such an agent: its interim notification, its child shell's
parent_task_id, and the run that resumes it when the shell ends.

Run from the repo root: uv run python spike/check7_subagent_waits.py"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from claude_agent_sdk import ClaudeSDKClient, ResultMessage, SystemMessage
from claude_agent_sdk.types import PermissionResultAllow, ToolPermissionContext

from common import log, make_options, save_state, scrub_env

PROMPT = (
    "Use the Agent tool with run_in_background set to true and subagent_type "
    "general-purpose, description 'Wait for sleep'. Give it exactly this prompt: "
    "'Start the shell command `sleep 25; echo SHELL_DONE` with the Bash tool and "
    "run_in_background set to true. Then end your turn at once: do not wait for "
    "it, do not check on it, do not use Monitor. When you are told the command "
    "has finished, reply with exactly SUBAGENT_DONE.' "
    "After launching it, reply with exactly STARTED and end your turn. When the "
    "agent's final report arrives, reply with exactly the word it reported."
)
TIMEOUT = 240


async def allow(
    tool_name: str, tool_input: dict[str, Any], ctx: ToolPermissionContext
) -> PermissionResultAllow:
    return PermissionResultAllow(updated_input=tool_input)


async def main() -> int:
    scrub_env()
    frames: list[dict[str, Any]] = []
    options = make_options(can_use_tool=allow, permission_mode="default")
    async with ClaudeSDKClient(options=options) as client:
        await client.query(PROMPT)

        async def read() -> None:
            async for message in client.receive_messages():
                if isinstance(message, SystemMessage):
                    if message.subtype == "init":
                        continue
                    log(f"system/{message.subtype}: {json.dumps(message.data, default=str)[:700]}")
                    frames.append({"subtype": message.subtype, "data": message.data})
                elif isinstance(message, ResultMessage):
                    log(f"RESULT origin={message.origin} text={message.result!r}")
                    frames.append(
                        {"subtype": "RESULT", "origin": message.origin, "text": message.result}
                    )
                    if message.result and "SUBAGENT_DONE" in message.result:
                        return

        try:
            await asyncio.wait_for(read(), TIMEOUT)
        except TimeoutError:
            log("timed out")
    save_state("check7", {"frames": frames})
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
