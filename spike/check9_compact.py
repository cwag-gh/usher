"""Check 9: what `/compact`, sent as a user message the way Usher sends its
messages (a dict with its own uuid, through `ClaudeSDKClient.query`), does
in a session the SDK drives: which frames come back, whether the result
names the message, what its text is, and whether the session still knows
what it was told before (docs/sdk-notes.md, Step 2 note 17).

Run from the repo root: uv run python spike/check9_compact.py"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeSDKClient,
    ResultMessage,
    SystemMessage,
    TextBlock,
    UserMessage,
)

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


async def turn(client: ClaudeSDKClient, text: str) -> None:
    mid, m = message(text)
    log(f"send {text!r} as {mid}")
    await client.query(one(m))
    async for msg in client.receive_response():
        if isinstance(msg, SystemMessage):
            log(f"system/{msg.subtype}: {json.dumps(msg.data, default=str)[:700]}")
        elif isinstance(msg, UserMessage):
            content = msg.content if isinstance(msg.content, str) else repr(msg.content)
            log(f"user (uuid {getattr(msg, 'uuid', None)}): {content[:300]!r}")
        elif isinstance(msg, AssistantMessage):
            texts = [b.text for b in msg.content if isinstance(b, TextBlock)]
            log(f"assistant: {texts!r} usage={getattr(msg, 'usage', None)}")
        elif isinstance(msg, ResultMessage):
            log(
                f"RESULT subtype={msg.subtype} is_error={msg.is_error} result={msg.result!r} "
                f"answers_this={mid in (msg.user_message_uuids or [])} "
                f"uuids={msg.user_message_uuids} origin={msg.origin} usage={msg.usage}"
            )
        else:
            log(f"other {type(msg).__name__}: {str(msg)[:300]}")


async def main() -> None:
    scrub_env()
    options = make_options(model=MODEL, permission_mode="default")
    async with ClaudeSDKClient(options=options) as client:
        await turn(client, "Remember the word PERIWINKLE for later. Reply with just OK.")
        await turn(client, "/compact")
        await turn(client, "Which word did I ask you to remember? Reply with just the word.")


asyncio.run(main())
