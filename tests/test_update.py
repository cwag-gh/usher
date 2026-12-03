"""Updating the hub from its bar: what is new on its branch, the button, the
wait for a quiet moment, and pages that know they are older than the hub."""

from __future__ import annotations

import asyncio
import signal
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from usher import update
from usher.hub import Hub
from usher.update import Updates, commit_of
from usher.web import COMMIT_HEADER, PAGE_HEADER, create_app

from conftest import commit, git_out, make_repo, run_git, until

pytestmark = pytest.mark.anyio
HX = {"HX-Request": "true"}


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


def updates_for(run: Path, supervisor: int | None = 4242) -> Updates:
    return Updates(commit=commit_of(run), checkout=run, supervisor=supervisor)


async def test_what_is_new_on_the_branch(checkout: tuple[Path, Path]) -> None:
    main, run = checkout
    updates = updates_for(run)
    assert updates.offered and await updates.new() == []
    commit(main, "a.txt", "a\n", "Add a")
    updates._seen = None  # pyright: ignore[reportPrivateUsage]
    commit(main, "b.txt", "b\n", "Add b")
    new = await updates.new()
    assert [line.split(" ", 1)[1] for line in new] == ["Add b", "Add a"]  # newest first
    assert not await updates_for(run, supervisor=None).new()  # not offered: nothing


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
    assert kills == [(4242, signal.SIGHUP)]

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


@pytest.fixture
async def bar(
    hub: Hub, checkout: tuple[Path, Path]
) -> AsyncIterator[tuple[httpx.AsyncClient, Updates]]:
    updates = updates_for(checkout[1])
    transport = httpx.ASGITransport(app=create_app(hub, updates=updates))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
        yield c, updates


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
    page = {PAGE_HEADER: updates.commit or ""}
    nothing = await client.get("/fragments/update", headers=page)
    assert "update-button" not in nothing.text and "update-note" not in nothing.text

    main, _ = checkout
    commit(main, "a.txt", "a\n", "Add a")
    updates._seen = None  # pyright: ignore[reportPrivateUsage]
    box = (await client.get("/fragments/update", headers=page)).text
    assert "1 new commit · update</button>" in box
    assert "Add a" in box  # in its tooltip
    version = box.split("/fragments/update?v=", 1)[1].split('"', 1)[0]
    same = await client.get("/fragments/update", params={"v": version}, headers=page)
    assert same.status_code == 204  # unchanged: the tooltip stays open

    asked = await client.post("/update", headers={**HX, **page})
    assert "updating…" in asked.text
    await until(lambda: kills)
    assert updates.requested


async def test_an_update_waits_for_a_message_on_its_way(
    hub: Hub, bar: tuple[httpx.AsyncClient, Updates], kills: list[tuple[int, int]]
) -> None:
    client, _ = bar
    hub.send("alpha", "go")  # being handed over: not quiet yet
    assert not hub.quiet()
    await client.post("/update", headers=HX)
    await until(lambda: kills)  # once it was


async def test_a_page_older_than_the_hub_offers_the_reload(
    bar: tuple[httpx.AsyncClient, Updates],
) -> None:
    """It reloads by itself unless something on it is being written; then
    the bar says so."""
    client, updates = bar
    updates.note = "Could not update to abc1234: it stopped as it started. Still on def5678."
    stale = (await client.get("/fragments/update", headers={PAGE_HEADER: "an-older-one"})).text
    assert "updated · reload</a>" in stale
    current = (
        await client.get("/fragments/update", headers={PAGE_HEADER: updates.commit or ""})
    ).text
    assert 'class="update-note is-failed" title="Could not update to abc1234' in current
    assert ">update failed</span>" in current


async def test_a_hub_with_no_commit_says_nothing_of_updates(hub: Hub) -> None:
    transport = httpx.ASGITransport(app=create_app(hub))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
        page = await c.get("/overview")
    assert COMMIT_HEADER not in page.headers
    assert 'id="update-box"' not in page.text
