"""usher.toml: for each project a name, a path, a model and a starting weight,
and whether the usher agent may send to it with no click (`usher_may_send`).

The hub adds a repo to it when the overview or the usher agent adds one, so
the repo is still there after a restart (`add_project`), and sets or takes out
a repo's `usher_may_send` when the user grants it to the usher agent, or takes
it back, for good (`set_usher_may_send`), and a repo's `model` when the usher
agent sets it as the user asked (`set_model`)."""

from __future__ import annotations

import datetime as dt
import itertools
import os
import re
import shutil
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

# Claude Code's alias for its newest Opus, which the CLI resolves each time a
# session's `claude` starts (docs/sdk-notes.md, Step 2 note 21): a new Opus
# reaches sessions with no edit here or in usher.toml. A project's `model`
# in usher.toml, an alias or a model's full name, overrides it.
DEFAULT_MODEL = "opus"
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
    # Whether the usher agent may send to its session, and its tasks', with
    # no click (Hub.grant_send): kept here when granted with no end.
    usher_may_send: bool = False


@dataclass(frozen=True)
class Config:
    projects: tuple[ProjectConfig, ...]
    db_path: Path
    usher_model: str = DEFAULT_MODEL  # the usher agent's, on the overview
    # Names that look like secrets which sessions may still have from the
    # hub's environment (agent.scrub_secrets): all others are taken out.
    keep_env: tuple[str, ...] = ()
    # Whether an idle session with a long conversation is compacted before
    # its prompt cache expires, as Claude Code does in a terminal (Hub).
    idle_compaction: bool = True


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
    keep: object = data.get("keep_env", [])
    if not isinstance(keep, list) or not all(isinstance(k, str) for k in keep):  # pyright: ignore[reportUnknownVariableType]
        raise ConfigError("keep_env must be a list of environment variable names")
    keep_env = tuple(cast("list[str]", keep))
    idle = data.get("idle_compaction", True)
    if not isinstance(idle, bool):
        raise ConfigError("idle_compaction must be true or false")
    return Config(tuple(projects), _resolve(db, base_dir), usher_model, keep_env, idle)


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
    may_send = item.get("usher_may_send", False)
    if not isinstance(may_send, bool):
        raise ConfigError(f"{where}: usher_may_send must be true or false")
    return ProjectConfig(name=name, path=path, model=model, weight=weight, usher_may_send=may_send)


def _resolve(raw: str, base_dir: Path) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = base_dir / path
    return path.resolve()


def name_for(folder: Path) -> str:
    """A project's name from its folder's: what NAME_PATTERN allows of it."""
    return re.sub(r"[^A-Za-z0-9_-]+", "-", folder.name).strip("-") or "repo"


def add_project(path: Path, project: ProjectConfig, today: dt.date | None = None) -> None:
    """Add a [[project]] table for `project` at the end of the usher.toml at
    `path`, leaving the rest of the file, comments and all, as it was. The
    file is written only if it still loads with the table in it, and whole,
    so a hub that stops half-way leaves the old one."""
    real = path.resolve()  # a usher.toml that links elsewhere stays a link
    try:
        old = real.read_text()
    except OSError as e:
        raise ConfigError(f"cannot read {path}: {e.strerror or e}") from None
    home = Path.home()
    shown = f"~/{project.path.relative_to(home)}" if project.path.is_relative_to(home) else ""
    lines = [
        "",
        f"# Added from Usher, {(today or dt.date.today()).isoformat()}.",
        "[[project]]",
        f"name = {_toml_string(project.name)}",
        f"path = {_toml_string(shown or str(project.path))}",
    ]
    if project.model != DEFAULT_MODEL:
        lines.append(f"model = {_toml_string(project.model)}")
    if project.weight != DEFAULT_WEIGHT:
        lines.append(f"weight = {project.weight}")
    if project.usher_may_send:
        lines.append("usher_may_send = true")
    text = old + ("\n" if old and not old.endswith("\n") else "") + "\n".join(lines) + "\n"
    try:
        added = parse_config(tomllib.loads(text), real.parent).projects[-1]
    except (tomllib.TOMLDecodeError, ConfigError) as e:
        raise ConfigError(f"{path} would not load with it: {e}") from None
    if added != project:
        raise ConfigError(f"{path} would not read it back as given")
    _write(path, real, text)


