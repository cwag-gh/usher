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
from urllib.parse import unquote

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


# Hues for the projects, in usher.toml order, so the first eight never share
# one: blue, green, orange, purple, teal, pink, olive, gold. Red is left out,
# since it means an error.
PROJECT_HUES = (212, 150, 28, 285, 180, 335, 95, 48)


def project_hues(names: Sequence[str]) -> dict[str, int]:
    """Each project's colour, as a hue, by its place in usher.toml."""
    return {name: PROJECT_HUES[i % len(PROJECT_HUES)] for i, name in enumerate(names)}


def takeover_command(path: Path, session_id: str | None) -> str | None:
    if not session_id:
        return None
    return f"cd {shlex.quote(str(path))} && claude --resume {shlex.quote(session_id)}"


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
    """Text in the conversation: your message, the agent's, or a note the CLI
    added (a finished background task, a reminder)."""

    role: str  # "user", "assistant" or "note"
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


# What the CLI itself puts in the conversation as user text: a finished
# background task, a reminder, an interruption, a compaction summary.
_NOTE_STARTS = (
    "<task-notification>",
    "<system-reminder>",
    "<local-command",
    "<command-name>",
    "<command-message>",
    "[Request interrupted",
    "This session is being continued from a previous conversation",
)


def _speaker(role: str, text: str) -> str:
    """ "note" for text the CLI added under the user's name, so it is shown
    folded and does not start a turn; otherwise the role."""
    if role == "user" and text.lstrip().startswith(_NOTE_STARTS):
        return "note"
    return role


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
                out.append(Said(_speaker(role, content), content))
            continue
        for block in _as_list(content):
            b = _as_dict(block)
            kind = b.get("type")
            if kind == "text" and str(b.get("text", "")).strip():
                out.append(Said(_speaker(role, str(b["text"])), str(b["text"])))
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
class Artifact:
    """A project file a reply links to, shown beside the card."""

    href: str  # the link as the reply wrote it, so a click on it can show this
    path: str  # relative to the project
    html: Markup | None = None  # Markdown, rendered
    text: str | None = None  # any other text file
    note: str = ""  # why there is nothing to show


ARTIFACT_LIMIT = 300_000  # bytes; a longer file is linked, not shown
_MARKDOWN_SUFFIXES = (".md", ".markdown")


def linked_files(body: str, root: Path) -> list[tuple[str, Path]]:
    """The project files a reply links to, such as [the backlog](BACKLOG.md),
    in order and once each, with the link as written. Web links, in-page
    anchors and anything outside the project are left alone."""
    found: dict[Path, str] = {}
    for block in _md.parse(body):
        for token in block.children or []:
            if token.type != "link_open":
                continue
            href = str(token.attrGet("href") or "")
            path = project_file(href, root)
            if path is not None and path not in found:
                found[path] = href
    return [(href, path) for path, href in found.items()]


def project_file(href: str, root: Path) -> Path | None:
    """The file `href` names inside the project at `root`, or None. A link
    with a scheme, a link that leaves the project (by .. or a symlink) and a
    missing file are all None."""
    if not href or href.startswith("#") or ":" in href.split("/", 1)[0]:
        return None
    clean = unquote(href.split("#", 1)[0].split("?", 1)[0])
    if not clean:
        return None
    root = root.resolve()
    named = Path(clean)
    path = (named if named.is_absolute() else root / named).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        return None
    return path


def read_artifacts(body: str, directory: Path) -> list[Artifact]:
    """The files a reply links to, read. Call it off the event loop."""
    root = directory.resolve()
    return [read_artifact(path, root, href) for href, path in linked_files(body, root)]


def read_artifact(path: Path, root: Path, href: str = "") -> Artifact:
    name = str(path.resolve().relative_to(root.resolve()))
    try:
        size = path.stat().st_size
        if size > ARTIFACT_LIMIT:
            return Artifact(href, name, note=f"Too large to show here ({size // 1000} KB).")
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return Artifact(href, name, note="Not a text file.")
    except OSError as e:
        return Artifact(href, name, note=f"Could not read it: {e.strerror or e}.")
    if path.suffix.lower() in _MARKDOWN_SUFFIXES:
        return Artifact(href, name, html=markdown(text))
    return Artifact(href, name, text=text)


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
    has_commits, branch = await _git(path, "rev-parse", "--abbrev-ref", "HEAD")
    if not has_commits:
        # A repo with no commits yet: everything is uncommitted.
        _, diff = await _git(path, "diff")
        branch, base, since, commits = "(no commits yet)", None, None, []
    else:
        branch = branch.strip()
        base, since = await _base(path, branch)
        commits: list[str] = []
        if since is not None:
            ok, log = await _git(path, "log", "--oneline", f"{since}..HEAD")
            commits = log.splitlines() if ok else []
        ok, diff = await _git(path, "diff", since or "HEAD")
        diff = diff if ok else ""
    ok, stat = (
        await _git(path, "diff", "--shortstat", since or "HEAD") if has_commits else (False, "")
    )
    stat = stat if ok else ""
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


async def _base(path: Path, branch: str) -> tuple[str | None, str | None]:
    """What the branch is compared with, and the commit where it left it.

    The candidates are the remote's default branch (`origin/main`, say) and
    its local copy (`main` or `master`), but never the branch itself. Of these,
    the one the branch left most recently wins, so a stale local `main` does
    not count work merged in from upstream as the branch's own, and on `main`
    itself the comparison is with `origin/main`: what is not pushed. With no
    candidate, the upstream, if any.
    """
    ok, default = await _git(path, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    remote = default.strip() if ok else ""
    names = [remote, remote.removeprefix("origin/"), "main", "master"]
    best: tuple[str, str] | None = None
    for name in dict.fromkeys(n for n in names if n and n != branch):
        ok, fork = await _git(path, "merge-base", "HEAD", name)
        if not ok:
            continue  # no such branch, or no history in common
        fork = fork.strip()
        if best is None:
            best = (name, fork)
        elif (
            fork != best[1] and (await _git(path, "merge-base", "--is-ancestor", best[1], fork))[0]
        ):
            best = (name, fork)  # the branch left this one later
    if best is not None:
        return best
    ok, upstream = await _git(
        path, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"
    )
    if not ok:
        return None, None
    ok, fork = await _git(path, "merge-base", "HEAD", upstream.strip())
    return (upstream.strip(), fork.strip()) if ok else (None, None)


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
