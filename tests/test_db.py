from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from usher.cards import Kind
from usher.config import ProjectConfig
from usher.db import DatabaseBusy, Store, lock


def test_one_hub_at_a_time_holds_the_database(tmp_path: Path) -> None:
    """A second hub waits for the first to let go, then gives up."""
    path = tmp_path / "usher.db"
    held = lock(path)
    with pytest.raises(DatabaseBusy, match="another hub has"):
        lock(path, wait=0.2)
    held.close()  # as when the first hub's process ends
    lock(path, wait=0.2).close()


def test_tasks_follow_their_repos_model(tmp_path: Path) -> None:
    """A repo's model changed in usher.toml (or the default's, as when it
    became "opus") reaches its tasks too; a task with a model of its own
    keeps it, and so do other repos' tasks."""
    store = Store.open(tmp_path / "usher.db")
    store.sync_projects(
        [
            ProjectConfig("web", Path("/w"), "claude-opus-5-5", 1),
            ProjectConfig("cli", Path("/c"), "x", 1),
        ]
    )
    store.add_task("web-a", Path("/w_worktrees/a"), "claude-opus-5-5", 1, "web", "a")
    store.add_task("web-b", Path("/w_worktrees/b"), "sonnet", 1, "web", "b")
    store.add_task("cli-a", Path("/c_worktrees/a"), "x", 1, "cli", "a")
    store.sync_projects(
        [ProjectConfig("web", Path("/w"), "opus", 1), ProjectConfig("cli", Path("/c"), "x", 1)]
    )

    def model(name: str) -> str:
        found = store.project(name)
        assert found is not None
        return found.model

    assert [model(n) for n in ("web", "web-a", "web-b", "cli", "cli-a")] == [
        "opus",
        "opus",
        "sonnet",
        "x",
        "x",
    ]
    store.close()


def test_held_messages_from_before_headings_are_the_users_own(tmp_path: Path) -> None:
    """A message held by a hub from before headings has none: it was the
    user's, and goes unheaded. One the usher agent sends keeps its own."""
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute(
        "CREATE TABLE queued (id INTEGER PRIMARY KEY AUTOINCREMENT, project TEXT NOT NULL,"
        " at REAL NOT NULL, text TEXT NOT NULL, images TEXT NOT NULL DEFAULT '[]',"
        " state TEXT NOT NULL DEFAULT 'queued', done_at REAL)"
    )
    old.execute("INSERT INTO queued (project, at, text) VALUES ('alpha', 1.0, 'mine')")
    old.commit()
    old.close()

    store = Store.open(path)
    store.add_queued("alpha", "the agent's", [], 2.0, "[Sent by the usher agent.]")
    assert [(q.text, q.heading) for q in store.queued("alpha")] == [
        ("mine", ""),
        ("the agent's", "[Sent by the usher agent.]"),
    ]
    store.close()


def test_a_database_from_before_the_progress_column_gains_it(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute(
        "CREATE TABLE projects (name TEXT PRIMARY KEY, path TEXT NOT NULL, model TEXT NOT NULL,"
        " weight INTEGER NOT NULL, session_id TEXT, state TEXT NOT NULL DEFAULT 'idle',"
        " last_instruction TEXT, last_activity_at REAL)"
    )
    old.execute("INSERT INTO projects (name, path, model, weight) VALUES ('alpha', '/a', 'm', 1)")
    old.commit()
    old.close()

    store = Store.open(path)
    store.sync_projects([ProjectConfig("alpha", Path("/a"), "m", 1)])
    project = store.project("alpha")
    assert project is not None and project.progress is None
    store.set_progress("alpha", "Reviewers are running.")
    project = store.project("alpha")
    assert project is not None and project.progress == "Reviewers are running."
    store.close()
    Store.open(path).close()  # opening it again changes nothing


def test_a_database_from_before_the_replies_column_gains_it(tmp_path: Path) -> None:
    """Cards from before keep reading as offering no replies; new ones keep
    the replies they offer."""
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute(
        "CREATE TABLE cards (id INTEGER PRIMARY KEY AUTOINCREMENT, project TEXT NOT NULL,"
        " kind TEXT NOT NULL, body TEXT NOT NULL, state TEXT NOT NULL, answer TEXT,"
        " created_at REAL NOT NULL, skipped_at REAL, answered_at REAL)"
    )
    old.execute(
        "INSERT INTO cards (project, kind, body, state, created_at)"
        " VALUES ('alpha', 'reply', 'Done.', 'open', 1)"
    )
    old.commit()
    old.close()

    store = Store.open(path)
    before = store.card(1)
    assert before is not None and before.replies == ()
    card_id = store.add_card("alpha", Kind.REPLY, "Merge it?", 2, ["Yes", "Not yet"])
    after = store.card(card_id)
    assert after is not None and after.replies == ("Yes", "Not yet")


def test_a_repos_rules_are_kept_and_removed(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "usher.db")
    first = store.add_rule("webapp", "Bash(pytest:*)", 1.0, 7)
    store.add_rule("webapp", "Edit(src/**)", 2.0, None)
    store.add_rule("blog", "WebSearch", 3.0, None)
    assert [(r.rule, r.card) for r in store.rules("webapp")] == [
        ("Bash(pytest:*)", 7),
        ("Edit(src/**)", None),
    ]
    store.remove_rule(first, 4.0)
    assert [r.rule for r in store.rules("webapp")] == ["Edit(src/**)"]
    assert store.rule(first) is None
    store.close()
