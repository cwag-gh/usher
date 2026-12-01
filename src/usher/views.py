"""What the pages show: Markdown, permission requests, transcripts and diffs."""

from __future__ import annotations

import asyncio
import difflib
import json
import shlex
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from claude_agent_sdk import get_session_messages
from markdown_it import MarkdownIt
from markupsafe import Markup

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
class TranscriptEntry:
    role: str  # "user" or "assistant"
    kind: str  # "text", "tool_use" or "tool_result"
    text: str
    name: str = ""


TOOL_RESULT_LIMIT = 4000


def transcript(session_id: str, directory: Path) -> list[TranscriptEntry]:
    entries: list[TranscriptEntry] = []
    for m in get_session_messages(session_id, directory=str(directory)):
        entries.extend(_entries(m.type, _as_dict(m.message).get("content")))
    return entries


def _entries(role: str, content: object) -> list[TranscriptEntry]:
    if isinstance(content, str):
        return [TranscriptEntry(role, "text", content)] if content.strip() else []
    out: list[TranscriptEntry] = []
    for block in _as_list(content):
        b = _as_dict(block)
        kind = b.get("type")
        if kind == "text" and str(b.get("text", "")).strip():
            out.append(TranscriptEntry(role, "text", str(b["text"])))
        elif kind == "tool_use":
            text = json.dumps(b.get("input"), indent=2)
            out.append(TranscriptEntry(role, "tool_use", text, str(b.get("name", ""))))
        elif kind == "tool_result":
            out.append(TranscriptEntry(role, "tool_result", _truncate(_result_text(b))))
    return out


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


async def git_diff(path: Path) -> str:
    """`git status --short` (so new files show) followed by `git diff HEAD`."""
    status = await _git(path, "status", "--short")
    diff = await _git(path, "diff", "HEAD")
    if diff.startswith("error:") or diff.startswith("fatal:"):
        diff = await _git(path, "diff")  # a repo with no commits yet
    return f"$ git status --short\n{status}\n$ git diff HEAD\n{diff}"


async def _git(path: Path, *args: str) -> str:
    proc = await asyncio.create_subprocess_exec(
        "git",
        "-C",
        str(path),
        "--no-pager",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await proc.communicate()
    return out.decode(errors="replace")
