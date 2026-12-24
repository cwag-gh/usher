"""Merging and pushing, and pull requests, on real repos: a bare repo beside
each stands in for GitHub, and a script for GitHub's `gh`."""

from __future__ import annotations

import asyncio
import os
import stat
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from usher import git, push, update
from usher.hub import Hub
from usher.push import Draft, PushError, PushOffer, Target
from usher.update import Updates, commit_of
from usher.web import create_app

from conftest import (
    commit,
    fake_gh,
    gh_calls,
    git_out,
    make_origin,
    make_repo,
    run_git,
    until,
)

pytestmark = pytest.mark.anyio
HX = {"HX-Request": "true"}


@pytest.fixture
def home(tmp_path: Path) -> Path:
    """A main checkout on main, tracking its origin."""
    repo = tmp_path / "repo"
    repo.mkdir()
    make_repo(repo)
    make_origin(repo)
    return repo


def worktree(home: Path, branch: str) -> Path:
    """A worktree of `home` on a new branch, as a task gets."""
    path = home.parent / "repo_worktrees" / branch
    run_git(home, "worktree", "add", "-q", "-b", branch, str(path))
    return path


def other_clone(home: Path) -> Path:
    """Someone else's clone of the same origin, to push from meanwhile."""
    origin = home.parent / "repo-origin.git"
    clone = home.parent / "other"
    run_git(home.parent, "clone", "-q", str(origin), str(clone))
    return clone


async def test_where_a_branch_goes(home: Path) -> None:
    fix = worktree(home, "fix")
    assert await push.target(fix, home) == Target("fix", "main", home, "origin", "main")
    # On main itself there is nothing to merge, only main to push.
    on_main = await push.target(home, home)
    assert on_main is not None and not on_main.merges and on_main.upstream == "origin/main"
    run_git(home, "branch", "--unset-upstream")
    assert await push.target(fix, home) == Target("fix", "main", home)
    assert await push.target(home, home) is None  # nothing to merge, nowhere to push


async def test_a_branch_ahead_of_main_is_fast_forwarded_and_pushed(home: Path) -> None:
    fix = worktree(home, "fix")
    commit(fix, "a.txt", "a\n")
    t = await push.target(fix, home)
    assert t is not None
    done = await push.merge_and_push(t, fix)
    assert done == "Merged fix into main (a fast-forward). Pushed 1 commit to origin/main."
    head = git_out(fix, "rev-parse", "HEAD")
    assert git_out(home, "rev-parse", "main") == head
    assert git_out(home, "rev-parse", "origin/main") == head
    origin = home.parent / "repo-origin.git"
    assert git_out(origin, "rev-parse", "main") == head
    # Again: nothing more to do, and it says so.
    again = await push.merge_and_push(t, fix)
    assert again == "fix was already in main. Nothing to push: origin/main has all of main."


async def test_main_is_brought_up_to_date_then_merged_with_a_merge_commit(home: Path) -> None:
    fix = worktree(home, "fix")
    commit(fix, "a.txt", "a\n")
    # Meanwhile someone pushes to main: so main is behind its upstream, and
    # once it is not, fix no longer simply follows it.
    other = other_clone(home)
    commit(other, "b.txt", "b\n")
    run_git(other, "push", "-q", "origin", "main")
    t = await push.target(fix, home)
    assert t is not None
    done = await push.merge_and_push(t, fix)
    assert done == (
        "Brought main up to date with origin/main (1 commit)."
        " Merged fix into main with a merge commit. Pushed 2 commits to origin/main."
    )
    assert git_out(home, "log", "-1", "--format=%s") == "Merge fix into main"
    assert {"a.txt", "b.txt"} <= set(git_out(home, "ls-files").split())
    assert git_out(home, "rev-parse", "main") == git_out(home, "rev-parse", "origin/main")


async def test_a_merge_that_conflicts_is_undone(home: Path) -> None:
    fix = worktree(home, "fix")
    commit(fix, "README.md", "theirs\n")
    commit(home, "README.md", "ours\n")
    before = git_out(home, "rev-parse", "HEAD")
    t = await push.target(fix, home)
    assert t is not None
    with pytest.raises(PushError, match=r"conflicts in README.md, so it was undone"):
        await push.merge_and_push(t, fix)
    assert git_out(home, "rev-parse", "HEAD") == before
    assert git_out(home, "status", "--porcelain") == ""
    assert git_out(home, "rev-parse", "origin/main") != before  # nothing pushed


