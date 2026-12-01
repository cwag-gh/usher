"""Noted check: "always allow" = allow with the CLI's addRules suggestion.
Session A answers the callback with updated_permissions; session B (fresh
session, same project) must then run the same command without asking."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from claude_agent_sdk import ClaudeSDKClient
from claude_agent_sdk.types import PermissionResultAllow, ToolPermissionContext

from common import FIXTURE, log, make_options, run_turn, save_state, scrub_env, verdict

COMMAND = "touch always-allow.marker"


async def main() -> int:
    scrub_env()
    marker = FIXTURE / "always-allow.marker"
    # localSettings resolves to the enclosing git repo's root, which for this
    # fixture is the usher repo itself, not fixture/.
    local_settings = FIXTURE.parent.parent / ".claude" / "settings.local.json"
    if local_settings.exists():
        raise SystemExit(f"{local_settings} already exists; refusing to overwrite it")
    calls: dict[str, list[dict[str, Any]]] = {"a": [], "b": []}

    def make_callback(which: str):
        async def can_use_tool(
            tool_name: str, tool_input: dict[str, Any], ctx: ToolPermissionContext
        ) -> PermissionResultAllow:
            rules = [s for s in ctx.suggestions if s.type == "addRules"]
            log(f"[{which}] can_use_tool: {tool_name} {tool_input}; always-allow via {rules}")
            calls[which].append({"tool": tool_name, "input": tool_input, "rules": [str(r) for r in rules]})
            return PermissionResultAllow(updated_input=tool_input, updated_permissions=rules)

        return can_use_tool

    prompt = f"Run exactly this Bash command and nothing else: {COMMAND} When it has run, reply with the single word DONE."

    marker.unlink(missing_ok=True)
    async with ClaudeSDKClient(options=make_options(can_use_tool=make_callback("a"))) as client:
        a = await run_turn(client, prompt)
    a_ran = marker.exists()
    saved = local_settings.read_text() if local_settings.exists() else None
    log(f"settings.local.json after A: {saved}")

    marker.unlink(missing_ok=True)
    async with ClaudeSDKClient(options=make_options(can_use_tool=make_callback("b"))) as client:
        b = await run_turn(client, prompt)
    b_ran = marker.exists()
    local_settings.unlink(missing_ok=True)
    try:
        local_settings.parent.rmdir()
    except OSError:
        pass
    log(f"removed {local_settings}")

    save_state(
        "check5",
        {
            "calls": calls,
            "saved_local_settings": json.loads(saved) if saved else None,
            "a_ran": a_ran,
            "b_ran": b_ran,
            "a_session": (a["result"] or {}).get("session_id"),
            "b_session": (b["result"] or {}).get("session_id"),
        },
    )
    verdict(len(calls["a"]) == 1 and a_ran, "session A asked once and ran the command")
    verdict(saved is not None and COMMAND in saved, "rule persisted to .claude/settings.local.json")
    verdict(len(calls["b"]) == 0 and b_ran, "fresh session B ran it without asking (local settings loaded by default)")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
