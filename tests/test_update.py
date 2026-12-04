"""Updating the hub from its bar: what is new on its branch, the button, the
wait for a quiet moment, and pages that know they are older than the hub."""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from usher import update
from usher.hub import Hub
from usher.supervisor import BRANCH_ENV, FAILED_ENV, NOTE_ENV, SUPERVISOR_ENV, UPDATE_SIGNAL
from usher.update import Updates, commit_of
from usher.web import COMMIT_HEADER, PAGE_HEADER, create_app

from conftest import ScriptedAgent, commit, git_out, make_repo, run_git, until

pytestmark = pytest.mark.anyio
HX = {"HX-Request": "true"}
PARENT = os.getppid()  # a hub's supervisor is its parent, as this test's runner is its


@pytest.fixture
def checkout(tmp_path: Path) -> tuple[Path, Path]:
    """A main checkout on master, and the hub's checkout detached at it."""
    (tmp_path / "main").mkdir()
    main = make_repo(tmp_path / "main")
    run_git(main, "branch", "-m", "master")
    run = tmp_path / "main-run"
    run_git(main, "worktree", "add", "-q", "--detach", str(run), "master")
    return main, run


@pytest.fixture
def kills(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    """The signals sent, instead of sending them."""
    sent: list[tuple[int, int]] = []

    def kill(pid: int, sig: int) -> None:
        sent.append((pid, sig))

    monkeypatch.setattr(update.os, "kill", kill)
    monkeypatch.setattr(update, "QUIET_STEP", 0.01)
    return sent


def updates_for(run: Path, supervisor: int | None = PARENT) -> Updates:
    return Updates(commit=commit_of(run), checkout=run, supervisor=supervisor)


def fresh(updates: Updates) -> None:
    """Forget the last look at the branch, as five seconds would."""
    updates._seen = None  # pyright: ignore[reportPrivateUsage]


async def test_what_is_new_on_the_branch(checkout: tuple[Path, Path]) -> None:
    main, run = checkout
    updates = updates_for(run)
    assert updates.offered and await updates.new() == []
    commit(main, "a.txt", "a\n", "Add a")
    fresh(updates)
    commit(main, "b.txt", "b\n", "Add b: and a colon")
    new = await updates.new()
    assert [subject for _, subject in new] == ["Add b: and a colon", "Add a"]  # newest first
    assert new[0][0] == git_out(main, "rev-parse", "master")
    assert not await updates_for(run, supervisor=None).new()  # not offered: nothing


async def test_commits_to_the_backlog_alone_offer_no_update(checkout: tuple[Path, Path]) -> None:
    main, run = checkout
    updates = updates_for(run)
    commit(main, "BACKLOG.md", "- **An entry.**\n", "Backlog: an entry")
    assert await updates.new() == []  # the hub never reads it
    commit(main, "a.txt", "a\n", "Add a")
    fresh(updates)
    # With a change it does read, every commit it lacks is listed, the backlog's too.
    assert [subject for _, subject in await updates.new()] == ["Add a", "Backlog: an entry"]


def test_what_the_supervisor_said_leaves_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """So a session's preview hub, say, never takes this hub's supervisor for
    its own; and a pid that is not this process's parent is no supervisor."""
    told = {
        SUPERVISOR_ENV: str(PARENT),
        BRANCH_ENV: "main",
        NOTE_ENV: "it failed",
        FAILED_ENV: "abc",
    }
    for name, value in told.items():
        monkeypatch.setenv(name, value)
    updates = Updates.from_env()
    assert (updates.supervisor, updates.branch, updates.note, updates.failed) == (
        PARENT,
        "main",
        "it failed",
        "abc",
    )
    assert not any(name in os.environ for name in told)
    monkeypatch.setenv(SUPERVISOR_ENV, str(PARENT + 100_000))
    assert Updates.from_env().supervisor is None


async def test_an_update_waits_for_a_quiet_moment(
    checkout: tuple[Path, Path], kills: list[tuple[int, int]]
) -> None:
    _, run = checkout
    updates = updates_for(run)
    busy = True
    updates.request(lambda: not busy)
    updates.request(lambda: True)  # asked twice: once
    await asyncio.sleep(0.05)
    assert updates.requested and kills == []
    busy = False
    await until(lambda: kills)
    assert kills == [(PARENT, UPDATE_SIGNAL)]

    without = updates_for(run, supervisor=None)
    without.request(lambda: True)
    assert not without.requested


async def test_an_update_that_cannot_reach_the_supervisor_says_so(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    def gone(pid: int, sig: int) -> None:
        raise ProcessLookupError("No such process")

    monkeypatch.setattr(update.os, "kill", gone)
    updates = updates_for(checkout[1])
    updates.request(lambda: True)
    await until(lambda: not updates.requested)
    assert updates.note == "Could not reach the supervisor to update: No such process"

    orphaned = updates_for(checkout[1], supervisor=PARENT + 100_000)  # its parent went
    orphaned.request(lambda: True)
    await until(lambda: not orphaned.requested)
    assert orphaned.note == (
        "Could not reach the supervisor to update: it is no longer this hub's parent"
    )


@pytest.fixture
async def bar(
    hub: Hub, checkout: tuple[Path, Path]
) -> AsyncIterator[tuple[httpx.AsyncClient, Updates]]:
    updates = updates_for(checkout[1])
    transport = httpx.ASGITransport(app=create_app(hub, updates=updates))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
        yield c, updates


async def box(client: httpx.AsyncClient, updates: Updates, page: str | None = None) -> str:
    """The bar's word on updating, as a page drawn by `page` (this hub's
    commit if not given) asks for it."""
    headers = {PAGE_HEADER: page if page is not None else updates.commit or ""}
    return (await client.get("/fragments/update", headers=headers)).text


async def test_every_response_names_the_hubs_commit(
    bar: tuple[httpx.AsyncClient, Updates], checkout: tuple[Path, Path]
) -> None:
    client, updates = bar
    head = git_out(checkout[1], "rev-parse", "HEAD")
    assert updates.commit == head
    assert (await client.get("/healthz")).json() == {"commit": head}
    page = await client.get("/overview")
    assert page.headers[COMMIT_HEADER] == head
    assert f'<meta name="usher-commit" content="{head}">' in page.text
    # The bar asks for its word on updating as the page loads.
    assert 'id="update-box" hx-preserve="true"' in page.text
    assert 'hx-get="/fragments/update?v=" hx-trigger="load, every 10s"' in page.text


async def test_the_bar_offers_what_is_new_and_updates_when_asked(
    bar: tuple[httpx.AsyncClient, Updates],
    checkout: tuple[Path, Path],
    kills: list[tuple[int, int]],
) -> None:
    client, updates = bar
    nothing = await box(client, updates)
    assert "update-button" not in nothing and "update-note" not in nothing

    main, _ = checkout
    commit(main, "a.txt", "a\n", "Add a")
    fresh(updates)
    shown = await box(client, updates)
    assert '<span class="long">update Usher · 1 new</span>' in shown
    assert '<span class="short">update (1)</span>' in shown  # in a narrow window
    assert "Add a" in shown  # in its tooltip
    version = shown.split("/fragments/update?v=", 1)[1].split('"', 1)[0]
    page = {PAGE_HEADER: updates.commit or ""}
    same = await client.get("/fragments/update", params={"v": version}, headers=page)
    assert same.status_code == 204  # unchanged: the tooltip stays open

    asked = await client.post("/update", headers={**HX, **page})
    assert "updating Usher…" in asked.text
    await until(lambda: kills)
    assert updates.requested


async def test_the_tooltip_lists_twenty_new_commits_at_most(
    bar: tuple[httpx.AsyncClient, Updates], checkout: tuple[Path, Path]
) -> None:
    client, updates = bar
    main, _ = checkout
    for n in range(22):
        commit(main, f"{n}.txt", "x\n", f"Commit {n}")
    shown = await box(client, updates)
    assert "update Usher · 22 new" in shown
    assert "Commit 21" in shown and "Commit 2&#10;and 2 more" in shown  # newest first
    assert re.search(r"Commit [01]\b", shown) is None


async def test_after_a_failed_update_the_bar_offers_a_retry_not_the_same_commit(
    bar: tuple[httpx.AsyncClient, Updates], checkout: tuple[Path, Path]
) -> None:
    client, updates = bar
    main, _ = checkout
    commit(main, "broken.txt", "x\n", "A broken commit")
    updates.failed = git_out(main, "rev-parse", "master")
    updates.note = "Could not update to abc1234: the new hub quit as it started. Still on def5678."
    shown = await box(client, updates)
    assert 'class="update-note is-failed" title="Could not update to abc1234' in shown
    assert ">update failed</span>" in shown and ">retry</button>" in shown
    assert "update-button" not in shown

    commit(main, "fix.txt", "x\n", "A fix")  # a newer commit: the failure is not news
    fresh(updates)
    shown = await box(client, updates)
    assert "update Usher · 2 new" in shown and "update-note" not in shown


async def test_an_update_waits_for_a_message_not_yet_with_its_session(
    hub: Hub,
    agent: ScriptedAgent,
    bar: tuple[httpx.AsyncClient, Updates],
    kills: list[tuple[int, int]],
) -> None:
    """Handed over, it may wait for the session's `claude` to start; a
    restart then would cut it off."""
    client, _ = bar
    hub.send("alpha", "go")
    await hub.drain()
    agent.sending = True  # written to no `claude` yet
    assert not hub.quiet()
    await client.post("/update", headers=HX)
    await asyncio.sleep(0.1)
    assert kills == []
    agent.sending = False
    await until(lambda: kills)


async def test_a_page_older_than_the_hub_offers_the_reload(
    bar: tuple[httpx.AsyncClient, Updates],
) -> None:
    """It reloads by itself unless something on it is being written; then
    the bar says so, and its link asks before it loses what is written."""
    client, updates = bar
    stale = await box(client, updates, page="an-older-one")
    assert ">Usher updated · reload</a>" in stale
    assert "pageBusy() || confirm(" in stale
    updates.note = "Could not reach the supervisor to update: No such process"
    current = await box(client, updates)
    assert 'class="update-note is-failed" title="Could not reach the supervisor' in current


async def test_a_hub_with_no_commit_says_nothing_of_updates(hub: Hub) -> None:
    transport = httpx.ASGITransport(app=create_app(hub))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
        page = await c.get("/overview")
    assert COMMIT_HEADER not in page.headers
    assert 'id="update-box"' not in page.text