async def test_the_branch_must_be_committed_and_main_have_nothing_staged(home: Path) -> None:
    fix = worktree(home, "fix")
    commit(fix, "a.txt", "a\n")
    (fix / "a.txt").write_text("more\n")
    t = await push.target(fix, home)
    assert t is not None
    with pytest.raises(PushError, match="fix has changes that are not committed"):
        await push.merge_and_push(t, fix)
    run_git(fix, "commit", "-qam", "more")
    (home / "README.md").write_text("half done\n")
    run_git(home, "add", "README.md")
    with pytest.raises(PushError, match="has changes staged to commit, so nothing was merged"):
        await push.merge_and_push(t, fix)
    assert git_out(home, "rev-parse", "main") != git_out(fix, "rev-parse", "HEAD")


async def test_edits_not_staged_in_main_stay_through_a_merge(home: Path) -> None:
    """As a notes file kept uncommitted in a main checkout: a merge that leaves the
    file alone goes ahead, and one undone for a conflict keeps the edit."""
    commit(home, "NOTES.md", "notes\n")
    run_git(home, "push", "-q", "origin", "main")
    (home / "NOTES.md").write_text("notes, and a new one\n")
    (home / "scratch.txt").write_text("untracked files are no bar\n")
    fix = worktree(home, "fix")
    commit(fix, "a.txt", "a\n")
    t = await push.target(fix, home)
    assert t is not None
    assert "Merged fix into main" in await push.merge_and_push(t, fix)
    assert (home / "NOTES.md").read_text() == "notes, and a new one\n"

    clash = worktree(home, "clash")
    commit(clash, "README.md", "theirs\n")
    commit(home, "README.md", "ours\n")
    before = git_out(home, "rev-parse", "HEAD")
    t = await push.target(clash, home)
    assert t is not None
    with pytest.raises(PushError, match=r"conflicts in README\.md, so it was undone"):
        await push.merge_and_push(t, clash)
    assert git_out(home, "rev-parse", "HEAD") == before
    assert (home / "NOTES.md").read_text() == "notes, and a new one\n"
    assert git_out(home, "status", "--porcelain", "--untracked-files=no") == "M NOTES.md"

    # A merge that would change the edited file: git refuses, nothing changes.
    edits = worktree(home, "edits")
    commit(edits, "NOTES.md", "theirs\n")
    t = await push.target(edits, home)
    assert t is not None
    with pytest.raises(PushError, match=r"NOTES\.md"):
        await push.merge_and_push(t, edits)
    assert git_out(home, "rev-parse", "HEAD") == before
    assert (home / "NOTES.md").read_text() == "notes, and a new one\n"


async def test_main_that_has_parted_from_its_upstream_stops_it(home: Path) -> None:
    fix = worktree(home, "fix")
    commit(fix, "a.txt", "a\n")
    commit(home, "c.txt", "c\n")  # not pushed
    other = other_clone(home)
    commit(other, "b.txt", "b\n")
    run_git(other, "push", "-q", "origin", "main")
    t = await push.target(fix, home)
    assert t is not None
    before = git_out(home, "rev-parse", "HEAD")
    with pytest.raises(PushError, match=r"have each moved on.*Nothing was merged or pushed"):
        await push.merge_and_push(t, fix)
    assert git_out(home, "rev-parse", "HEAD") == before


async def test_without_an_upstream_it_only_merges(tmp_path: Path) -> None:
    home = make_repo(tmp_path)
    fix = worktree(home, "fix")
    commit(fix, "a.txt", "a\n")
    t = await push.target(fix, home)
    assert t is not None
    done = await push.merge_and_push(t, fix)
    assert (
        done
        == "Merged fix into main (a fast-forward). main has no upstream, so nothing was pushed."
    )


async def test_main_itself_is_synced_and_pushed(home: Path) -> None:
    commit(home, "a.txt", "a\n")
    commit(home, "b.txt", "b\n")
    t = await push.target(home, home)
    assert t is not None
    assert await push.merge_and_push(t, home) == "Pushed 2 commits to origin/main."
    origin = home.parent / "repo-origin.git"
    assert git_out(origin, "rev-parse", "main") == git_out(home, "rev-parse", "HEAD")


