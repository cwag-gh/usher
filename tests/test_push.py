"""Merging and pushing, and pull requests, on real repos: a bare repo beside
each stands in for GitHub, and a script for GitHub's `gh`."""

from __future__ import annotations

from pathlib import Path

import pytest

from usher import push
from usher.push import Draft, PushError, Target

from conftest import commit, fake_gh, gh_calls, git_out, make_origin, make_repo, run_git

pytestmark = pytest.mark.anyio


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
