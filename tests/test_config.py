from __future__ import annotations

import datetime as dt
import tomllib
from pathlib import Path
from typing import Any

import pytest

from usher.config import (
    DEFAULT_MODEL,
    DEFAULT_WEIGHT,
    ConfigError,
    ProjectConfig,
    add_project,
    load_config,
    name_for,
    parse_config,
    set_model,
    set_usher_may_send,
)


def test_parse_config(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    config = parse_config(
        {
            "db": "state/usher.db",
            "project": [
                {"name": "a", "path": "a", "weight": 3},
                {"name": "b_2", "path": str(tmp_path), "model": "claude-sonnet-5-5"},
            ],
        },
        tmp_path,
    )
    a, b = config.projects
    # With no model, the CLI's alias for its newest Opus, for the usher agent too.
    assert (a.name, a.path, a.model, a.weight) == ("a", tmp_path / "a", "opus", 3)
    assert config.usher_model == DEFAULT_MODEL == "opus"
    assert (b.name, b.model, b.weight) == ("b_2", "claude-sonnet-5-5", 1)
    assert config.db_path == tmp_path / "state" / "usher.db"
    assert config.keep_env == ()
    kept = parse_config(
        {"project": [{"name": "a", "path": "a"}], "keep_env": ["GH_TOKEN"]}, tmp_path
    )
    assert kept.keep_env == ("GH_TOKEN",)
    assert config.idle_compaction  # on unless turned off
    off = parse_config(
        {"project": [{"name": "a", "path": "a"}], "idle_compaction": False}, tmp_path
    )
    assert not off.idle_compaction
    assert not a.usher_may_send  # the usher agent only proposes, unless granted
    marked = parse_config(
        {"project": [{"name": "a", "path": "a", "usher_may_send": True}]}, tmp_path
    )
    assert marked.projects[0].usher_may_send


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({}, "at least one"),
        ({"project": [{"path": "."}]}, "name must"),
        ({"project": [{"name": "has space", "path": "."}]}, "name must"),
        ({"project": [{"name": "a"}]}, "path is required"),
        ({"project": [{"name": "a", "path": "missing"}]}, "not a directory"),
        ({"project": [{"name": "a", "path": ".", "weight": "high"}]}, "weight must"),
        ({"project": [{"name": "a", "path": ".", "weight": True}]}, "weight must"),
        ({"project": [{"name": "a", "path": "."}, {"name": "a", "path": "."}]}, "used twice"),
        ({"project": [{"name": "a", "path": "."}], "keep_env": "GH_TOKEN"}, "keep_env must"),
        ({"project": [{"name": "a", "path": "."}], "keep_env": [1]}, "keep_env must"),
        ({"project": [{"name": "a", "path": "."}], "idle_compaction": "no"}, "idle_compaction"),
        ({"project": [{"name": "a", "path": ".", "usher_may_send": "yes"}]}, "usher_may_send"),
    ],
)
def test_config_errors(tmp_path: Path, data: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_config(data, tmp_path)


def test_load_config_reports_a_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "usher.toml")


def test_example_config_parses(tmp_path: Path) -> None:
    example = tomllib.loads((Path(__file__).parent.parent / "usher.example.toml").read_text())
    for project in example["project"]:
        (tmp_path / project["name"]).mkdir()
        project["path"] = project["name"]  # the example's paths are placeholders
    assert len(parse_config(example, tmp_path).projects) == 2


