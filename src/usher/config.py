"""usher.toml: for each project a name, a path, a model and a starting weight."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_WEIGHT = 1
# Names appear in URLs and element ids, so keep them plain.
NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class ProjectConfig:
    name: str
    path: Path
    model: str
    weight: int


@dataclass(frozen=True)
class Config:
    projects: tuple[ProjectConfig, ...]
    db_path: Path
    usher_model: str = DEFAULT_MODEL  # the usher agent's, on the overview


def load_config(path: Path) -> Config:
    try:
        data = tomllib.loads(path.read_text())
    except FileNotFoundError:
        raise ConfigError(f"{path} not found; copy usher.example.toml to start") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from None
    return parse_config(data, path.resolve().parent)


def parse_config(data: dict[str, Any], base_dir: Path) -> Config:
    raw_projects: object = data.get("project", [])
    if not isinstance(raw_projects, list) or not raw_projects:
        raise ConfigError("define at least one [[project]] table")
    projects: list[ProjectConfig] = []
    seen: set[str] = set()
    for i, item in enumerate(raw_projects):  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
        if not isinstance(item, dict):
            raise ConfigError(f"project #{i + 1} is not a table")
        project = _parse_project(item, base_dir, i)  # pyright: ignore[reportUnknownArgumentType]
        if project.name in seen:
            raise ConfigError(f"project name {project.name!r} is used twice")
        seen.add(project.name)
        projects.append(project)
    db = data.get("db", "usher.db")
    if not isinstance(db, str):
        raise ConfigError("db must be a path string")
    usher_model = data.get("usher_model", DEFAULT_MODEL)
    if not isinstance(usher_model, str) or not usher_model:
        raise ConfigError("usher_model must be a model name")
    return Config(tuple(projects), _resolve(db, base_dir), usher_model)


def _parse_project(item: dict[str, Any], base_dir: Path, index: int) -> ProjectConfig:
    where = f"project #{index + 1}"
    name = item.get("name")
    if not isinstance(name, str) or not NAME_PATTERN.match(name):
        raise ConfigError(f"{where}: name must use only letters, digits, '-' and '_'")
    where = f"project {name!r}"
    raw_path = item.get("path")
    if not isinstance(raw_path, str):
        raise ConfigError(f"{where}: path is required")
    path = _resolve(raw_path, base_dir)
    if not path.is_dir():
        raise ConfigError(f"{where}: {path} is not a directory")
    model = item.get("model", DEFAULT_MODEL)
    if not isinstance(model, str) or not model:
        raise ConfigError(f"{where}: model must be a string")
    weight = item.get("weight", DEFAULT_WEIGHT)
    if not isinstance(weight, int) or isinstance(weight, bool):
        raise ConfigError(f"{where}: weight must be an integer")
    return ProjectConfig(name=name, path=path, model=model, weight=weight)


def _resolve(raw: str, base_dir: Path) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = base_dir / path
    return path.resolve()