# "push" in the bar: a main branch pushed as it is, never brought up to date


def origin_of(home: Path) -> Path:
    return home.parent / "repo-origin.git"


async def test_a_branch_to_push_is_found_by_name(home: Path) -> None:
    assert await push.branch_target(home, "main") == Target("main", "main", home, "origin", "main")
    # From any checkout of the repo, whatever it has checked out.
    fix = worktree(home, "fix")
    assert await push.branch_target(fix, "main") == Target("main", "main", fix, "origin", "main")
    assert await push.branch_target(home, "fix") is None  # no upstream
    run_git(home, "branch", "--unset-upstream", "main")
    assert await push.branch_target(home, "main") is None


async def test_without_fast_forward_main_ahead_is_pushed(home: Path) -> None:
    commit(home, "a.txt", "a\n")
    t = await push.branch_target(home, "main")
    assert t is not None
    done = await push.merge_and_push(t, home, fast_forward=False)
    assert done == "Pushed 1 commit to origin/main."
    assert git_out(origin_of(home), "rev-parse", "main") == git_out(home, "rev-parse", "HEAD")


async def test_without_fast_forward_main_behind_or_parted_is_not_pushed(home: Path) -> None:
    other = other_clone(home)
    commit(other, "b.txt", "b\n")
    run_git(other, "push", "-q", "origin", "main")
    t = await push.branch_target(home, "main")
    assert t is not None
    before = git_out(home, "rev-parse", "HEAD")
    # Behind, with nothing of its own: not brought up to date either.
    with pytest.raises(
        PushError, match=r"^main is 1 commit behind origin/main.*Nothing was pushed"
    ):
        await push.merge_and_push(t, home, fast_forward=False)
    assert git_out(home, "rev-parse", "HEAD") == before
    # Parted: each has a commit the other lacks.
    commit(home, "c.txt", "c\n")
    mine = git_out(home, "rev-parse", "HEAD")
    theirs = git_out(origin_of(home), "rev-parse", "main")
    with pytest.raises(PushError) as e:
        await push.merge_and_push(t, home, fast_forward=False)
    assert str(e.value) == (
        "main and origin/main have each moved on: main has 1 commit that origin/main lacks,"
        " and origin/main has 1 commit that main lacks. Nothing was pushed. Merge origin/main"
        " into main first, then push."
    )
    assert git_out(home, "rev-parse", "HEAD") == mine
    assert git_out(origin_of(home), "rev-parse", "main") == theirs


async def test_a_fetch_or_a_push_that_fails_is_said(home: Path) -> None:
    commit(home, "a.txt", "a\n")
    hook = origin_of(home) / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho 'main is protected' >&2\nexit 1\n")
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
    t = await push.branch_target(home, "main")
    assert t is not None
    with pytest.raises(PushError, match=r"^The push to origin failed: .*main is protected"):
        await push.merge_and_push(t, home, fast_forward=False)
    run_git(home, "remote", "set-url", "origin", str(home.parent / "gone.git"))
    with pytest.raises(PushError, match=r"^Could not fetch from origin, so nothing was pushed: "):
        await push.merge_and_push(t, home, fast_forward=False)


async def test_how_main_stands_against_its_upstream(home: Path) -> None:
    t = await push.branch_target(home, "main")
    assert t is not None
    even = await push.standing(t)
    assert (even.ahead, even.behind, even.commits, even.parted) == (0, 0, (), False)
    assert even.url == str(origin_of(home))
    commit(home, "a.txt", "a\n", "Add a")
    commit(home, "b.txt", "b\n", "Add b")
    now = await push.standing(t)
    assert (now.ahead, now.behind, now.parted) == (2, 0, False)
    assert [subject for _, subject in now.commits] == ["Add b", "Add a"]  # newest first
    assert now.heads == (
        git_out(home, "rev-parse", "main"),
        git_out(home, "rev-parse", "origin/main"),
    )
    # Only what the last fetch saw: someone else's push counts once fetched.
    other = other_clone(home)
    commit(other, "c.txt", "c\n")
    run_git(other, "push", "-q", "origin", "main")
    assert not (await push.standing(t)).parted
    run_git(home, "fetch", "-q", "origin")
    assert (await push.standing(t)).parted
    # A token written into the remote's address is not shown.
    run_git(home, "remote", "set-url", "origin", "https://me:secret@example.com/repo.git")
    assert (await push.standing(t)).url == "https://example.com/repo.git"


