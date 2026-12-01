"""What the pages show: Markdown, permission requests, transcripts and diffs."""

from __future__ import annotations

import asyncio
import difflib
import json
import os
import shlex
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar, cast

from claude_agent_sdk import get_session_messages
from markdown_it import MarkdownIt
from markupsafe import Markup

from usher.agent import session_env_vars

# Raw HTML in an agent's message is shown as text, not rendered.
_md = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])


def markdown(text: str) -> Markup:
    return Markup(_md.render(text))  # safe: html=False above, so raw HTML is escaped


def ago(at: float | None, now: float | None = None) -> str:
    if at is None:
        return "never"
    seconds = max(0, int((now if now is not None else time.time()) - at))
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    if seconds < 86400:
        return f"{seconds // 3600} h ago"
    return f"{seconds // 86400} d ago"


def clock(at: float | None) -> str:
    if at is None:
        return ""
    return time.strftime("%a %H:%M", time.localtime(at))


def takeover_command(path: Path, session_id: str | None) -> str | None:
    if not session_id:
        return None
    return f"cd {shlex.quote(str(path))} && claude --resume {session_id}"


def ghostty_argv(path: Path, session_id: str, shell: str) -> list[str]:
    """`open` arguments for a new Ghostty window that takes the session over.

    Ghostty runs `-e`'s arguments without a shell, so a login shell runs the
    command and finds `claude` on your PATH. The shell changes directory
    itself: Ghostty started by `open` ignored `--working-directory`. When
    claude exits, the window stays open on a shell in the project.
    """
    command = takeover_command(path, session_id)
    return ["open", "-na", "Ghostty", "--args", "-e", shell, "-lic", f"{command}; exec {shell} -l"]


async def open_in_ghostty(path: Path, session_id: str) -> str | None:
    """Open the take-over in Ghostty. Returns None, or why it failed."""
    env = dict(os.environ)
    for name in session_env_vars(env):
        del env[name]  # `open` passes these on; the window is not a child session
    argv = ghostty_argv(path, session_id, env.get("SHELL") or "/bin/zsh")
    proc = await asyncio.create_subprocess_exec(
        *argv, env=env, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
    )
    _, err = await proc.communicate()
    if proc.returncode == 0:
        return None
    return err.decode(errors="replace").strip() or f"open exited with {proc.returncode}"


@dataclass(frozen=True)
class PermissionView:
    tool_name: str
    title: str | None
    # One of: "command" (Bash), "diff" (Edit), "file" (Write) or "input" (anything else).
    shape: str
    label: str  # what the block below is: the description, the file path, ...
    text: str
    rules: list[str]


def _as_dict(value: object) -> dict[str, Any]:
    """JSON from the CLI or a card body: a dict, or empty if it is anything else."""
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def _as_list(value: object) -> list[object]:
    return cast(list[object], value) if isinstance(value, list) else []


def permission_view(body: str) -> PermissionView:
    data = _as_dict(json.loads(body))
    tool = str(data.get("tool_name", "?"))
    tool_input = _as_dict(data.get("tool_input"))
    rules = [str(r) for r in _as_list(data.get("rules"))]
    title = data.get("title")
    title = title if isinstance(title, str) else None
    command = tool_input.get("command")
    path = tool_input.get("file_path")
    if tool == "Bash" and isinstance(command, str):
        label = str(tool_input.get("description") or "")
        return PermissionView(tool, title, "command", label, command, rules)
    if tool == "Edit" and isinstance(path, str):
        old = str(tool_input.get("old_string", ""))
        new = str(tool_input.get("new_string", ""))
        return PermissionView(tool, title, "diff", path, edit_diff(old, new), rules)
    if tool == "Write" and isinstance(path, str):
        return PermissionView(tool, title, "file", path, str(tool_input.get("content", "")), rules)
    return PermissionView(tool, title, "input", "", json.dumps(tool_input, indent=2), rules)


def edit_diff(old: str, new: str) -> str:
    lines = difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=3)
    return "\n".join(line for line in lines if not line.startswith(("---", "+++")))


@dataclass(frozen=True)
class Said:
    """Text in the conversation: your message, or the agent's."""

    role: str  # "user" or "assistant"
    text: str
    kind: ClassVar[str] = "said"


@dataclass(frozen=True)
class ToolCall:
    """One tool call, shown as one line, with its input and result folded under it."""

    name: str
    summary: str  # the one line: the command, the file, the pattern...
    detail: str  # the full input
    result: str | None  # None while the call has no result yet
    failed: bool = False
    kind: ClassVar[str] = "tool"


