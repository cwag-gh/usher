"""The permission rules Usher keeps for a repo: what a session in the repo's
own folder, or in one of its tasks' worktrees, may do without a card.

They are written as Claude Code writes its own: a tool's name alone for every
use of it (`WebSearch`, `mcp__github__get_issue`), or with what it may do in
brackets, for the tools whose input says what a use does:

- `Bash(pytest:*)`, or `Bash(pytest *)`: a command that is `pytest` or starts
  with `pytest ` (`pytest -x`, not `pytestx`). `*` elsewhere stands for any
  text, and with no `*` the command must be exactly that. A command chained
  with `&&`, `||`, `;`, `|` or `&` is allowed only if each of its parts is:
  by a rule, or as a `cd` into the session's folder, or, after a `|`, as one of
  a few filters that only read (`tail`, `grep`, ...). One with a command or
  process substitution, or a redirection to or from a file (but `2>&1` and
  `/dev/null`), is never allowed by a rule with brackets.
- `Edit(src/**)`, `Read(docs/*.md)`: a file by its path, as a gitignore line
  matches it: `*` within a folder's name, `**` through any folders, and a
  folder for everything in it. Relative to the session's folder, so one rule
  covers the repo's own folder and each task's worktree; `//` starts a path
  from the root, `~/` from your home. `Edit` covers every tool that changes a
  file (Edit, MultiEdit, Write, NotebookEdit); `Read` covers Read, Grep, Glob.
- `WebFetch(domain:example.com)`: a page on that host; `domain:*.example.com`
  for its subdomains.

The rules live in Usher's database and are checked in the hub's permission
callback, never written to Claude Code's settings (docs/sdk-notes.md, Step 2
note 18). Pure functions.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


class RuleError(ValueError):
    """A rule Usher cannot read, with why, to show as it was written."""


@dataclass(frozen=True)
class Rule:
    tool: str
    content: str | None = None  # None: every use of the tool

    def __str__(self) -> str:
        return f"{self.tool}({self.content})" if self.content is not None else self.tool


# The tools that change a file, which `Edit` rules cover, and those that read
# files, which `Read` rules cover, as Claude Code's own rules do; and where
# each one's input names its file or folder.
EDIT_TOOLS = frozenset({"Edit", "MultiEdit", "Write", "NotebookEdit"})
READ_TOOLS = frozenset({"Read", "Grep", "Glob"})
PATH_FIELDS = {
    "Edit": "file_path",
    "MultiEdit": "file_path",
    "Write": "file_path",
    "NotebookEdit": "notebook_path",
    "Read": "file_path",
    "Grep": "path",
    "Glob": "path",
}
# After a `|`, commands that can only read what they are given and print:
# none can write a file or run another command.
PIPE_FILTERS = frozenset({"head", "tail", "grep", "egrep", "fgrep", "wc", "cut", "tr", "cat", "jq"})
# Commands whose second word says what they do (`git commit`), and of those,
# the pairs whose third word does (`uv run pytest`), for a suggested rule.
SUBCOMMANDS = frozenset(
    {"git", "uv", "npm", "pnpm", "yarn", "npx", "bun", "bunx", "cargo", "go", "gh"}
    | {"docker", "kubectl", "pip", "pip3", "poetry", "brew", "swift", "dotnet", "make"}
)
RUNNERS = frozenset(
    {("uv", "run"), ("npm", "run"), ("pnpm", "run"), ("yarn", "run"), ("bun", "run")}
    | {("poetry", "run"), ("npm", "exec"), ("uv", "tool")}
)
# Commands that run whatever they are given: a rule for one by its first word
# would allow anything, so a suggestion names the whole command, or a module
# (`python -m pytest`).
INTERPRETERS = frozenset(
    {"python", "python3", "node", "bash", "sh", "zsh", "ruby", "perl", "deno", "env", "eval"}
    | {"exec", "xargs", "sudo", "nohup", "time", "watch"}
)

_NAME = re.compile(r"[A-Za-z][\w-]*")
_MCP_ALL = re.compile(r"mcp__[\w-]+__\*")
_RULE = re.compile(r"([^()\s]+)(?:\((.*)\))?", re.DOTALL)


def parse(text: str) -> Rule:
    """A rule as written, such as `Bash(pytest:*)`; a RuleError says what is
    wrong with one Usher cannot read."""
    text = text.strip()
    m = _RULE.fullmatch(text)
    if not text or m is None:
        raise RuleError(
            f"“{text}” is not a rule: write a tool's name, and what it may do in brackets, "
            "such as Bash(pytest:*)."
        )
    tool, content = m.group(1), m.group(2)
    if not (_NAME.fullmatch(tool) or _MCP_ALL.fullmatch(tool)):
        raise RuleError(f"“{tool}” in “{text}” is not a tool's name.")
    if content is None:
        return Rule(tool)
    content = content.strip()
    if not content or (tool == "Bash" and content in (":*", "*")):
        raise RuleError(f"“{text}”: write {tool} alone to allow every use of it.")
    if tool == "WebFetch":
        if not content.startswith("domain:") or not content.removeprefix("domain:").strip():
            raise RuleError(f"“{text}”: write WebFetch(domain:example.com), for one host.")
    elif tool != "Bash" and tool not in PATH_FIELDS:
        raise RuleError(
            f"“{text}”: Usher reads what is in the brackets for Bash, the file tools and "
            f"WebFetch only. Write {tool} alone to allow every use of it."
        )
    return Rule(tool, content)


def parse_lines(text: str) -> list[Rule]:
    """The rules in `text`, one per line, blank lines left out, each once."""
    found: list[Rule] = []
    for line in text.splitlines():
        if line.strip() and (rule := parse(line)) not in found:
            found.append(rule)
    return found


def read(texts: Sequence[str]) -> list[Rule]:
    """Rules as they were stored; one that no longer reads is left out."""
    found: list[Rule] = []
    for text in texts:
        try:
            found.append(parse(text))
        except RuleError:
            continue
    return found


def allowed_by(
    rules: Sequence[Rule], tool: str, tool_input: Mapping[str, Any], cwd: Path
) -> list[Rule]:
    """The rules that allow this use of `tool` by a session in `cwd`, or none
    if they do not. A Bash command chained of several may need one for each."""
    mine = [r for r in rules if _covers_tool(r.tool, tool)]
    whole = next((r for r in mine if r.content is None), None)
    if whole is not None:
        return [whole]
    if tool == "Bash":
        command = tool_input.get("command")
        return _bash(mine, command, cwd) if isinstance(command, str) else []
    found: Rule | None = None
    if tool in PATH_FIELDS:
        path = _input_path(tool, tool_input, cwd)
        folder = tool in ("Grep", "Glob")
        found = next(
            (r for r in mine if path and _path_matches(r.content or "", path, cwd, folder)), None
        )
    elif tool == "WebFetch":
        host = _host(tool_input)
        found = next((r for r in mine if host and _domain_matches(r.content or "", host)), None)
    return [found] if found is not None else []


def subject(tool: str, tool_input: Mapping[str, Any]) -> str:
    """What a rule for `tool` looks at in its input: the command, the file or
    folder, the page; empty for a tool whose rules take it whole."""
    field = "command" if tool == "Bash" else "url" if tool == "WebFetch" else PATH_FIELDS.get(tool)
    value = tool_input.get(field) if field else None
    return " ".join(value.split()) if isinstance(value, str) else ""


def suggest(
    tool: str, tool_input: Mapping[str, Any], offered: Sequence[str], cwd: Path
) -> list[Rule]:
    """The rules "Always allow in this repo" starts from, to be edited before
    they are kept: those the session offered (the CLI's own suggestion), if
    Usher can read them and they allow this request, else Usher's own."""
    theirs = read(offered)
    if theirs and allowed_by(theirs, tool, tool_input, cwd):
        return theirs
    return _own(tool, tool_input, cwd)


def _own(tool: str, tool_input: Mapping[str, Any], cwd: Path) -> list[Rule]:
    if tool == "Bash":
        command = str(tool_input.get("command") or "").strip()
        parts = split_command(command)
        if parts is None:  # no rule with brackets covers it; this is the narrowest
            return [Rule("Bash", " ".join(command.split()))] if command else [Rule("Bash")]
        found: list[Rule] = []
        for part, piped in parts:
            if not _goes_without(part, piped, cwd):
                rule = Rule("Bash", _command_rule(part))
                if rule not in found:
                    found.append(rule)
        return found or [Rule("Bash", " ".join(command.split()))]
    if tool in PATH_FIELDS:
        group = "Edit" if tool in EDIT_TOOLS else "Read" if tool in READ_TOOLS else tool
        path = _input_path(tool, tool_input, cwd)
        if path is None:
            return [Rule(group)]
        if tool not in ("Grep", "Glob") and path.parent == cwd:
            return [Rule(group, path.name)]  # a file at the top: that file
        folder = path if tool in ("Grep", "Glob") else path.parent
        return [Rule(group, _written_path(folder, cwd) + "/**")]
    if tool == "WebFetch":
        host = _host(tool_input)
        return [Rule("WebFetch", f"domain:{host}")] if host else [Rule("WebFetch")]
    return [Rule(tool)]


def _covers_tool(rule_tool: str, tool: str) -> bool:
    if rule_tool == tool:
        return True
    if rule_tool == "Edit":
        return tool in EDIT_TOOLS
    if rule_tool == "Read":
        return tool in READ_TOOLS
    if rule_tool.startswith("mcp__"):
        server = rule_tool.removesuffix("__*")
        return "__" not in server.removeprefix("mcp__") and tool.startswith(server + "__")
    return False


# Bash


# A redirection that writes to no file: to the other stream, or to nothing.
_HARMLESS_REDIRECT = re.compile(r">>?[ \t]*(?:&[12]|/dev/null)(?=[\s;&|)]|$)")


def split_command(command: str) -> list[tuple[str, bool]] | None:
    """The simple commands chained in `command`, each with whether it reads
    the one before it through a pipe; or None if it has what no rule can
    vouch for: a command or process substitution, a subshell, a redirection
    to or from a file, or a quote left open. Quotes and backslashes are read
    as the shell reads them, so `a ';' b` is one command."""
    parts: list[tuple[str, bool]] = []
    current: list[str] = []
    piped = False
    quote = ""
    i, n = 0, len(command)

    def end(next_piped: bool) -> None:
        nonlocal current, piped
        parts.append(("".join(current).strip(), piped))
        current, piped = [], next_piped

    while i < n:
        c = command[i]
        if quote == "'":
            current.append(c)
            if c == "'":
                quote = ""
            i += 1
            continue
        if c == "\\":
            current.append(command[i : i + 2])
            i += 2
            continue
        if c == "`" or command.startswith("$(", i):
            return None  # runs a command of its own, in quotes or not
        if quote == '"':
            current.append(c)
            if c == '"':
                quote = ""
            i += 1
            continue
        if c in "'\"":
            quote = c
            current.append(c)
            i += 1
            continue
        if c in "()<":
            return None
        if c == ">" or command.startswith("&>", i):
            start = i + 1 if c == "&" else i
            m = _HARMLESS_REDIRECT.match(command, start)
            if m is None:
                return None
            if (
                c == ">"
                and current
                and current[-1] in "12"
                and "".join(current[-2:-1]).strip() == ""
            ):
                current.pop()  # the stream's number, as in 2>&1
            i = m.end()
            continue
        two = command[i : i + 2]
        if two in ("&&", "||", "|&"):
            end(two == "|&")
            i += 2
            continue
        if c in ";&|\n":
            end(c == "|")
            i += 1
            continue
        current.append(c)
        i += 1
    if quote:
        return None
    end(False)
    return [(part, p) for part, p in parts if part]


def _bash(rules: Sequence[Rule], command: str, cwd: Path) -> list[Rule]:
    parts = split_command(command)
    if parts is None:
        return []
    used: list[Rule] = []
    for part, piped in parts:
        if _goes_without(part, piped, cwd):
            continue
        rule = next((r for r in rules if _command_matches(r.content or "", part)), None)
        if rule is None:
            return []
        if rule not in used:
            used.append(rule)
    return used  # none if every part went without: nothing here was allowed by a rule


def _goes_without(part: str, piped: bool, cwd: Path) -> bool:
    """Whether a part of a chained command needs no rule: a `cd` into the
    session's folder, or a filter reading a pipe."""
    words = part.split()
    if piped and words and words[0] in PIPE_FILTERS:
        return True
    if len(words) != 2 or words[0] != "cd" or any(ch in words[1] for ch in "$`*?"):
        return False
    target = Path(os.path.normpath(cwd / os.path.expanduser(words[1].strip("'\""))))
    return target.is_relative_to(cwd)


def _glob(pattern: str) -> str:
    return ".*".join(re.escape(piece) for piece in pattern.split("*"))


def _command_matches(pattern: str, part: str) -> bool:
    """Whether a simple command matches a Bash rule's pattern. Runs of spaces
    count as one, in both."""
    part = " ".join(part.split())
    pattern = " ".join(pattern.split())
    if pattern.endswith((":*", " *")):
        regex = _glob(pattern[:-2].rstrip()) + "(?: .*)?"
    elif "*" in pattern:
        regex = _glob(pattern)
    else:
        return part == pattern
    return re.fullmatch(regex, part, re.DOTALL) is not None


def _command_rule(part: str) -> str:
    """A Bash rule's pattern for a simple command, to start from: its command
    and what it is asked to do, and anything after (`git commit:*`, `uv run
    pytest:*`); the whole command, for one that runs whatever it is given."""
    words = part.split()
    first = words[0]
    if "=" in first or "/" in first:
        return " ".join(words)  # a variable set for it, or a script by its path
    count = 1
    if first in INTERPRETERS:
        if len(words) < 3 or words[1] != "-m":
            return " ".join(words)
        count = 3
    elif first in SUBCOMMANDS and len(words) > 1 and not words[1].startswith("-"):
        count = 2
        if (first, words[1]) in RUNNERS and len(words) > 2 and not words[2].startswith("-"):
            if words[2] in INTERPRETERS:
                return " ".join(words)
            count = 3
    return " ".join(words[:count]) + ":*"


# Files


def _absolute(path: str, cwd: Path) -> Path:
    return Path(os.path.normpath(cwd / os.path.expanduser(path)))


def _input_path(tool: str, tool_input: Mapping[str, Any], cwd: Path) -> Path | None:
    value = tool_input.get(PATH_FIELDS[tool])
    if value is None and tool in ("Grep", "Glob"):
        return cwd  # they search the session's folder by default
    if not isinstance(value, str) or not value.strip():
        return None
    return _absolute(value, cwd)


def _pattern_path(pattern: str, cwd: Path) -> str:
    """A path rule's pattern as an absolute one."""
    if pattern.startswith("//"):
        return os.path.normpath(pattern[1:])
    if pattern.startswith("~/"):
        return os.path.normpath(os.path.expanduser(pattern))
    return os.path.normpath(cwd / pattern.lstrip("/"))


def _path_regex(pattern: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return "".join(out)


# A name no file has, for "anything in this folder".
_ANY = "\0"


def _path_matches(pattern: str, path: Path, cwd: Path, folder: bool = False) -> bool:
    """Whether a file, or a folder it is in, matches a path rule's pattern.
    A `folder` searched (Grep, Glob) matches if all of what is in it does."""
    regex = re.compile(_path_regex(_pattern_path(pattern, cwd)), re.DOTALL)
    candidates = [str(path / _ANY)] if folder else [str(path)]
    candidates += [str(p) for p in path.parents] + ([str(path)] if folder else [])
    return any(regex.fullmatch(c) for c in candidates)


def _written_path(folder: Path, cwd: Path) -> str:
    """A folder as a path rule writes it: from the session's folder if it is
    in it, else from your home, else from the root."""
    if folder.is_relative_to(cwd):
        return str(folder.relative_to(cwd))
    home = Path.home()
    if folder.is_relative_to(home):
        return "~/" + str(folder.relative_to(home))
    return "/" + str(folder)


# Web


def _host(tool_input: Mapping[str, Any]) -> str | None:
    url = tool_input.get("url")
    if not isinstance(url, str):
        return None
    try:
        return urlsplit(url).hostname
    except ValueError:
        return None


def _domain_matches(content: str, host: str) -> bool:
    domain = content.removeprefix("domain:").strip().lower()
    host = host.lower().rstrip(".")
    if domain.startswith("*."):
        return host.endswith(domain[1:])
    return host == domain
