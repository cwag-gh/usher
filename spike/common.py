"""Shared helpers for the Step 0 spike scripts. Throwaway code."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from claude_agent_sdk.types import (
    PermissionResultAllow,
    PermissionResultDeny,
    ToolPermissionContext,
)

SPIKE_DIR = Path(__file__).resolve().parent
# SPIKE_FIXTURE runs the checks on a copy, such as one in a scratch git repo:
# check 5's rule lands at the enclosing repo's root (two folders up, as
# here). Check 6 makes a repo of its own, with no remote, whatever this is.
FIXTURE = Path(os.environ.get("SPIKE_FIXTURE") or SPIKE_DIR / "fixture")
STATE = SPIKE_DIR / "state"
MODEL = os.environ.get("SPIKE_MODEL", "opus")  # Usher's default (config.DEFAULT_MODEL)


def chosen_cli() -> Path | None:
    """The `claude` Usher's hub would choose (usher.cli), when the checks run
    in Usher's own environment (from the repo root: `uv run python
    spike/checkN.py`); otherwise None, the SDK's own choice."""
    try:
        from usher.cli import Choice
    except ImportError:
        return None
    choice = Choice.now()
    print(f"[spike] Claude Code: {choice.chosen}", flush=True)
    return choice.path


# SPIKE_CLI runs them on another `claude`, such as an older one to compare.
CLI_PATH = Path(os.environ["SPIKE_CLI"]) if os.environ.get("SPIKE_CLI") else chosen_cli()

CanUseTool = Callable[
    [str, dict[str, Any], ToolPermissionContext],
    Awaitable[PermissionResultAllow | PermissionResultDeny],
]

_T0 = time.monotonic()


def log(msg: str) -> None:
    stamp = time.strftime("%H:%M:%S")
    print(f"[{stamp} +{time.monotonic() - _T0:7.1f}s] {msg}", flush=True)


def scrub_env() -> None:
    """Drop CLAUDE_* variables inherited from the Claude Code session running
    this spike, so the SDK's CLI child behaves as it would under a hub started
    from a plain terminal. The SDK itself only strips CLAUDECODE."""
    for key in list(os.environ):
        if key.startswith("CLAUDE") or key.startswith("CLAUDECODE"):
            del os.environ[key]


def make_options(**overrides: Any) -> ClaudeAgentOptions:
    base: dict[str, Any] = {
        "cli_path": CLI_PATH,
        "cwd": str(FIXTURE),
        "model": MODEL,
        # Pinned so checks 1-5 exercise the callback; user settings would give
        # auto. check6 overrides this. See docs/sdk-notes.md, note 1.
        "permission_mode": "default",
        "stderr": lambda line: log(f"stderr: {line.rstrip()}"),
    }
    base.update(overrides)
    return ClaudeAgentOptions(**base)


async def run_turn(client: ClaudeSDKClient, prompt: str) -> dict[str, Any]:
    """Send one prompt and collect everything up to the ResultMessage."""
    log(f"query: {prompt!r}")
    await client.query(prompt)
    out: dict[str, Any] = {"init": None, "result": None, "tool_uses": [], "tool_results": [], "texts": []}
    async for message in client.receive_response():
        if isinstance(message, SystemMessage):
            log(f"system/{message.subtype}")
            if message.subtype == "init":
                out["init"] = message.data
            else:
                log(f"system data: {json.dumps(message.data, default=str)[:400]}")
                out.setdefault("system", []).append({"subtype": message.subtype, "data": message.data})
        elif isinstance(message, AssistantMessage):
            for block in message.content:
                if isinstance(block, TextBlock):
                    log(f"assistant text: {block.text!r}")
                    out["texts"].append(block.text)
                elif isinstance(block, ToolUseBlock):
                    log(f"assistant tool_use: {block.name} {json.dumps(block.input)}")
                    out["tool_uses"].append({"name": block.name, "input": block.input})
        elif isinstance(message, UserMessage):
            if isinstance(message.content, list):
                for block in message.content:
                    if isinstance(block, ToolResultBlock):
                        log(f"tool_result: is_error={block.is_error} {str(block.content)[:200]!r}")
                        out["tool_results"].append(
                            {"is_error": block.is_error, "content": str(block.content)}
                        )
        elif isinstance(message, ResultMessage):
            log(
                f"result: subtype={message.subtype} is_error={message.is_error} "
                f"session_id={message.session_id} turns={message.num_turns} "
                f"cost={message.total_cost_usd} stop_reason={message.stop_reason}"
            )
            out["result"] = {
                "subtype": message.subtype,
                "is_error": message.is_error,
                "session_id": message.session_id,
                "text": message.result,
                "num_turns": message.num_turns,
                "duration_ms": message.duration_ms,
                "total_cost_usd": message.total_cost_usd,
                "permission_denials": message.permission_denials,
                "terminal_reason": getattr(message, "terminal_reason", None),
            }
        else:
            log(f"other message: {type(message).__name__}")
    return out


def save_state(name: str, data: dict[str, Any]) -> Path:
    STATE.mkdir(exist_ok=True)
    path = STATE / f"{name}.json"
    path.write_text(json.dumps(data, indent=2, default=str))
    log(f"wrote {path}")
    return path


def load_state(name: str) -> dict[str, Any]:
    return json.loads((STATE / f"{name}.json").read_text())


def verdict(ok: bool, label: str) -> None:
    log(f"{'PASS' if ok else 'FAIL'}: {label}")
