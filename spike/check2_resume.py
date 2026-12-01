"""Check 2: a session is resumed by id from a new process and remembers the
earlier exchange. Run after check1_claude_md.py, as a separate process."""

from __future__ import annotations

import asyncio
import os

from claude_agent_sdk import ClaudeSDKClient

from common import load_state, log, make_options, run_turn, save_state, scrub_env, verdict


async def main() -> int:
    scrub_env()
    first = load_state("check1")
    session_id = first["session_id"]
    nonce = first["nonce"]
    log(f"pid={os.getpid()} resuming session {session_id}")

    prompt = (
        "Earlier in this conversation I asked you to remember a number. "
        "Reply with only that number, or UNKNOWN if you have no record of it."
    )
    async with ClaudeSDKClient(options=make_options(resume=session_id)) as client:
        out = await run_turn(client, prompt)

    result = out["result"] or {}
    text = result.get("text") or ""
    init = out["init"] or {}
    summary = {
        "resumed_from": session_id,
        "init_session_id": init.get("session_id"),
        "result_session_id": result.get("session_id"),
        "result_text": text,
        "expected_nonce": nonce,
        "cost_usd": result.get("total_cost_usd"),
    }
    save_state("check2", summary)

    ok = nonce in text
    verdict(ok, "resumed session recalled the number from the first process")
    verdict(result.get("session_id") == session_id, "(noted) session id unchanged after resume")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