def test_add_project_appends_a_table_and_keeps_the_rest(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    config = tmp_path / "usher.toml"
    config.write_text('# My repos.\n[[project]]\nname = "a"\npath = "a"  # beside this file')
    folder = tmp_path / 'odd "name"\\here'
    folder.mkdir()
    added = ProjectConfig("odd", folder.resolve(), DEFAULT_MODEL, DEFAULT_WEIGHT)
    add_project(config, added, today=dt.date(2026, 12, 3))
    text = config.read_text()
    assert text.startswith('# My repos.\n[[project]]\nname = "a"\npath = "a"  # beside this file\n')
    assert '\n# Added from Usher, 2026-12-03.\n[[project]]\nname = "odd"\n' in text
    assert "weight" not in text and "model" not in text  # the defaults
    assert load_config(config).projects == (
        ProjectConfig("a", (tmp_path / "a").resolve(), DEFAULT_MODEL, DEFAULT_WEIGHT),
        added,
    )


def test_add_project_writes_a_folder_under_home_from_tilde(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path.resolve()
    monkeypatch.setenv("HOME", str(home))
    (home / "dev" / "api").mkdir(parents=True)
    config = home / "usher.toml"
    config.write_text("")
    add_project(config, ProjectConfig("api", home / "dev" / "api", "claude-sonnet-5-5", 3))
    assert 'path = "~/dev/api"\nmodel = "claude-sonnet-5-5"\nweight = 3\n' in config.read_text()
    assert load_config(config).projects[0].path == home / "dev" / "api"


def test_add_project_leaves_a_file_it_cannot_add_to(tmp_path: Path) -> None:
    config = tmp_path / "usher.toml"
    config.write_text("[[project]\nbroken")
    with pytest.raises(ConfigError, match="would not load"):
        add_project(config, ProjectConfig("a", tmp_path, DEFAULT_MODEL, DEFAULT_WEIGHT))
    assert config.read_text() == "[[project]\nbroken"
    with pytest.raises(ConfigError, match="cannot read"):
        add_project(tmp_path / "none.toml", ProjectConfig("a", tmp_path, DEFAULT_MODEL, 1))


@pytest.mark.parametrize(
    ("folder", "name"), [("webapp", "webapp"), ("my app.v2", "my-app-v2"), ("...", "repo")]
)
def test_a_projects_name_from_its_folder(folder: str, name: str) -> None:
    assert name_for(Path("/x") / folder) == name


def test_usher_may_send_is_set_and_taken_out_in_its_table_alone(tmp_path: Path) -> None:
    """A repo's lasting "usher may send" goes under its name in its own
    table; the rest of the file, comments and all, stays as it was."""
    for name in ("a", "b", "c"):
        (tmp_path / name).mkdir()
    config = tmp_path / "usher.toml"
    before = (
        "# My repos.\n"
        'db = "usher.db"\n\n'
        '[[project]]\nname = "a"\npath = "a"  # beside this file\n\n'
        '# The one Usher may send to.\n[[project]]\npath = "b"\nname = "b"\nweight = 2\n\n'
        '[[project]]\nname = "c"\npath = "c"'
    )
    config.write_text(before)
    set_usher_may_send(config, "b", True)
    text = config.read_text()
    assert '[[project]]\npath = "b"\nname = "b"\nusher_may_send = true\nweight = 2\n' in text
    assert [p.usher_may_send for p in load_config(config).projects] == [False, True, False]
    set_usher_may_send(config, "b", True)  # once, however often
    assert config.read_text() == text
    set_usher_may_send(config, "c", True)  # the last table, with no newline at the end
    assert config.read_text().endswith(
        '[[project]]\nname = "c"\nusher_may_send = true\npath = "c"\n'
    )
    set_usher_may_send(config, "c", False)
    set_usher_may_send(config, "b", False)
    assert config.read_text() == before + "\n"
    with pytest.raises(ConfigError, match="no \\[\\[project\\]\\] table for d"):
        set_usher_may_send(config, "d", True)
    config.write_text("[[project]\nbroken")
    with pytest.raises(ConfigError, match="does not load"):
        set_usher_may_send(config, "a", True)
    assert config.read_text() == "[[project]\nbroken"


def test_a_repos_model_is_set_in_its_table_alone(tmp_path: Path) -> None:
    """As the usher agent sets it when asked: under the repo's name, in place
    of a model it had, and taken out for the default, which it then follows;
    the rest of the file stays as it was."""
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
    config = tmp_path / "usher.toml"
    before = (
        '[[project]]\nname = "a"\npath = "a"\nmodel = "claude-opus-5-5"  # pinned\n\n'
        '[[project]]\nname = "b"\npath = "b"\n'
    )
    config.write_text(before)
    set_model(config, "b", "sonnet")
    assert '[[project]]\nname = "b"\nmodel = "sonnet"\npath = "b"\n' in config.read_text()
    set_model(config, "a", DEFAULT_MODEL)
    assert 'model = "claude-opus-5-5"' not in config.read_text()
    assert [p.model for p in load_config(config).projects] == [DEFAULT_MODEL, "sonnet"]
    with pytest.raises(ConfigError, match="no \\[\\[project\\]\\] table for c"):
        set_model(config, "c", "sonnet")