Entry = Said | ToolCall

TOOL_RESULT_LIMIT = 4000
SUMMARY_LIMIT = 160
# The input field that says what a call did, for the tools that have one.
_SUMMARY_FIELDS = {
    "Bash": "command",
    "Read": "file_path",
    "Edit": "file_path",
    "MultiEdit": "file_path",
    "Write": "file_path",
    "NotebookEdit": "notebook_path",
    "Glob": "pattern",
    "Grep": "pattern",
    "WebFetch": "url",
    "WebSearch": "query",
    "Agent": "description",
    "Task": "description",
    "Skill": "skill",
    "ToolSearch": "query",
}


def transcript(session_id: str, directory: Path) -> list[Entry]:
    """The conversation, oldest first. Reads the whole transcript file, so call
    it off the event loop."""
    contents = [
        (m.type, _as_dict(m.message).get("content"))
        for m in get_session_messages(session_id, directory=str(directory))
    ]
    return entries(contents, directory)


def entries(contents: Sequence[tuple[str, object]], directory: Path) -> list[Entry]:
    """Turn (role, message content) pairs into entries. A tool result is folded
    into the call it answers, so it does not appear on its own."""
    results: dict[str, tuple[str, bool]] = {}
    for _role, content in contents:
        for block in _as_list(content):
            b = _as_dict(block)
            if b.get("type") == "tool_result":
                failed = b.get("is_error") is True
                results[str(b.get("tool_use_id"))] = (_truncate(_result_text(b)), failed)
    out: list[Entry] = []
    for role, content in contents:
        if isinstance(content, str):
            if content.strip():
                out.append(Said(role, content))
            continue
        for block in _as_list(content):
            b = _as_dict(block)
            kind = b.get("type")
            if kind == "text" and str(b.get("text", "")).strip():
                out.append(Said(role, str(b["text"])))
            elif kind == "tool_use":
                result, failed = results.get(str(b.get("id")), (None, False))
                out.append(_tool_call(b, result, failed, directory))
    return out


def _tool_call(
    block: dict[str, Any], result: str | None, failed: bool, directory: Path
) -> ToolCall:
    name = str(block.get("name", "?"))
    tool_input = _as_dict(block.get("input"))
    field = _SUMMARY_FIELDS.get(name)
    value = tool_input.get(field) if field else None
    if not isinstance(value, str):
        value = next((v for v in tool_input.values() if isinstance(v, str)), "")
    if field in ("file_path", "notebook_path"):
        value = _relative(value, directory)
    summary = " ".join(value.split())
    if len(summary) > SUMMARY_LIMIT:
        summary = summary[: SUMMARY_LIMIT - 1] + "…"
    return ToolCall(name, summary, _call_detail(name, tool_input), result, failed)


def _call_detail(name: str, tool_input: dict[str, Any]) -> str:
    command = tool_input.get("command")
    if name == "Bash" and isinstance(command, str):
        return command
    if name == "Edit":
        old = str(tool_input.get("old_string", ""))
        new = str(tool_input.get("new_string", ""))
        return _truncate(edit_diff(old, new))
    if name == "Write":
        return _truncate(str(tool_input.get("content", "")))
    return _truncate(json.dumps(tool_input, indent=2))


@dataclass(frozen=True)
class Turn:
    """One exchange: your message, then what the agent did and said."""

    asked: Said | None  # None for what came before your first message
    steps: list[Entry]


def turns(entries: Sequence[Entry]) -> list[Turn]:
    out: list[Turn] = []
    asked: Said | None = None
    steps: list[Entry] = []
    for e in entries:
        if isinstance(e, Said) and e.role == "user":
            if asked is not None or steps:
                out.append(Turn(asked, steps))
            asked, steps = e, []
        else:
            steps.append(e)
    if asked is not None or steps:
        out.append(Turn(asked, steps))
    return out


@dataclass(frozen=True)
class Conversation:
    """The turns shown above a card, oldest first. The last is the one that
    raised the card: an open card is the latest thing in its session."""

    earlier: int  # turns left out; the transcript has them
    shown: list[Turn]


CARD_TURNS = 3


def conversation(entries: Sequence[Entry], reply: str = "") -> Conversation:
    """The last turns before a card. `reply` is the text the card shows; if the
    turn ends with it, it is dropped from the turn so it is not shown twice."""
    all_turns = turns(entries)
    if all_turns and reply.strip():
        last = all_turns[-1]
        end = last.steps[-1] if last.steps else None
        if (
            isinstance(end, Said)
            and end.role == "assistant"
            and reply.strip().endswith(end.text.strip())
        ):
            all_turns[-1] = Turn(last.asked, last.steps[:-1])
    shown = all_turns[-CARD_TURNS:]
    return Conversation(len(all_turns) - len(shown), shown)


