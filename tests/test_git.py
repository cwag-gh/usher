"""Reading git with no git process, as what a checkout has checked out, and a
checkout kept as it stands."""

from __future__ import annotations

from pathlib import Path

import pytest

from usher import git, views

from conftest import git_out, make_repo, run_git


def test_checked_out_says_the_branch_of_a_checkout_or_a_worktree(tmp_path: Path) -> None:
    (tmp_path / "repo").mkdir()
    repo = make_repo(tmp_path / "repo")
    assert git.checked_out(repo) == "main"
    run_git(repo, "checkout", "-q", "-b", "spike")
    assert git.checked_out(repo) == "spike"

    # A worktree's .git is a file that names its git dir.
    task = tmp_path / "repo_worktrees" / "task"
    run_git(repo, "worktree", "add", "-q", "-b", "task", str(task))
    assert git.checked_out(task) == "task"
    assert git.checked_out(repo) == "spike"
    # As git writes it with worktree.useRelativePaths: from the worktree.
    (task / ".git").write_text("gitdir: ../../repo/.git/worktrees/task\n")
    assert git.checked_out(task) == "task"


def test_checked_out_says_a_detached_commit_or_nothing(tmp_path: Path) -> None:
    (tmp_path / "repo").mkdir()
    repo = make_repo(tmp_path / "repo")
    sha = git_out(repo, "rev-parse", "HEAD")
    run_git(repo, "checkout", "-q", "--detach")
    assert git.checked_out(repo) == f"{sha[:7]} (detached)"

    (tmp_path / "plain").mkdir()
    assert git.checked_out(tmp_path / "plain") is None
    assert git.checked_out(tmp_path / "missing") is None
    (tmp_path / "plain" / ".git").write_text("not a gitdir line\n")
    assert git.checked_out(tmp_path / "plain") is None


@pytest.mark.anyio
async def test_a_snapshot_keeps_the_files_and_touches_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path)
    (repo / ".gitignore").write_text("*.log\n")
    run_git(repo, "add", ".gitignore")  # staged, and stays so
    (repo / "README.md").write_text("changed\n")
    (repo / "note [1].txt").write_text("a\nb\n")  # not a pattern
    (repo / "a.log").write_text("ignored\n")
    monkeypatch.setattr(git, "SNAPSHOT_FILE_BYTES", 100)
    (repo / "big.bin").write_text("x" * 200)
    before = git_out(repo, "status", "--porcelain")
    tree, left_out = await git.snapshot(repo)
    assert tree is not None and left_out == 1
    names = git_out(repo, "ls-tree", "-r", "--name-only", tree).splitlines()
    assert names == [".gitignore", "README.md", "note [1].txt"]
    assert git_out(repo, "show", f"{tree}:README.md") == "changed"

    assert await git.keep_snapshot(repo, "my project")  # a name git takes in no ref as it is
    assert await git.kept_snapshot(repo, "my project") == tree
    assert git_out(repo, "status", "--porcelain") == before
    assert len(git_out(repo, "log", "--all", "--oneline").splitlines()) == 1
    assert git_out(repo, "branch", "--list") == "* main"

    # What changed since: an edit to a file not tracked is that edit alone,
    # and a commit of what was there already is nothing.
    run_git(repo, "add", "README.md", ".gitignore")
    run_git(repo, "commit", "-qm", "as it was")
    (repo / "note [1].txt").write_text("a\nc\n")
    (repo / "new.txt").write_text("n\n")
    d = await views.diff_since(repo, tree)
    assert (d.error, d.since_last, d.unlisted) == (None, True, 1)
    assert [(f.path, f.added, f.removed, f.tags) for f in d.files] == [
        ("new.txt", 1, 0, ["not tracked"]),
        ("note [1].txt", 1, 1, ["not committed"]),
    ]
    assert [f.path for f in (await views.diff_since(repo, tree, "new.txt")).files] == ["new.txt"]

    await git.drop_snapshot(repo, "my project")
    assert await git.kept_snapshot(repo, "my project") is None


@pytest.mark.anyio
async def test_a_snapshot_of_a_repo_with_no_commits_or_of_no_repo(tmp_path: Path) -> None:
    run_git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "a.txt").write_text("a\n")
    tree, _ = await git.snapshot(tmp_path)
    assert tree is not None and git_out(tmp_path, "ls-tree", "--name-only", tree) == "a.txt"
    assert await git.snapshot(tmp_path / "missing") == (None, 0)