class Ticks:
    """A clock that moves only when told."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def test_the_offer_looks_now_and_then_and_keeps_what_a_push_said(home: Path) -> None:
    clock = Ticks()
    offer = PushOffer("Repo", home, "main", clock=clock)
    assert offer.known() is None
    assert (await offer.look()) is not None and offer.known() is not None
    assert offer.known().ahead == 0  # pyright: ignore[reportOptionalMemberAccess]
    commit(home, "a.txt", "a\n")
    assert (await offer.look()).ahead == 0  # pyright: ignore[reportOptionalMemberAccess]
    clock.now += push.OFFER_SECONDS
    assert (await offer.look()).ahead == 1  # pyright: ignore[reportOptionalMemberAccess]

    done = await offer.push()
    assert done is not None and done.ok and done.said == "Pushed 1 commit to origin/main."
    assert offer.pushed() == done.said and offer.failed(await offer.look()) is None
    assert (await offer.look()).ahead == 0  # pyright: ignore[reportOptionalMemberAccess]
    clock.now += push.PUSHED_SECONDS
    assert offer.pushed() is None

    # Parted: not pushed, and said until main or its upstream moves.
    other = other_clone(home)
    commit(other, "b.txt", "b\n")
    run_git(other, "push", "-q", "origin", "main")
    commit(home, "c.txt", "c\n")
    done = await offer.push()
    assert done is not None and not done.ok and "have each moved on" in done.said
    assert offer.pushed() is None
    now = await offer.look()
    assert now is not None and now.parted and offer.failed(now) == done.said
    run_git(home, "merge", "-q", "--no-edit", "origin/main")
    clock.now += push.OFFER_SECONDS
    assert offer.failed(await offer.look()) is None

    run_git(home, "branch", "--unset-upstream", "main")
    clock.now += push.OFFER_SECONDS
    assert await offer.look() is None
    done = await offer.push()
    assert done is not None and done.said == "main has no upstream, so there is nowhere to push it."
    assert offer.failed(await offer.look()) == done.said
    offer.pushing = True  # one push at a time
    assert await offer.push() is None


async def test_the_offer_reads_the_branch_again_only_once_it_moved(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every open page polls it, all day."""
    runs: list[str] = []
    real = git.run

    async def counted(path: Path, *args: str, limit: float | None = None) -> tuple[bool, str]:
        runs.append(args[0])
        return await real(path, *args, limit=limit)

    monkeypatch.setattr(git, "run", counted)
    clock = Ticks()
    offer = PushOffer("Repo", home, "main", clock=clock)
    first = await offer.look()
    runs.clear()
    clock.now += push.OFFER_SECONDS
    assert await offer.look() is first and runs == ["for-each-ref"]
    commit(home, "a.txt", "a\n")
    clock.now += push.OFFER_SECONDS
    assert (await offer.look()).ahead == 1  # pyright: ignore[reportOptionalMemberAccess]


@pytest.fixture
async def bar(hub: Hub, home: Path) -> AsyncIterator[tuple[httpx.AsyncClient, PushOffer]]:
    offer = PushOffer("Usher", home, "main", clock=Ticks())
    transport = httpx.ASGITransport(app=create_app(hub, pushes=offer))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
        yield c, offer


def fresh(offer: PushOffer) -> None:
    """Forget the last look at the branch, as five seconds would."""
    offer._seen = None  # pyright: ignore[reportPrivateUsage]