def _relative(path: str, directory: Path) -> str:
    try:
        return str(Path(path).relative_to(directory))
    except ValueError:
        return path


def _result_text(block: dict[str, Any]) -> str:
    content: object = block.get("content")
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for item in _as_list(content):
        part = _as_dict(item)
        is_text = part.get("type") == "text"
        parts.append(str(part.get("text", "")) if is_text else "[non-text content]")
    return "\n".join(parts)


def _truncate(text: str) -> str:
    if len(text) <= TOOL_RESULT_LIMIT:
        return text
    return text[:TOOL_RESULT_LIMIT] + f"\n… ({len(text) - TOOL_RESULT_LIMIT} more characters)"


@dataclass(frozen=True)
class DiffLine:
    kind: str  # "file", "meta", "hunk", "add", "del" or "" for context
    text: str
    anchor: str = ""  # a file's first line: the id the file list links to


@dataclass(frozen=True)
class DiffView:
    """What a project's session changed: its branch's commits and everything since."""

    branch: str
    base: str | None  # what the branch is compared with, if anything
    commits: list[str]  # `git log --oneline`, newest first
    stat: str  # "3 files changed, 40 insertions(+), 2 deletions(-)"
    status: str  # `git status --short`, so new files show
    lines: list[DiffLine]
    left_out: int  # diff lines past DIFF_LINE_LIMIT
    error: str | None = None
    files: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])  # (anchor, path)


DIFF_LINE_LIMIT = 5000


async def git_diff(path: Path) -> DiffView:
    """The session's work: on a side branch, everything since it left the main
    branch; on the main branch, everything not yet in its upstream; with
    neither, the uncommitted changes. Committed and uncommitted changes are one
    diff against the point the branch started from."""
    ok, status = await _git(path, "status", "--short")
    if not ok:
        return DiffView("", None, [], "", "", [], 0, error=status.strip())
    _, branch = await _git(path, "rev-parse", "--abbrev-ref", "HEAD")
    branch = branch.strip()
    base = await _base(path, branch)
    since = "HEAD"
    commits: list[str] = []
    if base is not None:
        _, since = await _git(path, "merge-base", "HEAD", base)
        since = since.strip()
        _, log = await _git(path, "log", "--oneline", f"{since}..HEAD")
        commits = log.splitlines()
    ok, diff = await _git(path, "diff", since)
    if not ok:
        _, diff = await _git(path, "diff")  # a repo with no commits yet
    _, stat = await _git(path, "diff", "--shortstat", since)
    every = diff.splitlines()
    lines: list[DiffLine] = []
    files: list[tuple[str, str]] = []
    for text in every[:DIFF_LINE_LIMIT]:
        kind = _diff_kind(text)
        if kind == "file":
            anchor = f"file-{len(files) + 1}"
            files.append((anchor, text.split(" b/", 1)[-1]))
            lines.append(DiffLine(kind, text, anchor))
        else:
            lines.append(DiffLine(kind, text))
    left_out = max(0, len(every) - DIFF_LINE_LIMIT)
    return DiffView(branch, base, commits, stat.strip(), status, lines, left_out, files=files)


async def _base(path: Path, branch: str) -> str | None:
    _, default = await _git(path, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    names = [default.strip().removeprefix("origin/"), "main", "master"]
    for name in names:
        if (
            name
            and name != branch
            and (await _git(path, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}"))[0]
        ):
            return name
    ok, upstream = await _git(
        path, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"
    )
    return upstream.strip() if ok else None


def _diff_kind(line: str) -> str:
    if line.startswith("diff --git"):
        return "file"
    if line.startswith(
        ("+++", "---", "index ", "new file", "deleted file", "similarity", "rename ")
    ):
        return "meta"
    if line.startswith("@@"):
        return "hunk"
    if line.startswith("+"):
        return "add"
    if line.startswith("-"):
        return "del"
    return ""


async def _git(path: Path, *args: str) -> tuple[bool, str]:
    """Run git in `path`: whether it succeeded, and its output (or its error)."""
    proc = await asyncio.create_subprocess_exec(
        "git",
        "-C",
        str(path),
        "--no-pager",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    ok = proc.returncode == 0
    return ok, (out if ok else err).decode(errors="replace")
