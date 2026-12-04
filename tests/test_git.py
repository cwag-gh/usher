"""Reading git with no git process: what a checkout has checked out."""

from __future__ import annotations

from pathlib import Path

from usher import git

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