async def test_the_bar_offers_a_push_and_pushes_when_asked(
    hub: Hub, home: Path, bar: tuple[httpx.AsyncClient, PushOffer]
) -> None:
    client, offer = bar
    page = await client.get("/overview")
    assert 'id="push-box" hx-preserve="true"' in page.text
    assert 'hx-get="/fragments/push?v=" hx-trigger="load, every 10s"' in page.text
    nothing = (await client.get("/fragments/push")).text
    assert "push-button" not in nothing and "update-note" not in nothing

    commit(home, "a.txt", "a\n", "Add a")
    commit(home, "b.txt", "b\n", 'Add "b"')
    fresh(offer)
    shown = (await client.get("/fragments/push")).text
    assert '<span class="long">push Usher · 2</span>' in shown
    assert '<span class="short">push (2)</span>' in shown
    # It asks first, saying how many, of what, where, and which.
    origin = origin_of(home)
    assert f'hx-confirm="Push 2 commits of Usher&#39;s main to origin/main ({origin})?' in shown
    assert "Add &#34;b&#34;\n" in shown and "Add a" in shown
    version = shown.split("/fragments/push?v=", 1)[1].split('"', 1)[0]
    same = await client.get("/fragments/push", params={"v": version})
    assert same.status_code == 204

    refused = await client.post("/push")  # not from Usher's own pages
    assert refused.status_code in (400, 403)
    assert git_out(origin, "rev-parse", "main") != git_out(home, "rev-parse", "main")
    pushed = (await client.post("/push", headers=HX)).text
    assert 'title="Pushed 2 commits to origin/main.">pushed main</span>' in pushed
    assert "push-button" not in pushed
    assert git_out(origin, "rev-parse", "main") == git_out(home, "rev-parse", "main")
    [event] = hub.store.events_of("pushed")
    assert event.payload == {
        "repo": str(home),
        "branch": "main",
        "said": "Pushed 2 commits to origin/main.",
        "by": "bar",
    }


async def test_the_bar_says_why_a_push_did_not_go(
    hub: Hub, home: Path, bar: tuple[httpx.AsyncClient, PushOffer]
) -> None:
    client, offer = bar
    commit(home, "a.txt", "a\n")
    hook = origin_of(home) / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
    failed = (await client.post("/push", headers=HX)).text
    assert 'class="update-note is-failed" title="The push to origin failed:' in failed
    assert ">not pushed</span>" in failed and ">push Usher · 1</span>" in failed  # to try again
    assert [e.type for e in hub.store.events() if "push" in e.type] == ["push_failed"]

    # Parted from its upstream, as the last fetch saw: no button, and why.
    hook.unlink()
    other = other_clone(home)
    commit(other, "b.txt", "b\n")
    run_git(other, "push", "-q", "origin", "main")
    run_git(home, "fetch", "-q", "origin")
    fresh(offer)
    parted = (await client.get("/fragments/push")).text
    assert "push-button" not in parted
    assert ">main diverged</span>" in parted
    assert (
        "main and origin/main have diverged: main has 1 commit that origin/main lacks, and"
        " origin/main has 1 commit that main lacks"
    ) in parted


