from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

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
