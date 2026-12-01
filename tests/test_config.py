from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

import pytest

from usher.config import DEFAULT_MODEL, ConfigError, load_config, parse_config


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
    assert (a.name, a.path, a.model, a.weight) == ("a", tmp_path / "a", DEFAULT_MODEL, 3)
    assert (b.name, b.model, b.weight) == ("b_2", "claude-sonnet-5-5", 1)
    assert config.db_path == tmp_path / "state" / "usher.db"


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