async def test_an_update_waits_for_a_push_under_way(
    hub: Hub, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ "update" asked while the bar's push fetches and pushes waits until it
    is done: a restart midway would cut it short. The Changes tab's merge is
    held to the same."""
    let_go = asyncio.Event()
    started = asyncio.Event()

    async def slow(t: Target, shown: Path, fast_forward: bool = True) -> str:
        started.set()
        await let_go.wait()
        return "Pushed 1 commit to origin/main."

    monkeypatch.setattr(push, "merge_and_push", slow)
    kills: list[tuple[int, int]] = []

    def kill(pid: int, sig: int) -> None:
        kills.append((pid, sig))

    monkeypatch.setattr(update.os, "kill", kill)
    monkeypatch.setattr(update, "QUIET_STEP", 0.01)
    run = home.parent / "run"
    run_git(home, "worktree", "add", "-q", "--detach", str(run), "main")
    updates = Updates(commit=commit_of(run), checkout=run, supervisor=os.getppid())
    offer = PushOffer("Usher", home, "main", clock=Ticks())
    app = create_app(hub, updates=updates, pushes=offer)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
        pushing = asyncio.create_task(c.post("/push", headers=HX))
        await started.wait()
        await c.post("/update", headers=HX)
        await asyncio.sleep(0.1)
        assert updates.requested and kills == []  # waiting for the push
        let_go.set()
        assert "pushed main" in (await pushing).text
        await until(lambda: kills)


async def test_an_update_waits_for_a_pull_requests_push(
    hub: Hub, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alpha = hub.project("alpha").path
    make_repo(alpha)
    make_origin(alpha)
    name = await hub.start_task("alpha", "Fix the login")
    await hub.drain()
    let_go, started = asyncio.Event(), asyncio.Event()

    async def slow(t: Target, shown: Path) -> str:
        started.set()
        await let_go.wait()
        return "Pushed."

    monkeypatch.setattr(push, "push_branch", slow)
    kills: list[int] = []

    def kill(pid: int, sig: int) -> None:
        kills.append(pid)

    monkeypatch.setattr(update.os, "kill", kill)
    run = home.parent / "run"
    run_git(home, "worktree", "add", "-q", "--detach", str(run), "main")
    updates = Updates(commit=commit_of(run), checkout=run, supervisor=os.getppid())
    transport = httpx.ASGITransport(app=create_app(hub, updates=updates))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
        pushing = asyncio.create_task(c.post(f"/projects/{name}/pr/push", headers=HX))
        await started.wait()
        await c.post("/update", headers=HX)
        await asyncio.sleep(0.1)
        assert updates.requested and kills == []
        let_go.set()
        assert "Pushed." in (await pushing).text
        await until(lambda: kills)


async def test_without_an_offer_the_bar_has_no_push(hub: Hub) -> None:
    transport = httpx.ASGITransport(app=create_app(hub))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
        assert "push-box" not in (await c.get("/overview")).text
        assert (await c.post("/push", headers=HX)).status_code == 404


@pytest.mark.parametrize(
    ("answer", "title", "body"),
    [
        (
            "Fix the login\n\nIt failed.\n\nNow it works.",
            "Fix the login",
            "It failed.\n\nNow it works.",
        ),
        ("# Title: “Fix the login”\nIt failed.", "Fix the login", "It failed."),
        ("", "", ""),
    ],
)
def test_parse_draft(answer: str, title: str, body: str) -> None:
    assert push.parse_draft(answer) == Draft(title, body)


async def test_a_pull_request_is_pushed_and_created_from_the_draft(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = fake_gh(tmp_path / "gh", monkeypatch)
    fix = worktree(home, "fix")
    commit(fix, "a.txt", "a\n", "Add a\n\nBecause a was missing.")
    t = await push.target(fix, home)
    assert t is not None
    assert await push.find_pr(fix, "fix") is None

    request = await push.draft_request(t, fix, ["please add a", "and check it"])
    assert "The branch fix, to be merged into main." in request
    assert "Add a\n\nBecause a was missing." in request
    assert "a.txt | 1 +" in request
    assert "1. please add a\n\n2. and check it" in request
    assert "+a" in request  # the diff

    with pytest.raises(PushError, match="Give the pull request a title"):
        await push.create_pr(t, fix, Draft("  ", "body"))
    made = await push.create_pr(t, fix, Draft("Add a", "Because it was missing."))
    head = git_out(fix, "rev-parse", "HEAD")
    assert made == push.PullRequest(7, "Add a", "https://github.com/o/r/pull/7", "OPEN", head)
    origin = home.parent / "repo-origin.git"
    assert git_out(origin, "rev-parse", "fix") == git_out(fix, "rev-parse", "HEAD")
    assert git_out(fix, "rev-parse", "--abbrev-ref", "fix@{upstream}") == "origin/fix"
    assert (gh / "gh-body.txt").read_text() == "Because it was missing."
    create = next(c for c in gh_calls(gh) if c[:2] == ["pr", "create"])
    assert create == [
        *("pr", "create", "--base", "main", "--head", "fix", "--title", "Add a"),
        *("--body-file", "-"),
    ]
    assert await push.find_pr(fix, "fix") == made

    commit(fix, "b.txt", "b\n")
    assert await push.push_branch(t, fix) == "Pushed fix to origin."
    assert git_out(origin, "rev-parse", "fix") == git_out(fix, "rev-parse", "HEAD")


async def test_gh_missing_or_failing_is_said(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(push, "GH", str(tmp_path / "no-such-gh"))
    with pytest.raises(PushError, match="gh is not installed"):
        await push.find_pr(tmp_path, "fix")
    ok, said = await push.gh(tmp_path, "pr", "view")
    assert not ok and "gh is not installed" in said
