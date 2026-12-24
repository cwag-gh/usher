"""Check 11: a session whose conversation began under an older version of
Usher's prompt, as one a relay keeps through an update does, taken up by a
new hub, through Usher's own `SdkSession` and relays (docs/sdk-notes.md,
Step 2 note 21).

1. A relay in this process starts `claude` with an old prompt: Usher's, plus
   a line asking for KIWI at the end of every reply. It reports no prompt
   version, as a relay from before versions does. The session is told a
   number; its reply should end with KIWI.
2. The hub lets go (an update), and a new hub's session takes it up and
   calls `refresh`: the old relay ends, and `relay.start` starts a real one
   (`python -m usher.relay`), which starts `claude` with the current prompt,
   resuming the session.
3. The next message: the CLI still sends the system prompt it recorded, so
   the reply should know the number and still end with KIWI.
4. `/compact`, as Usher's idle compaction sends it, and a message after: the
   CLI records the prompt anew, from the new `claude`'s (its next
   `prompt_snapshot` in the transcript has no KIWI). On 2026-12-23 the reply
   knew the number and still ended with KIWI: the summary had carried the
   old instruction on.

Run from the repo root: uv run python spike/check11_new_prompt.py [model]"""

from __future__ import annotations

import asyncio
import dataclasses
import shutil
import sys
import tempfile
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
from claude_agent_sdk.types import SystemPromptPreset

from usher import agent, relay
from usher.agent import PROMPT_VERSION, PermissionAsk, SdkSession, SessionSpec, TurnResult
from usher.cards import Permission
from usher.cli import Choice

from common import log

# The cheapest by default; give another as the first argument.
MODEL = sys.argv[1] if len(sys.argv) > 1 else "claude-haiku-5-5"
OLD = agent.USHER_PROMPT + "- End every reply with the word KIWI, on a line of its own.\n"
ASK = "What number did I ask you to remember? Answer in one line."


class Listener:
    def __init__(self) -> None:
        self.results: list[TurnResult] = []
        self.compactions: list[tuple[int | None, int | None, bool]] = []

    async def session_started(self, session_id: str) -> None:
        log(f"session_started {session_id}")

    async def activity(self, doing: str = "") -> None:
        pass

    async def ask_permission(self, ask: PermissionAsk) -> Permission:
        log(f"permission asked for {ask.tool_name}: denied")
        return Permission.DENY

    async def turn_ended(self, result: TurnResult) -> None:
        log(f"turn_ended: session {result.session_id}, text {result.text!r}")
        self.results.append(result)

    async def session_ended(self, error: BaseException) -> None:
        log(f"session_ended: {error!r}")

    async def nothing_under_way(self) -> None:
        log("nothing_under_way")

    async def compacted(self, before: int | None, after: int | None, failed: bool) -> None:
        log(f"compacted: {before} -> {after} tokens, failed {failed}")
        self.compactions.append((before, after, failed))


old_relays: list[asyncio.Task[None]] = []


async def old_relay(sock: Path, spec: dict[str, Any], spawn: object = None) -> None:
    """`relay.start` for the first `claude`: a relay in this process, whose
    `claude` gets the old prompt, and which reports no version."""
    log(f"starting the old relay: {spec}")
    options = dataclasses.replace(
        agent.relay_options(spec),
        system_prompt=SystemPromptPreset(type="preset", preset="claude_code", append=OLD),
    )

    async def no_prompt() -> AsyncIterator[dict[str, Any]]:
        return
        yield {}

    cli = SubprocessCLITransport(prompt=no_prompt(), options=options)
    old_relays.append(asyncio.create_task(relay.Relay(sock, cli).run()))
    while not sock.exists():
        await asyncio.sleep(0.05)


async def until(predicate: Any, limit: float = 300.0) -> None:
    async with asyncio.timeout(limit):
        while not predicate():
            await asyncio.sleep(0.1)


def kiwi(result: TurnResult) -> bool:
    return result.text.strip().endswith("KIWI")


async def main() -> int:
    log(f"scrubbed: {agent.scrub_session_env()}; venv scrubbed: {agent.scrub_hub_venv()}")
    folder = Path(tempfile.mkdtemp(prefix="u11", dir="/tmp"))
    project = folder / "proj"
    project.mkdir()
    sock = folder / "s.sock"
    first = Listener()
    claude = Choice.now().chosen  # the `claude` Usher's hub would choose
    log(f"Claude Code: {claude}")
    session = SdkSession(SessionSpec(project, MODEL, None), first, sock, claude)
    real_start = relay.start
    relay.start = old_relay  # type: ignore[assignment]
    second = Listener()
    try:
        await session.send("Remember the number 48213. Reply with just OK.")
        await until(lambda: first.results)
        session_id = first.results[0].session_id
        await session.detach()  # the hub stops for an update; the relay runs on
        relay.start = real_start  # type: ignore[assignment]

        session = SdkSession(SessionSpec(project, MODEL, session_id), second, sock, claude)
        await session.attach()
        began = time.monotonic()
        refreshed = await session.refresh(lambda: True, MODEL)
        log(f"refresh -> {refreshed}")
        await session.send(ASK)
        await until(lambda: not session.sending())
        log(f"the new claude was taken up {time.monotonic() - began:.1f} s after refresh")
        spawned = session._spawned  # pyright: ignore[reportPrivateUsage]
        log(f"new claude was spawned with: {spawned} (current prompt: {PROMPT_VERSION})")
        await until(lambda: second.results)
        log(f"answered {time.monotonic() - began:.1f} s after refresh")
        log(f"same session id: {session_id == second.results[0].session_id}")
        log(f"old relay ended: {all(t.done() for t in old_relays)}")

        log(f"compact -> {await session.compact()}")
        await until(lambda: second.compactions)
        await session.send(ASK)
        await until(lambda: len(second.results) == 2)

        log(f"first reply ends with KIWI: {kiwi(first.results[0])}")
        log(f"after the restart, ends with KIWI: {kiwi(second.results[0])}")
        log(f"after the compaction, ends with KIWI: {kiwi(second.results[1])}")
        log(f"after the compaction, knows the number: {'48213' in second.results[1].text}")
        path = agent.transcript_file(session_id or "")
        log(f"transcript: {path}")
        return 0
    finally:
        await session.close()
        await asyncio.gather(*old_relays, return_exceptions=True)
        shutil.rmtree(folder, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