# A line that starts a table, and the lines set_usher_may_send looks for in one.
_TABLE = re.compile(r"\s*\[")
_PROJECT_TABLE = re.compile(r"\s*\[\[\s*project\s*\]\]")
_NAME_LINE = re.compile(r"\s*name\s*=")
_MAY_SEND_LINE = re.compile(r"\s*usher_may_send\s*=")
_MODEL_LINE = re.compile(r"\s*model\s*=")


def set_usher_may_send(path: Path, name: str, allowed: bool) -> None:
    """Set `usher_may_send = true` in the [[project]] table named `name` in
    the usher.toml at `path`, under its name, or, not `allowed`, take the
    line out. The rest of the file, comments and all, stays as it was, and
    it is written only if it loads with the change and nothing else changed,
    and whole, as `add_project` writes it."""
    line = "usher_may_send = true\n" if allowed else None
    _set_line(path, name, _MAY_SEND_LINE, line, lambda p: replace(p, usher_may_send=allowed))


def set_model(path: Path, name: str, model: str) -> None:
    """Set `model` in the [[project]] table named `name`, as
    `set_usher_may_send` sets its line; the default's (DEFAULT_MODEL) is
    taken out, so the project follows the default again."""
    line = None if model == DEFAULT_MODEL else f"model = {_toml_string(model)}\n"
    _set_line(path, name, _MODEL_LINE, line, lambda p: replace(p, model=model))


def _set_line(
    path: Path,
    name: str,
    pattern: re.Pattern[str],
    line: str | None,
    change: Callable[[ProjectConfig], ProjectConfig],
) -> None:
    """Put `line` in the [[project]] table named `name`, under its name, in
    place of any line `pattern` matches, or, with no `line`, take those out.
    Written only if the file then loads as `change` makes that project, with
    nothing else changed."""
    real = path.resolve()
    try:
        old = real.read_text()
    except OSError as e:
        raise ConfigError(f"cannot read {path}: {e.strerror or e}") from None
    try:
        before = parse_config(tomllib.loads(old), real.parent)
    except (tomllib.TOMLDecodeError, ConfigError) as e:
        raise ConfigError(f"{path} does not load: {e}") from None
    lines = (old if old.endswith("\n") else old + "\n").splitlines(keepends=True)
    starts = [i for i, text in enumerate(lines) if _TABLE.match(text)] + [len(lines)]
    for start, end in itertools.pairwise(starts):
        if not _PROJECT_TABLE.match(lines[start]):
            continue
        try:
            table = tomllib.loads("".join(lines[start:end]))
        except tomllib.TOMLDecodeError:
            continue
        found = cast("list[dict[str, Any]]", table.get("project") or [{}])
        if found[0].get("name") == name:
            break
    else:
        raise ConfigError(f"{path} has no [[project]] table for {name}")
    body = [text for text in lines[start + 1 : end] if not pattern.match(text)]
    if line is not None:
        at = next((i + 1 for i, text in enumerate(body) if _NAME_LINE.match(text)), 0)
        body.insert(at, line)
    text = "".join(lines[: start + 1] + body + lines[end:])
    expected = replace(
        before,
        projects=tuple(change(p) if p.name == name else p for p in before.projects),
    )
    try:
        after = parse_config(tomllib.loads(text), real.parent)
    except (tomllib.TOMLDecodeError, ConfigError) as e:
        raise ConfigError(f"{path} would not load with it: {e}") from None
    if after != expected:
        raise ConfigError(f"{path} would not read it back as given")
    _write(path, real, text)


def _write(path: Path, real: Path, text: str) -> None:
    """Write usher.toml whole: a hub that stops half-way leaves the old one."""
    temp = real.with_name(f".{real.name}.{os.getpid()}.tmp")
    try:
        temp.write_text(text)
        shutil.copymode(real, temp)
        temp.replace(real)
    except OSError as e:
        temp.unlink(missing_ok=True)
        raise ConfigError(f"cannot write {path}: {e.strerror or e}") from None


def _toml_string(text: str) -> str:
    """`text` as a TOML basic string: quotes, backslashes and control
    characters escaped."""
    out: list[str] = []
    for ch in text:
        if ch in '"\\':
            out.append("\\" + ch)
        elif ch == "\t" or (ord(ch) >= 0x20 and ord(ch) != 0x7F):
            out.append(ch)
        else:
            out.append(f"\\u{ord(ch):04X}")
    return '"' + "".join(out) + '"'
