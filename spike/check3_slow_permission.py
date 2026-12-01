"""Check 3: a permission callback that waits N seconds before allowing still
completes the turn. Usage: python check3_slow_permission.py <wait_seconds>"""

from __future__ import annotations

import asyncio
import sys
import time
from typing import Any

from claude_agent_sdk import ClaudeSDKClient
from claude_agent_sdk.types import PermissionResultAllow, ToolPermissionContext

from common import FIXTURE, log, make_options, run_turn, save_state, scrub_env, verdict


async def main() -> int:
    scrub_env()
    wait = float(sys.argv[1]) if len(sys.argv) > 1 else 615.0
    marker = FIXTURE / "slow-permission.marker"
    marker.unlink(missing_ok=True)
    calls: list[dict[str, Any]] = []

    async def can_use_tool(
        tool_name: str, tool_input: dict[str, Any], ctx: ToolPermissionContext
    ) -> PermissionResultAllow:
        entry: dict[str, Any] = {
            "tool": tool_name,
            "input": tool_input,
            "tool_use_id": ctx.tool_use_id,
            "decision_reason": ctx.decision_reason,
            "suggestions": [str(s) for s in ctx.suggestions],
            "started": time.time(),
        }
        calls.append(entry)
        log(f"can_use_tool: {tool_name} {tool_input}; sleeping {wait:.0f}s before allowing")
        try:
            await asyncio.sleep(wait)
        except asyncio.CancelledError:
            entry["cancelled_after_s"] = time.time() - entry["started"]
            log(f"can_use_tool CANCELLED after {entry['cancelled_after_s']:.1f}s (CLI gave up)")
            raise
        entry["answered_after_s"] = time.time() - entry["started"]
        log(f"can_use_tool: allowing after {entry['answered_after_s']:.1f}s")
        return PermissionResultAllow(updated_input=tool_input)

    prompt = (
        "Run exactly this Bash command and nothing else: touch slow-permission.marker "
        "When it has run, reply with the single word DONE."
    )
    t0 = time.time()
    async with ClaudeSDKClient(options=make_options(can_use_tool=can_use_tool)) as client:
        out = await run_turn(client, prompt)
    elapsed = time.time() - t0

    result = out["result"] or {}
    summary = {
        "wait_s": wait,
        "elapsed_s": elapsed,
        "callback_calls": calls,
        "marker_exists": marker.exists(),
        "result": result,
    }
    save_state(f"check3_wait{int(wait)}", summary)

    fired = len(calls) > 0
    answered = fired and "answered_after_s" in calls[0]
    ok = (
        answered
        and result.get("subtype") == "success"
        and not result.get("is_error")
        and marker.exists()
    )
    verdict(fired, "permission callback fired")
    verdict(answered, f"callback ran its full {wait:.0f}s wait and answered (not cancelled)")
    verdict(marker.exists(), "allowed command actually ran")
    verdict(ok, f"turn completed successfully after a {wait:.0f}s permission wait (total {elapsed:.0f}s)")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
