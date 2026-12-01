"""Check 1: a session started in a project directory answers a prompt and has
loaded that project's CLAUDE.md (plus, noted: project permission rules and skills).

Also plants a random number for check 2 to recall after a resume.
"""

from __future__ import annotations

import asyncio
import random
import re
from pathlib import Path
from typing import Any

from claude_agent_sdk import ClaudeSDKClient
from claude_agent_sdk.types import PermissionResultAllow, ToolPermissionContext

from common import FIXTURE, log, make_options, run_turn, save_state, scrub_env, verdict

CODEWORD = "TANGERINE-PELICAN-7351"


async def main() -> int:
    scrub_env()
    marker = FIXTURE / "rule-allowed.marker"
    marker.unlink(missing_ok=True)
    nonce = str(random.randint(10_000_000, 99_999_999))
    callback_calls: list[dict[str, Any]] = []

    async def can_use_tool(
        tool_name: str, tool_input: dict[str, Any], ctx: ToolPermissionContext
    ) -> PermissionResultAllow:
        log(f"can_use_tool: {tool_name} {tool_input} reason={ctx.decision_reason!r}")
        callback_calls.append({"tool": tool_name, "input": tool_input})
        return PermissionResultAllow(updated_input=tool_input)

    prompt = (
        "Do three things. "
        "1) Look up the project codeword from your project instructions (do not search files; you should already know it). "
        "2) Run exactly this Bash command and nothing else: touch rule-allowed.marker "
        f"3) Remember this number for later in our conversation: {nonce}. "
        "Then reply with one line in the form CODEWORD=<codeword>; NUMBER=<number>."
    )

    async with ClaudeSDKClient(options=make_options(can_use_tool=can_use_tool)) as client:
        out = await run_turn(client, prompt)

    init = out["init"] or {}
    result = out["result"] or {}
    text = result.get("text") or ""
    session_id = result.get("session_id")
    sanitized = re.sub(r"[^a-zA-Z0-9]", "-", str(FIXTURE))
    transcript = Path.home() / ".claude" / "projects" / sanitized / f"{session_id}.jsonl"

    summary = {
        "nonce": nonce,
        "session_id": session_id,
        "init_session_id": init.get("session_id"),
        "init_cwd": init.get("cwd"),
        "init_model": init.get("model"),
        "init_permissionMode": init.get("permissionMode"),
        "init_apiKeySource": init.get("apiKeySource"),
        "init_claude_code_version": init.get("claude_code_version"),
        "init_skills": init.get("skills"),
        "result_subtype": result.get("subtype"),
        "result_text": text,
        "tool_uses": out["tool_uses"],
        "callback_calls": callback_calls,
        "marker_exists": marker.exists(),
        "transcript_path": str(transcript),
        "transcript_exists": transcript.exists(),
        "cost_usd": result.get("total_cost_usd"),
    }
    save_state("check1", summary)

    ok_answer = result.get("subtype") == "success" and not result.get("is_error")
    ok_codeword = CODEWORD in text
    ok_rules = marker.exists() and not any(
        "rule-allowed.marker" in str(c["input"]) for c in callback_calls
    )
    ok_skill = "spike-fixture-skill" in (init.get("skills") or [])
    verdict(ok_answer, "session answered the prompt")
    verdict(ok_codeword, "answer contains the codeword that only the project CLAUDE.md holds")
    verdict(ok_rules, "(noted) project allow rule ran the command without asking the callback")
    verdict(ok_skill, "(noted) project skill listed in init")
    verdict(init.get("session_id") == session_id, "(noted) init session_id == ResultMessage.session_id")
    verdict(transcript.exists(), f"(noted) transcript at {transcript}")
    return 0 if (ok_answer and ok_codeword) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
