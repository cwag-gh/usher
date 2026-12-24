"""The one test that uses a real session. Run it only on request:

    uv run pytest -m live -s

It costs four short turns from your plan's usage.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import subprocess
from pathlib import Path

import pytest

from usher import relay
from usher.agent import SdkAgent, SdkSession, Spawned, session_env_vars
from usher.cards import Action, Kind, RunState
from usher.cli import Choice
from usher.config import DEFAULT_MODEL, ProjectConfig
from usher.db import Store
from usher.hub import Hub

from conftest import card_row, project_row, until

pytestmark = [pytest.mark.live, pytest.mark.anyio]

CODEWORD = "MARMALADE-HERON-2208"
TURN_LIMIT = 300.0


async def drain(hub: Hub) -> None:
    async with asyncio.timeout(TURN_LIMIT):
        await hub.drain()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A git repo with a codeword in its CLAUDE.md and an ask rule, so one command
    raises a permission card even under auto mode (docs/sdk-notes.md, note 1)."""
    for name in session_env_vars(os.environ):
        monkeypatch.delenv(name)
    repo = tmp_path / "live-project"
    (repo / ".claude").mkdir(parents=True)
    (repo / "CLAUDE.md").write_text(f"# Live test project\n\nThe project codeword is {CODEWORD}.\n")
    ask_rule = {"permissions": {"ask": ["Bash(touch ask-me.marker)"]}}
    (repo / ".claude" / "settings.json").write_text(json.dumps(ask_rule))
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    return repo


async def test_live_session_permission_and_resume_after_restart(tmp_path: Path, repo: Path) -> None:
    """On the `claude` the hub would choose (cli.py), with the default model."""
    projects = [ProjectConfig("live", repo, DEFAULT_MODEL, 1)]
    store = Store.open(tmp_path / "usher.db")
    store.sync_projects(projects)
    number = str(random.randint(10_000_000, 99_999_999))

    claude = Choice.now().chosen
    print(f"\nClaude Code: {claude}")
    relays = relay.home_for(tmp_path / "usher.db")  # relays of its own
    hub = Hub(store, SdkAgent(relays, claude), ["live"])
    hub.recover()
    hub.send(
        "live",
        f"Remember this number for later: {number}. Then run exactly this Bash command "
        "and nothing else: touch ask-me.marker . When it has run, reply with one line: "
        "CODEWORD=<the project codeword from your instructions>.",
    )
    async with asyncio.timeout(TURN_LIMIT):
        await until(lambda: hub.queue(), limit=TURN_LIMIT)
    [perm] = hub.queue()
    assert perm.kind is Kind.PERMISSION, perm.body
    assert "touch ask-me.marker" in perm.body
    hub.act(perm.id, Action.ALLOW_ONCE)
    await drain(hub)

    assert (repo / "ask-me.marker").exists()
    [reply] = hub.queue()
    assert reply.kind is Kind.REPLY
    assert CODEWORD in reply.body
    session_id = project_row(store, "live").session_id
    assert session_id

    # A second message goes to the same open client. It must not look taken
    # over: if the stream's message ids stopped matching the transcript's, the
    # hub would reconnect on every message and kill background work.
    session = hub._sessions["live"]  # pyright: ignore[reportPrivateUsage]
    assert isinstance(session, SdkSession)
    assert not session._taken_over()  # pyright: ignore[reportPrivateUsage]
    # Its relay says it runs the chosen Claude Code, so no restart is due.
    wanted = Spawned.now(DEFAULT_MODEL, claude.version if claude else None)
    assert session._spawned == wanted  # pyright: ignore[reportPrivateUsage]
    hub.act(reply.id, Action.REPLY, "Reply with the single word SECOND.")
    await drain(hub)
    [second] = hub.queue()
    assert "SECOND" in second.body
    assert hub._sessions["live"] is session  # pyright: ignore[reportPrivateUsage]

    # A restart: a new hub on the same database, then a reply to the old card.
    # The session ran on in its relay, so the new hub takes it up as it is.
    await hub.shutdown()
    hub2 = Hub(store, SdkAgent(relays, claude), ["live"])
    hub2.recover()
    await hub2.reattach()
    assert [c.id for c in hub2.queue()] == [second.id]
    hub2.act(second.id, Action.REPLY, "What number did I ask you to remember? Reply with it only.")
    await drain(hub2)

    [answer] = hub2.queue()
    assert number in answer.body
    assert project_row(store, "live").session_id == session_id
    assert project_row(store, "live").state is RunState.IDLE
    assert card_row(store, second.id).answer is not None

    # Started again, resuming, as for an old prompt, model or Claude Code: a
    # new relay, whose `claude` the SDK gives `--await-initialize` when it
    # is the bundled one (docs/sdk-notes.md, Step 2 note 24).
    assert "Restarting live" in await hub2.restart("live")
    hub2.act(answer.id, Action.REPLY, "Say the number once more. Reply with it only.")
    await drain(hub2)
    [again] = hub2.queue()
    assert number in again.body
    assert project_row(store, "live").session_id == session_id
    await hub2._sessions["live"].close()  # pyright: ignore[reportPrivateUsage]
    assert not relay.probe(relay.socket_for(relays, repo))  # ended, relay and all
    await hub2.shutdown()
