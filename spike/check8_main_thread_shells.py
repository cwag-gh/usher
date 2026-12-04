"""Check 8: the task frames for the main thread's own shells and monitors.
Logs every task frame the stream delivers, raw, to see whether a foreground
Bash call gets a `task_started`, and if so whether its end is reported; and
how a background shell and a Monitor start and end, with their `ambient` flag
and `background_tasks_changed` (docs/sdk-notes.md, Step 2 note 12).

Run from the repo root: uv run python spike/check8_main_thread_shells.py"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from claude_agent_sdk import ClaudeSDKClient, ResultMessage, SystemMessage
from claude_agent_sdk.types import PermissionResultAllow, ToolPermissionContext

from common import log, make_options, save_state, scrub_env

PROMPT = (
    "Do these three steps in order, then reply with exactly STARTED and end your turn. "
    "1. With the Bash tool in the foreground (run_in_background false), run "
    "`sleep 6; echo FG_DONE`. "
    "2. With the Bash tool and run_in_background set to true, start "
    "`sleep 30; echo BG_DONE`. Do not wait for it or check on it. "
    "3. With the Monitor tool, watch the command `sleep 12; echo MONITOR_EVENT`. "
    "Do not wait for it. "
    "Later you will be told about the monitor's event and about the background "
    "command finishing. For the monitor's event, reply with exactly SAW_EVENT. "
    "When the background command has finished, reply with exactly BG_FINISHED."
)
TIMEOUT = 240


async def allow(
    tool_name: str, tool_input: dict[str, Any], ctx: ToolPermissionContext
) -> PermissionResultAllow:
    log(f"allow {tool_name}: {json.dumps(tool_input)[:200]}")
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
                    log(f"system/{message.subtype}: {json.dumps(message.data, default=str)[:900]}")
                    frames.append({"subtype": message.subtype, "data": message.data})
                elif isinstance(message, ResultMessage):
                    log(f"RESULT origin={message.origin} text={message.result!r}")
                    frames.append(
                        {"subtype": "RESULT", "origin": message.origin, "text": message.result}
                    )
                    if message.result and "BG_FINISHED" in message.result:
                        return

        try:
            await asyncio.wait_for(read(), TIMEOUT)
        except TimeoutError:
            log("timed out")
    save_state("check8", {"frames": frames})
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
