"""What the pages show: Markdown, permission requests, transcripts and diffs."""

from __future__ import annotations

import asyncio
import bisect
import difflib
import json
import os
import re
import shlex
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, ClassVar, cast
from urllib.parse import quote, unquote

import nh3
from markdown_it import MarkdownIt
from markdown_it.rules_inline import StateInline
from markdown_it.rules_inline.state_inline import Delimiter
from markdown_it.token import Token
from markupsafe import Markup
from mdit_py_plugins.anchors import anchors_plugin
from mdit_py_plugins.gfm import gfm_plugin
from pygments import highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import find_lexer_class_by_name
from pygments.util import ClassNotFound

from usher import git
from usher.agent import (
    images_note,
    read_transcript,
    session_env_vars,
    split_replies,
    transcript_file,
)
from usher.cards import Kind
from usher.cli import home_path as home_path  # shown on every page, so used from here too
from usher.db import CardRow, ChatRow, EventRow, ProjectRow, RuleRow

# Code in a fenced block that names its language, in colour: Pygments' classes
# for its tokens, with a prefix, which usher.css colours.
_CODE = HtmlFormatter[str](nowrap=True, classprefix="hl-")


def _highlight(code: str, lang: str, _attrs: str) -> str:
    """A fenced block's code in colour, or "" for markdown-it to show it plain."""
    try:
        lexer = find_lexer_class_by_name(lang)() if lang else None
    except ClassNotFound:
        lexer = None
    return highlight(code, lexer, _CODE) if lexer else ""


def _markdown_it(html: bool) -> MarkdownIt:
    """GitHub's Markdown: tables, task lists, strikethrough, alerts, footnotes,
    bare web links, ids on headings for links within the text, and code in
    colour. With `html`, raw HTML in it is drawn (once cleaned, see _clean)."""
    md = MarkdownIt("commonmark", {"html": html, "highlight": _highlight})
    md.use(gfm_plugin)
    md.use(anchors_plugin, max_level=6)
    # ~~Two~~ strike words through; one, as in "~30 s" or "~/dev", does not.
    md.options["strikethrough_single_tilde"] = False
    return md


# The few HTML tags an agent's message may draw, exactly as written here: no
# attributes, no capitals. A pair's marker keeps it apart, among the parser's
# delimiters, from the others and from Markdown's own, whose markers are
# characters.
_DRAWN_TAG = re.compile(r"<(?:br|(/?)(sub|sup))>")
_PAIR_MARKERS = {"sub": -1, "sup": -2}


def _drawn_tag(state: StateInline, silent: bool) -> bool:
    """Reads one of those tags. A <sub> or <sup> goes in as text, noted as a
    delimiter, as markdown-it does with ~~, so that it finds the pairs and one
    left without its other half stays text (see _drawn_pairs)."""
    found = _DRAWN_TAG.match(state.src, state.pos)
    if found is None:
        return False
    state.pos = found.end()
    if silent:
        return True
    slash, tag = found.groups()
    if tag is None:
        state.push("hardbreak", "br", 0)
        return True
    if slash:
        # Right after its opening tag, it would count as one run with it, as
        # in "~~~~", and not close it.
        state.push("text", "", 0)
    state.push("text", "", 0).content = found.group()
    state.delimiters.append(
        Delimiter(
            marker=_PAIR_MARKERS[tag],
            length=0,
            token=len(state.tokens) - 1,
            end=-1,
            open=not slash,
            close=bool(slash),
        )
    )
    return True


def _drawn_pairs(state: StateInline) -> None:
    """Makes each <sub> and <sup> that found its closing tag an element."""
    tags = {marker: tag for tag, marker in _PAIR_MARKERS.items()}
    inner = [meta["delimiters"] for meta in state.tokens_meta if meta and "delimiters" in meta]
    for delimiters in cast("list[list[Delimiter]]", [state.delimiters, *inner]):
        for opening in delimiters:
            tag = tags.get(opening.marker)
            if tag is None or opening.end == -1:
                continue
            first, last = state.tokens[opening.token], state.tokens[delimiters[opening.end].token]
            first.type, first.tag, first.nesting, first.content = f"{tag}_open", tag, 1, ""
            last.type, last.tag, last.nesting, last.content = f"{tag}_close", tag, -1, ""


# An agent's message: raw HTML in it is shown as text, as it is most likely
# about HTML, not meant to be drawn; except <sub>, <sup> and <br>, which
# Markdown has no marks for.
_md = _markdown_it(html=False)
_md.inline.ruler.before("html_inline", "drawn_tag", _drawn_tag)
_md.inline.ruler2.after("balance_pairs", "drawn_pairs", _drawn_pairs)
# A project's Markdown file, such as a README: its raw HTML is drawn, as
# GitHub draws it (an image's size, <details>, <br>), once cleaned.
_md_file = _markdown_it(html=True)

# What rendered Markdown keeps once cleaned: nh3's safe tags and attributes,
# with what GitHub's Markdown adds (task lists' boxes, the footnotes' section,
# ids), and only the classes usher.css styles. Ids get a prefix, so a heading
# never takes the id of something on the page around it, such as the card
# page's "focus" or the transcript's "end"; links within the text follow it.
_TAGS = nh3.ALLOWED_TAGS | {"input", "section"}
_ATTRIBUTES = {
    **{tag: set(names) for tag, names in nh3.ALLOWED_ATTRIBUTES.items()},
    "*": {"class", "id"},
    "input": {"type", "checked", "disabled"},
}
_CLASSES = re.compile(
    r"hl-\w+|contains-task-list|task-list-item(?:-checkbox)?|markdown-alert(?:-title|-\w+)?"
    r"|footnotes(?:-sep|-list)?|footnote-(?:item|ref|backref)"
)
ID_PREFIX = "md-"


def _as_written(address: str) -> str:
    return address


def _clean(
    html: str,
    image: Callable[[str], str] = _as_written,
    link: Callable[[str], str] = _as_written,
) -> Markup:
    """Rendered Markdown with nothing in it that could run on the page, and
    each image's address and each link's put through `image` and `link`."""

    def kept(tag: str, attribute: str, value: str) -> str | None:
        if attribute == "class":
            return " ".join(c for c in value.split() if _CLASSES.fullmatch(c)) or None
        if tag == "img" and attribute == "src":
            return image(value)
        if tag == "a" and attribute == "href":
            return f"#{ID_PREFIX}{value[1:]}" if value.startswith("#") else link(value)
        if tag == "input" and attribute == "type":
            return "checkbox"  # a task's box; never one to type in
        return value

    return Markup(
        nh3.clean(
            html,
            tags=_TAGS,
            attributes=_ATTRIBUTES,
            attribute_filter=kept,
            id_prefix=ID_PREFIX,
            set_tag_attribute_values={"input": {"type": "checkbox", "disabled": "disabled"}},
            link_rel=None,  # no link opens a window of its own
        )
    )


def markdown(text: str, project: ProjectRow | None = None) -> Markup:
    """An agent's message, rendered. With `project`, each image in it that is
    an image file in the project, named from the project's root, shows from
    there, as `![the overview](docs/overview.png)` would on GitHub."""
    if project is None:
        return _clean(_md.render(text))
    return _clean(_md.render(text), _project_images(project.name, project.path, project.path))


def _project_images(project: str, root: Path, base: Path) -> Callable[[str], str]:
    """An image's address in Markdown, made one the page can load: an image
    file in the project, named from `base`, is loaded from the project; any
    other address is left as written."""
    root = root.resolve()

    def image(address: str) -> str:
        found = project_file(address, root, base)
        if found is not None and image_type(found):
            return media_url(project, str(found.relative_to(root)))
        return address

    return image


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


def hour(at: float) -> str:
    return time.strftime("%H:%M", time.localtime(at))


def when(at: float, now: float | None = None) -> str:
    """A time to come: the hour today ("11:11"), with the weekday on another
    day ("Thu 11:11"), as for a card set aside for a day."""
    today = time.localtime(now if now is not None else time.time())[:3]
    return hour(at) if time.localtime(at)[:3] == today else clock(at)


def day(at: float, now: float | None = None) -> str:
    """ "Today", "Yesterday", or the date, for a heading over a day's cards."""
    when = time.localtime(at)
    today = time.localtime(now if now is not None else time.time())
    days = (
        time.mktime((today.tm_year, today.tm_mon, today.tm_mday, 0, 0, 0, 0, 0, -1))
        - time.mktime((when.tm_year, when.tm_mon, when.tm_mday, 0, 0, 0, 0, 0, -1))
    ) / 86400
    if round(days) == 0:
        return "Today"
    if round(days) == 1:
        return "Yesterday"
    return time.strftime("%A %-d %B %Y", when)


@dataclass(frozen=True)
class ChatItem:
    """A line of the usher agent's chat as the overview shows it, with what
    goes over it: the day it begins, and whether it begins a new chat."""

    row: ChatRow
    day: str | None  # "Today", "Yesterday" or the date, over the first line of a day
    new_chat: bool  # the user started a new chat here: the agent started over


def chat_items(rows: Sequence[ChatRow], now: float | None = None) -> list[ChatItem]:
    """The chat's lines, each day headed by its date, and each new chat
    marked where it begins. A message waiting for the agent's answer before
    it is not a line yet: it comes at the end."""
    items: list[ChatItem] = []
    prev: ChatRow | None = None
    for r in rows:
        if r.role == "waiting":
            continue
        new_day = prev is None or time.localtime(prev.at)[:3] != time.localtime(r.at)[:3]
        items.append(
            ChatItem(
                r, day(r.at, now) if new_day else None, prev is not None and prev.chat != r.chat
            )
        )
        prev = r
    return items


@dataclass(frozen=True)
class OldCard:
    """A card no longer waiting, for the page of old cards."""

    card: CardRow
    repo: str  # what the page names it by: a task's repo, else the project
    title: str | None  # its project's title when the card was done with
    at: float  # when it was answered, closed or went stale

    @property
    def first_line(self) -> str:
        return first_line(self.card.body)


def old_cards(
    cards: Sequence[CardRow],
    repos: Mapping[str, str],
    titles: Mapping[str, Sequence[tuple[float, str]]],
) -> list[OldCard]:
    """Each card with the title its project had when it was done with: the
    last one written before then. A title outlives its project's work being
    cleared, so a closed card keeps the title it was closed under."""
    out: list[OldCard] = []
    for card in cards:
        at = card.answered_at or card.created_at
        history = titles.get(card.project, [])
        i = bisect.bisect_right([when for when, _ in history], at)
        title = history[i - 1][1] if i else None
        out.append(OldCard(card, repos.get(card.project, card.project), title, at))
    return out


@dataclass(frozen=True)
class RuleUse:
    """A rule kept for a repo, with the requests it allowed with no card."""

    rule: RuleRow
    allowed: int
    last_at: float | None  # the latest of them


@dataclass(frozen=True)
class AllowedAsk:
    """A request a repo's rule allowed with no card, for the rules page."""

    at: float
    project: str
    asked: str  # the command, file or page, or the tool call in a few words
    rules: tuple[str, ...]


def allowed_asks(events: Sequence[EventRow], repo: str) -> list[AllowedAsk]:
    """The requests `repo`'s rules allowed, oldest first, from the events
    (`permission_allowed_by_rule`)."""
    out: list[AllowedAsk] = []
    for e in events:
        if e.type != "permission_allowed_by_rule" or e.payload.get("repo") != repo:
            continue
        found = e.payload.get("rules")
        names = tuple(str(r) for r in cast("list[Any]", found)) if isinstance(found, list) else ()
        out.append(AllowedAsk(e.at, e.project or repo, str(e.payload.get("asked", "")), names))
    return out


def rule_uses(rows: Sequence[RuleRow], asks: Sequence[AllowedAsk]) -> list[RuleUse]:
    """Each rule with how many of `asks` it allowed, and when last. A rule
    removed and kept again counts what it allowed before too."""
    count: dict[str, int] = {}
    last: dict[str, float] = {}
    for ask in asks:
        for rule in ask.rules:
            count[rule] = count.get(rule, 0) + 1
            last[rule] = max(last.get(rule, ask.at), ask.at)
    return [RuleUse(r, count.get(r.rule, 0), last.get(r.rule)) for r in rows]


# The projects' colours, as hues: blue, green, orange, purple, teal, pink,
# olive, gold. Red is left out, since it means an error. A project keeps the
# one it was given for good (Hub._give_colours), so its colour is a steady cue
# to whose work is on screen.
PROJECT_HUES = (212, 150, 28, 285, 180, 335, 95, 48)


def free_colour(taken: Iterable[int]) -> int:
    """The colour for a new project, as a place in PROJECT_HUES: the one the
    fewest projects in `taken` have, the first such in the palette. So up to
    eight projects at once never share a colour."""
    counts = [0] * len(PROJECT_HUES)
    for colour in taken:
        counts[colour % len(PROJECT_HUES)] += 1
    return counts.index(min(counts))


def hue(colour: int | None) -> int:
    """A project's colour as a hue for CSS; the first for one with none."""
    return PROJECT_HUES[(colour or 0) % len(PROJECT_HUES)]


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


GIT_GUI = ("git", "gui")
GUI_START = 1.0  # seconds a starting git gui has to fail in, before it counts as open
_guis: set[asyncio.Task[int]] = set()  # running ones, waited on so they are reaped


async def open_git_gui(path: Path) -> str | None:
    """Open git gui on the checkout at `path`, as you would from a terminal
    there. It runs on its own after this returns. Returns None, or why it
    failed, if it fails at once, as when git has no gui command."""
    with tempfile.TemporaryFile() as err:  # a file, not a pipe nobody reads
        proc = await asyncio.create_subprocess_exec(
            *GIT_GUI,
            cwd=path,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=err,
            start_new_session=True,  # it outlives the hub, like an app you opened
        )
        try:
            code = await asyncio.wait_for(asyncio.shield(proc.wait()), GUI_START)
        except TimeoutError:
            task = asyncio.create_task(proc.wait())
            _guis.add(task)
            task.add_done_callback(_guis.discard)
            return None
        if code == 0:
            return None
        err.seek(0)
        said = err.read().decode(errors="replace").strip()
        return said or f"git gui exited with {code}"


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
    file: str = ""  # a file tool's path, as the call gave it
    kind: ClassVar[str] = "tool"


@dataclass(frozen=True)
class Compaction:
    """Where the conversation was compacted: from there on the model had
    `summary` in place of what came before, which the page still shows. A
    step of the turn it came in or after, never a turn of its own."""

    summary: str
    kind: ClassVar[str] = "compaction"


Entry = Said | ToolCall | Compaction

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


@dataclass(frozen=True)
class _Read:
    """A transcript as last read: how far and when its file was written
    then, when it was read and how long that took, and its entries."""

    written: tuple[int, int]  # st_mtime_ns, st_size
    at: float  # time.monotonic()
    took: float  # seconds
    entries: list[Entry]


# The transcripts read last, each by its file and the project's folder, so one
# unchanged since is not read again: a session's page asks for its latest turn
# every second, and a 47 MB transcript takes 0.15 s to read (2 MB kept). One
# that grows as its session works is read again for a live page at most so
# often that reading takes a tenth of the time (READ_SHARE): about every 1.5 s
# for that one, every time for a small one. One read of a file at a time, so
# pages asking together share it. Read from worker threads, hence the locks.
TRANSCRIPTS_KEPT = 8
READ_SHARE = 10
_transcripts: dict[tuple[Path, Path], _Read] = {}
_transcripts_lock = threading.Lock()
_reading: dict[Path, threading.Lock] = {}
# The file each session was found writing to. A session goes on writing to
# the file it began in (agent.transcript_file), so it is looked for again,
# through every folder the CLI keeps, only once that file is gone.
_files: dict[str, Path] = {}


def _transcript_path(session_id: str) -> Path | None:
    known = _files.get(session_id)
    if known is not None and known.exists():
        return known
    found = transcript_file(session_id)
    if found is not None:
        _files[session_id] = found
    return found


def transcript(session_id: str, directory: Path, live: bool = False) -> list[Entry]:
    """The conversation, oldest first, from the file the session writes to,
    wherever that is (`agent.transcript_file`). `directory` is the project's,
    for file paths. Reads the whole transcript file unless it is unchanged
    since it was last read, so call it off the event loop. `live`: for a page
    that asks again in a moment, a read of a growing file may be reused for a
    while (READ_SHARE)."""
    path = _transcript_path(session_id)
    if path is None:
        return []
    with _transcripts_lock:
        lock = _reading.setdefault(path, threading.Lock())
    with lock:
        try:
            stat = path.stat()
        except OSError:
            return []
        written = (stat.st_mtime_ns, stat.st_size)
        with _transcripts_lock:
            found = _transcripts.get((path, directory))
        recent = found is not None and time.monotonic() - found.at < READ_SHARE * found.took
        if found is None or (found.written != written and not (live and recent)):
            started = time.monotonic()
            contents = [(m.type, _as_dict(m.message).get("content")) for m in read_transcript(path)]
            shown = entries(contents, directory)
            found = _Read(written, started, time.monotonic() - started, shown)
            with _transcripts_lock:
                _transcripts.pop((path, directory), None)
                _transcripts[(path, directory)] = found
                while len(_transcripts) > TRANSCRIPTS_KEPT:
                    del _transcripts[next(iter(_transcripts))]
    return list(found.entries)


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


# What `/compact` leaves after its summary: the command, given no words of
# yours, and its result. The line for the compaction says as much.
_COMPACT_ECHO = re.compile(
    r"\s*(?:<command-name>/compact</command-name>.*<command-args>\s*</command-args>"
    r"|<local-command-stdout>Compacted\s*</local-command-stdout>)\s*",
    re.DOTALL,
)


def _speaker(role: str, text: str) -> str:
    """ "note" for text the CLI added under the user's name, so it is shown
    folded and does not start a turn; otherwise the role."""
    if role == "user" and text.lstrip().startswith(_NOTE_STARTS):
        return "note"
    return role


def _shown(role: str, text: str) -> str:
    """What a page shows of a message: the agent's, without the replies it
    offers, which its card shows as buttons (agent.split_replies)."""
    return split_replies(text)[0] if role == "assistant" else text


def entries(contents: Sequence[tuple[str, object]], directory: Path) -> list[Entry]:
    """Turn (role, message content) pairs into entries; the role
    "compaction" is a summary's (agent.read_transcript). A tool result is
    folded into the call it answers, so it does not appear on its own."""
    results: dict[str, tuple[str, bool]] = {}
    for _role, content in contents:
        for block in _as_list(content):
            b = _as_dict(block)
            if b.get("type") == "tool_result":
                failed = b.get("is_error") is True
                results[str(b.get("tool_use_id"))] = (_truncate(_result_text(b)), failed)
    out: list[Entry] = []
    for role, content in contents:
        if role == "compaction":
            out.append(Compaction(_result_text({"content": content})))
            continue
        if isinstance(content, str):
            if out and isinstance(out[-1], Compaction) and _COMPACT_ECHO.fullmatch(content):
                continue
            text = _shown(role, content)
            if text.strip():
                out.append(Said(_speaker(role, text), text))
            continue
        first = len(out)
        images = 0
        for block in _as_list(content):
            b = _as_dict(block)
            kind = b.get("type")
            text = _shown(role, str(b.get("text", ""))) if kind == "text" else ""
            if text.strip():
                out.append(Said(_speaker(role, text), text))
            elif kind == "tool_use":
                result, failed = results.get(str(b.get("id")), (None, False))
                out.append(_tool_call(b, result, failed, directory))
            elif kind == "image" and role == "user":
                images += 1  # pasted with the message; a tool's images sit in its result
        if images:
            _note_images(out, first, images_note(images))
    return out


def _note_images(out: list[Entry], first: int, note: str) -> None:
    """Say that the message whose entries start at `first` came with images:
    after its text, or on its own if it had none."""
    for i in range(first, len(out)):
        said = out[i]
        if isinstance(said, Said):
            out[i] = replace(said, text=f"{said.text} {note}")
            return
    out.append(Said("user", note))


def _tool_call(
    block: dict[str, Any], result: str | None, failed: bool, directory: Path
) -> ToolCall:
    name = str(block.get("name", "?"))
    tool_input = _as_dict(block.get("input"))
    field = _SUMMARY_FIELDS.get(name)
    value = tool_input.get(field) if field else None
    if not isinstance(value, str):
        value = next((v for v in tool_input.values() if isinstance(v, str)), "")
    file = ""
    if field in ("file_path", "notebook_path"):
        file = value
        value = _relative(value, directory)
    summary = " ".join(value.split())
    if len(summary) > SUMMARY_LIMIT:
        summary = summary[: SUMMARY_LIMIT - 1] + "…"
    return ToolCall(name, summary, _call_detail(name, tool_input), result, failed, file)


EDIT_TOOLS = frozenset({"Edit", "MultiEdit", "Write", "NotebookEdit"})


def edited_in(entries: Sequence[Entry], checkouts: Sequence[Path]) -> list[Path]:
    """The checkouts the session edited files in, the latest first. A session
    that runs in a repo's main checkout may do its work in another worktree;
    this says where. A file in a worktree inside another checkout (git allows
    one in the main checkout's folder) counts for the inner one."""
    innermost_first = sorted(checkouts, key=lambda c: len(c.parts), reverse=True)
    found: list[Path] = []
    for e in reversed(entries):
        if not isinstance(e, ToolCall) or e.name not in EDIT_TOOLS or e.failed or not e.file:
            continue
        file = Path(e.file)
        place = next((c for c in innermost_first if file.is_relative_to(c)), None)
        if place is not None and place not in found:
            found.append(place)
    return found


@dataclass(frozen=True)
class Place:
    """Which checkout of a project's repo its changes are shown for."""

    at: Path  # the checkout shown
    own: Path  # the project's own, where its session runs
    others: list[Path]  # the others to offer: its own, and any its session edited in
    guessed: bool  # shown because the session last edited a file there


def place_for_changes(
    own: Path, checkouts: Sequence[Path], entries: Sequence[Entry], asked: str = ""
) -> Place | None:
    """Where to show a project's changes: the checkout of its repo that
    `asked` names, else the one its session last edited a file in, else its
    own. None if `asked` names none of them."""
    edited = edited_in(entries, checkouts)
    if asked:
        at = Path(asked)
        if at != own and at not in checkouts:
            return None
    else:
        at = edited[0] if edited else own
    others = [c for c in dict.fromkeys([own, *edited]) if c != at]
    return Place(at, own, others, guessed=not asked and at != own)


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


def minutes_between(low: float, high: float) -> str:
    """A range of minutes in words: "1 to 6 minutes", "under 2 minutes"."""
    first, last = max(1, round(low)), round(high)
    if last < 2:
        return "under 2 minutes"
    return f"{first} to {last} minutes" if first < last else f"about {last} minutes"


def card_turn(turns: Sequence[Turn], body: str) -> int | None:
    """Which turn a card came from: the latest whose agent text holds the
    card's opening words. None for a card the transcript has no text for, such
    as an error or a stop."""
    key = body.strip()[:120]
    if not key:
        return None
    for i in range(len(turns) - 1, -1, -1):
        said = (e.text for e in turns[i].steps if isinstance(e, Said) and e.role == "assistant")
        if key in "\n\n".join(said):
            return i
    return None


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
    """The turns a session's page shows, oldest first, over its card if it has
    one. The last is the latest turn, the one the page keeps up to date while
    the session works, and the one that raised the card: an open card is the
    latest thing in its session."""

    earlier: int  # turns left out, which the page loads when asked
    shown: list[Turn]


CARD_TURNS = 3


def session_turns(entries: Sequence[Entry], reply: str = "") -> list[Turn]:
    """The session's turns, with a card's text left out of the last one.
    `reply` is the text the card shows; if the turn ends with it, it is
    dropped from the turn so it is not shown twice, also when the session was
    compacted since, as it is while its card waits. The turn stays, so turns
    keep their indexes."""
    all_turns = turns(entries)
    if all_turns and reply.strip():
        last = all_turns[-1]
        at = len(last.steps) - 1
        while at >= 0 and isinstance(last.steps[at], Compaction):
            at -= 1
        end = last.steps[at] if at >= 0 else None
        if (
            isinstance(end, Said)
            and end.role == "assistant"
            and reply.strip().endswith(end.text.strip())
        ):
            all_turns[-1] = Turn(last.asked, last.steps[:at] + last.steps[at + 1 :])
    return all_turns


def conversation(all_turns: Sequence[Turn], start: int | None = None) -> Conversation:
    """The last turns of a session (`session_turns`), from `start` on if it
    is earlier, as for an old card's turn."""
    first = max(len(all_turns) - CARD_TURNS, 0)
    if start is not None:
        first = min(first, start)
    return Conversation(first, list(all_turns[first:]))


EARLIER_TURNS = 10  # turns each click on "earlier turns" loads


def earlier_turns(all_turns: Sequence[Turn], to: int) -> Conversation:
    """The turns just before turn `to`, a batch at a time: a long session has
    thousands of steps before its last few turns."""
    to = min(max(to, 0), len(all_turns))
    first = max(to - EARLIER_TURNS, 0)
    return Conversation(first, list(all_turns[first:to]))


# A session's page keeps up with it: its poll says what the page drew, and
# gets back only what changed since (web.py's `live`).


def _waiting(e: Entry) -> bool:
    return isinstance(e, ToolCall) and e.result is None


@dataclass(frozen=True)
class Drawn:
    """What the live end of a session's page shows: the session's turns from
    `first` on, the last of them `turn`, with `steps` steps, `pending` of
    them tool calls with no result yet, the first such at `waiting` (or
    `steps`); and `line`, what the line under them says."""

    first: int
    turn: int  # first - 1 while it shows no turn
    steps: int = 0
    pending: int = 0
    waiting: int = 0
    line: str = ""


def drawn(all_turns: Sequence[Turn], first: int, line: str) -> Drawn:
    """What a page drawing `all_turns` from `first` on shows."""
    last = len(all_turns) - 1
    if last < first:
        return Drawn(first, first - 1, line=line)
    steps = all_turns[last].steps
    waiting = [i for i, e in enumerate(steps) if _waiting(e)]
    return Drawn(first, last, len(steps), len(waiting), waiting[0] if waiting else len(steps), line)


@dataclass(frozen=True)
class Update:
    """What a session's page needs, to show `now` where it showed `was`:
    every turn from `was.first` on again (`whole`), when its turns are not
    a start of the session's (as after a short read); or else its last
    turn's steps from `was.waiting` on (`tail`), when they changed, and the
    turns after it (`added`)."""

    now: Drawn
    whole: bool
    tail: list[Entry]
    added: list[Turn]


def update(all_turns: Sequence[Turn], was: Drawn, line: str) -> Update | None:
    """What changed since a page drew `was`, or None. A transcript only
    grows: a turn by steps, a tool call by its result."""
    now = drawn(all_turns, was.first, line)
    if now == was:
        return None
    t = was.turn
    if t < was.first - 1 or t >= len(all_turns) or len(all_turns[t].steps) < was.steps:
        return Update(now, True, [], list(all_turns[was.first :]))
    tail: list[Entry] = []
    if t >= was.first:
        steps = all_turns[t].steps
        if len(steps) != was.steps or sum(map(_waiting, steps)) != was.pending:
            tail = list(steps[was.waiting :])
    return Update(now, False, tail, list(all_turns[t + 1 :]))


# An overview row: what the agent said last, under "You said", and the last
# few turns when the row is open.

# Marks at the start of a Markdown line that are not words: a heading's, a
# quote's, a list item's.
_LINE_MARKS = re.compile(r"^(?:#{1,6}\s+|>\s*|[-*+]\s+|\d+[.)]\s+)+")
# Lines with no words at all: a code fence, a rule.
_NOT_WORDS = re.compile(r"(?:`{3,}|~{3,}).*|[-*_ ]{3,}")
SUMMARY_CHARS = 300  # an agent's reply in a row's history, before CSS cuts it to two lines
LOG_TURNS = 4  # turns in an open row's history


def clip(text: str, limit: int) -> str:
    """Text on one line, cut to `limit` characters with an ellipsis."""
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def plain(line: str) -> str:
    """A line of Markdown as plain words, as a page shows them: no heading,
    quote or list marks, no emphasis or code marks, and a link or an image by
    its words alone, not its address."""
    return _words(_md.parseInline(_LINE_MARKS.sub("", line.strip()))).strip()


def _words(tokens: Iterable[Token]) -> str:
    words: list[str] = []
    for token in tokens:
        if token.type in ("text", "code_inline"):
            words.append(token.content)
        elif token.type in ("softbreak", "hardbreak"):
            words.append(" ")
        elif token.children:  # the line itself, or an image: its alt text
            words.append(_words(token.children))
    return "".join(words)


def word_lines(text: str) -> list[str]:
    """The lines of Markdown with words in them: not blank, and not a code
    fence or a rule. A quick look, with no parsing: the overview asks this
    of every row's reply each poll."""
    return [
        line
        for line in text.splitlines()
        if not _NOT_WORDS.fullmatch(line.strip()) and _LINE_MARKS.sub("", line.strip()).strip("*` ")
    ]


def first_line(text: str) -> str:
    """The first line with words in it, as plain text."""
    return next((words for words in map(plain, word_lines(text)) if words), "")


def first_line_inline(text: str) -> Markup:
    """The first line with words in it, as `first_line` finds it, rendered as
    one line of Markdown: no heading, quote or list marks, but its links and
    emphasis kept, as the usher agent's link to a task it started. A <br> in
    it is a space, as the line is one line."""
    line = next((line for line in word_lines(text) if plain(line)), "")
    blocks = _md.parseInline(_LINE_MARKS.sub("", line.strip()))
    for token in (t for block in blocks for t in block.children or []):
        if token.type == "hardbreak":
            token.type = "softbreak"
    # safe: html=False on _md, so raw HTML is escaped, but for _DRAWN_TAG's
    return Markup(_md.renderer.render(blocks, _md.options, {}))


def summary(text: str, limit: int = SUMMARY_CHARS) -> str:
    """The start of a reply as one line of plain text: its first paragraph,
    with the headings over it."""
    headings: list[str] = []
    words: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or _NOT_WORDS.fullmatch(stripped):
            if words:
                break
            continue
        target = headings if stripped.startswith("#") and not words else words
        target.append(plain(stripped))
    head, body = " · ".join(h for h in headings if h), " ".join(w for w in words if w)
    return clip(f"{head}: {body}" if head and body else head or body, limit)


def reply_line(progress: str | None, card: CardRow | None) -> str:
    """What an overview row says the agent said last, in one line: what it
    said while its background work runs on, or else its card waiting on
    you. Empty while it works on your message with nothing said yet."""
    if progress:
        return f"Agent said: {first_line(progress)}"
    if card is None:
        return ""
    if card.kind is Kind.PERMISSION:
        asks = permission_view(card.body)
        what = first_line(asks.text) if asks.shape == "command" else asks.label
        return f"Asks to use {asks.tool_name}" + (f": {what}" if what else "")
    return f"Agent said: {first_line(card.body)}"


@dataclass(frozen=True)
class LogLine:
    """One line of an open row's history: your message, or the start of the
    agent's reply to it."""

    who: str  # "you" or "agent"
    text: str  # "" for an agent that has said nothing to it (yet)
    full: str  # more of it, for the line's tooltip
    tools: int = 0  # the agent's tool calls in the turn


def recent(turns: Sequence[Turn], limit: int = LOG_TURNS) -> list[LogLine]:
    """The last `limit` turns as a short running log, newest last: what you
    said, then the start of the agent's reply. The reply is the last thing it
    said in the turn, as a card shows it."""
    out: list[LogLine] = []
    for t in turns[-limit:]:
        if t.asked is not None:
            out.append(LogLine("you", clip(t.asked.text, 300), clip(t.asked.text, 1000)))
        said = [e.text for e in t.steps if isinstance(e, Said) and e.role == "assistant"]
        reply = said[-1] if said else ""
        tools = sum(1 for e in t.steps if isinstance(e, ToolCall))
        out.append(LogLine("agent", summary(reply), clip(reply, 1000), tools))
    return out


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
    audio: str = ""  # a sound's media type: the page plays it from the file
    image: str = ""  # an image's media type: the page shows it from the file
    note: str = ""  # why there is nothing to show


ARTIFACT_LIMIT = 300_000  # bytes; a longer file is linked, not shown
_MARKDOWN_SUFFIXES = (".md", ".markdown")
# Sounds the browser can play, by suffix. AIFF is left out: Chrome cannot.
_AUDIO_TYPES = {
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".flac": "audio/flac",
}


# Images the page shows, by suffix. An SVG can carry a script: none runs in
# an <img>, and opened on its own it comes with MEDIA_POLICY, which stops it.
_IMAGE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
}
# Sent with every sound and image the page loads from a project: opened on
# its own, as an image's "open in new tab" opens it, it is sandboxed, so a
# script in an SVG cannot run, nor reach the hub's pages.
MEDIA_POLICY = "default-src 'none'; img-src data:; style-src 'unsafe-inline'; sandbox"


def audio_type(path: Path) -> str | None:
    """The media type of a sound file the page can play, or None."""
    return _AUDIO_TYPES.get(path.suffix.lower())


def image_type(path: Path) -> str | None:
    """The media type of an image the page can show, or None."""
    return _IMAGE_TYPES.get(path.suffix.lower())


def media_type(path: Path) -> str | None:
    """The media type of a sound or an image, which the page loads from the
    project as it is (`/projects/<name>/media`), or None for any other file."""
    return audio_type(path) or image_type(path)


def media_url(project: str, path: str) -> str:
    """Where the page loads a sound or an image in the project from."""
    return f"/projects/{quote(project, safe='')}/media?path={quote(path)}"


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


def project_file(href: str, root: Path, base: Path | None = None) -> Path | None:
    """The file `href` names inside the project at `root`, or None; a
    relative `href` from `base`, a folder in the project, or else from `root`.
    A link with a scheme, a link that leaves the project (by .. or a symlink)
    and a missing file are all None."""
    if not href or href.startswith("#") or ":" in href.split("/", 1)[0]:
        return None
    clean = unquote(href.split("#", 1)[0].split("?", 1)[0])
    if not clean:
        return None
    root = root.resolve()
    named = Path(clean)
    path = (named if named.is_absolute() else (base or root) / named).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        return None
    return path


def read_artifacts(body: str, directory: Path, project: str = "") -> list[Artifact]:
    """The files a reply links to, read. Call it off the event loop."""
    root = directory.resolve()
    return [read_artifact(path, root, href, project) for href, path in linked_files(body, root)]


def read_artifact(path: Path, root: Path, href: str = "", project: str = "") -> Artifact:
    """A project file to show: `project` is the project's name, for a
    Markdown file's images, which are shown from the project."""
    name = str(path.resolve().relative_to(root.resolve()))
    sound = audio_type(path)
    if sound:
        return Artifact(href, name, audio=sound)  # the page reads it, a little at a time
    picture = image_type(path)
    if picture:
        return Artifact(href, name, image=picture)  # the page loads it, however large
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
        return Artifact(href, name, html=markdown_file(text, path, root, project))
    return Artifact(href, name, text=text)


def markdown_file(text: str, path: Path, root: Path, project: str) -> Markup:
    """A project's Markdown file, such as a README, rendered as GitHub would,
    its raw HTML drawn once cleaned. Its images and links name files beside
    it, which the page showing it is not: each image in the project is shown
    from there, and each link to a file in the project opens that file's
    page. Any other is left as written."""
    html = _md_file.render(text)
    if not project:
        return _clean(html)
    root = root.resolve()
    base = path.resolve().parent

    def link(address: str) -> str:
        found = project_file(address, root, base)
        if found is None:
            return address
        page = (
            f"/projects/{quote(project, safe='')}/file?path={quote(str(found.relative_to(root)))}"
        )
        part = address.partition("#")[2]
        return f"{page}#{ID_PREFIX}{part}" if part else page

    return _clean(html, _project_images(project, root, base), link)


@dataclass(frozen=True)
class DiffLine:
    kind: str  # "hunk", "add", "del", "meta" or "" for context
    text: str
    number: int | None = None  # its line in the file: as it is now, or for "del" as it was


UNTRACKED = "not tracked"


@dataclass
class FileDiff:
    """One changed file: the lines it gains and loses, and its hunks."""

    path: str
    added: int = 0
    removed: int = 0
    note: str = ""  # "new", "deleted", "renamed", "binary", "not tracked"…
    old_path: str = ""  # where a renamed file was
    uncommitted: bool = False  # it has changes not committed yet
    lines: list[DiffLine] = field(default_factory=list[DiffLine])
    left_out: int = 0  # its lines past FILE_LINE_LIMIT or DIFF_LINE_LIMIT, not shown

    @property
    def tags(self) -> list[str]:
        """What to say beside its path."""
        tags = [self.note] if self.note else []
        if self.uncommitted and self.note != UNTRACKED:
            tags.append("not committed")
        return tags


@dataclass(frozen=True)
class DiffView:
    """What a project's session changed: its branch's commits, and each file
    changed since the branch began, committed or not."""

    branch: str
    base: str | None  # what the branch is compared with, if anything
    commits: list[str]  # `git log --oneline`, newest first
    files: list[FileDiff]
    error: str | None = None
    unlisted: int = 0  # untracked files past UNTRACKED_LISTED
    only: str = ""  # the one file shown, on a page of its own
    since_last: bool = False  # only what changed since your last message

    @property
    def added(self) -> int:
        return sum(f.added for f in self.files)

    @property
    def removed(self) -> int:
        return sum(f.removed for f in self.files)

    @property
    def tree(self) -> list[TreeRow]:
        return file_tree(self.files)


@dataclass(frozen=True)
class TreeRow:
    """A line of the list of changed files, which groups them by folder as a
    file tree does: a folder, once and in full, then the files and folders in
    it, a level further in. A chain of folders that hold nothing but the next
    is one line ("services/payments/src/")."""

    depth: int
    name: str  # a file's name, or a folder's path from the one over it, ending in "/"
    path: str  # from the top of the repo
    file: FileDiff | None = None  # None for a folder
    number: int = 0  # a file's place in the list, from 1, which its diff's anchor names


@dataclass
class _Folder:
    folders: dict[str, _Folder] = field(default_factory=dict[str, "_Folder"])
    files: list[FileDiff] = field(default_factory=list[FileDiff])


def file_tree(files: Sequence[FileDiff]) -> list[TreeRow]:
    """The list of changed files as a tree: in each folder its folders first,
    then its files, each by name. Files at the top of the repo come last."""
    top = _Folder()
    for f in files:
        *folders, _ = f.path.split("/")
        at = top
        for name in folders:
            at = at.folders.setdefault(name, _Folder())
        at.files.append(f)
    number = {id(f): i for i, f in enumerate(files, 1)}
    rows: list[TreeRow] = []

    def walk(folder: _Folder, depth: int, over: str) -> None:
        for name in sorted(folder.folders):
            inner = folder.folders[name]
            while not inner.files and len(inner.folders) == 1:
                (only, inner), *_ = inner.folders.items()
                name = f"{name}/{only}"
            rows.append(TreeRow(depth, f"{name}/", f"{over}{name}/"))
            walk(inner, depth + 1, f"{over}{name}/")
        for f in sorted(folder.files, key=lambda f: f.path):
            name = f.path.rpartition("/")[2]
            rows.append(TreeRow(depth, name, f.path, f, number[id(f)]))

    walk(top, 0, "")
    return rows


def tree_order(files: Sequence[FileDiff]) -> list[FileDiff]:
    """The files in the order the list shows them, for their diffs to follow."""
    return [r.file for r in file_tree(files) if r.file]


# Lines shown. The counts are always whole; a file cut short links to a page
# of its own. Each file has a cap of its own, so one big file (a deleted one,
# say) cannot leave the files after it with nothing shown.
FILE_LINE_LIMIT = 2_000
DIFF_LINE_LIMIT = 20_000  # over all files, to keep the page light
ONE_FILE_LIMIT = 100_000  # on a file's page of its own
UNTRACKED_LIMIT = 50  # untracked files read, to show what they hold
UNTRACKED_LISTED = 200  # untracked files listed; a folder nobody ignored can hold thousands
# Plain paths and a/ b/ prefixes, whatever the user's git config says.
_DIFF = (
    "-c",
    "core.quotePath=false",
    "diff",
    "--no-color",
    "--no-ext-diff",
    "--src-prefix=a/",
    "--dst-prefix=b/",
)


async def diff_since(path: Path, tree: str, only: str = "") -> DiffView:
    """What changed in the checkout since `tree`, a snapshot of it from your
    last message (`git.keep_snapshot`), committed or not. Both sides hold the
    untracked files, so one the session has since changed shows its changes,
    not all of it again. With `only`, as for `git_diff`."""
    ok, status = await git.run(path, "status", "--porcelain", "-z", "--untracked-files=all")
    if not ok:
        return DiffView("", None, [], [], error=status.strip())
    changed, untracked = _status_paths(status)
    now, left_out = await git.snapshot(path)
    ok, diff = await git.run(path, *_DIFF, tree, now) if now else (False, "")
    if not ok:
        error = "Could not compare with your last message; the whole branch still shows."
        return DiffView("", None, [], [], error=error, since_last=True)
    files = parse_diff(diff)
    for f in files:
        f.uncommitted = f.path in changed
        if f.path in untracked:
            f.uncommitted = True
            f.note = UNTRACKED if f.note == "new" else f.note
    if only:
        files = [f for f in files if f.path == only]
        _limit(files, ONE_FILE_LIMIT, ONE_FILE_LIMIT)
    else:
        files = tree_order(files)
        _limit(files, DIFF_LINE_LIMIT, FILE_LINE_LIMIT)
    branch = await git.current_branch(path) or "HEAD"
    return DiffView(
        branch, None, [], files, unlisted=0 if only else left_out, only=only, since_last=True
    )


async def git_diff(path: Path, only: str = "") -> DiffView:
    """The session's work: on a side branch, everything since it left the main
    branch; on the main branch, everything not yet in its upstream; with
    neither, the uncommitted changes. Committed and uncommitted changes are one
    diff against the point the branch started from, and files git does not
    track yet are shown as new. With `only`, just that file, cut much later."""
    ok, status = await git.run(path, "status", "--porcelain", "-z", "--untracked-files=all")
    if not ok:
        return DiffView("", None, [], [], error=status.strip())
    changed, untracked = _status_paths(status)
    commits: list[str] = []
    has_commits, branch = await git.run(path, "rev-parse", "--abbrev-ref", "HEAD")
    if not has_commits:
        # A repo with no commits yet: everything is uncommitted.
        branch, base = "(no commits yet)", None
        ok, diff = await git.run(path, *_DIFF)
    else:
        branch = branch.strip()
        base, since = await _base(path, branch)
        if since is not None:
            ok, log = await git.run(path, "log", "--oneline", f"{since}..HEAD")
            commits = log.splitlines() if ok else []
        ok, diff = await git.run(path, *_DIFF, since or "HEAD")
    files = parse_diff(diff if ok else "")
    for f in files:
        f.uncommitted = f.path in changed
    if only:
        # The whole diff is read either way, so a rename keeps its old path.
        files = [f for f in files if f.path == only]
        files += await asyncio.to_thread(_untracked, path, [n for n in untracked if n == only])
        _limit(files, ONE_FILE_LIMIT, ONE_FILE_LIMIT)
        return DiffView(branch, base, commits, files, only=only)
    files += await asyncio.to_thread(_untracked, path, untracked[:UNTRACKED_LISTED])
    files = tree_order(files)  # the diffs in the list's order, which marks the one in view
    _limit(files, DIFF_LINE_LIMIT, FILE_LINE_LIMIT)
    unlisted = max(0, len(untracked) - UNTRACKED_LISTED)
    return DiffView(branch, base, commits, files, unlisted=unlisted)


_HUNK = re.compile(r"@@ -(\d+)(?:,\d+)? \+(\d+)")


def parse_diff(text: str) -> list[FileDiff]:
    """`git diff` output, one FileDiff per file. Its lines are the hunks; the
    header lines before them become the path and the note."""
    files: list[FileDiff] = []
    current: FileDiff | None = None
    in_hunk = False
    old = new = 0  # the next line's number, before the change and after it
    for line in _lines(text):
        if line.startswith("diff --git "):
            current = FileDiff(_header_path(line.removeprefix("diff --git ")))
            files.append(current)
            in_hunk = False
        elif current is None:
            continue
        elif line.startswith("@@"):
            in_hunk = True
            if starts := _HUNK.match(line):
                old, new = int(starts[1]), int(starts[2])
            current.lines.append(DiffLine("hunk", line))
        elif in_hunk:
            # Inside a hunk the first character says it all, so a removed
            # line reading "--- x" is a removed line, not a header.
            kind = {"+": "add", "-": "del", "\\": "meta"}.get(line[:1], "")
            number = {"del": old, "meta": None}.get(kind, new)
            if kind == "add":
                current.added += 1
            elif kind == "del":
                current.removed += 1
            old += kind in ("del", "")
            new += kind in ("add", "")
            current.lines.append(DiffLine(kind, line, number))
        else:
            _header_line(current, line)
    return files


def _header_path(names: str) -> str:
    """The path in "a/x b/x". Without a rename both halves are the same, so a
    path with " b/" in it still splits right; a rename's "rename to" line
    corrects the guess."""
    rest = names.removeprefix("a/")
    half = (len(rest) - 3) // 2
    if rest[half : half + 3] == " b/" and rest[:half] == rest[half + 3 :]:
        return rest[:half]
    return rest.rsplit(" b/", 1)[-1]


def _header_line(f: FileDiff, line: str) -> None:
    if line.startswith("new file"):
        f.note = "new"
    elif line.startswith("deleted file"):
        f.note = "deleted"
    elif line.startswith("rename from "):
        f.note, f.old_path = "renamed", line.removeprefix("rename from ")
    elif line.startswith("rename to "):
        f.path = line.removeprefix("rename to ")
    elif line.startswith("new mode "):
        f.note = f"mode {line.removeprefix('new mode ')}"
    elif line.startswith("Binary files"):
        f.note = f"{f.note}, binary" if f.note else "binary"
    elif line.startswith("+++ b/"):
        # git ends the name with a tab when it has a space in it
        f.path = line.removeprefix("+++ b/").removesuffix("\t")


def _status_paths(status: str) -> tuple[set[str], list[str]]:
    """From `git status --porcelain -z`: the tracked paths with changes not
    committed, and the untracked files."""
    changed: set[str] = set()
    untracked: list[str] = []
    entries = iter(status.split("\0"))
    for entry in entries:
        if len(entry) < 4:
            continue
        code, name = entry[:2], entry[3:]
        if code == "??":
            untracked.append(name)
            continue
        changed.add(name)
        if code[0] in "RC":
            next(entries, None)  # the path it was renamed or copied from
    return changed, untracked


def _untracked(root: Path, names: Sequence[str]) -> list[FileDiff]:
    """Files git does not track yet, each as a diff that adds all of it. Only
    the first few are read, and only small text files inside the project."""
    files: list[FileDiff] = []
    for i, name in enumerate(names):
        f = FileDiff(name, note=UNTRACKED, uncommitted=True)
        files.append(f)
        path = root / name
        if i >= UNTRACKED_LIMIT or not path.resolve().is_relative_to(root.resolve()):
            continue
        try:
            if not path.is_file() or path.stat().st_size > ARTIFACT_LIMIT:
                continue
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        f.lines = [DiffLine("add", f"+{line}", n) for n, line in enumerate(_lines(text), 1)]
        f.added = len(f.lines)
    return files


def _limit(files: Sequence[FileDiff], budget: int, per_file: int) -> None:
    """Keep at most `per_file` lines of each file and `budget` over them all,
    and count the rest."""
    for f in files:
        keep = min(len(f.lines), per_file, budget)
        if keep < len(f.lines):
            f.left_out = len(f.lines) - keep
            f.lines = f.lines[:keep]
        budget -= keep


def _lines(text: str) -> list[str]:
    """Lines split at newlines only: a form feed or a lone carriage return in
    a file is part of its line, as git counts them."""
    return text.removesuffix("\n").split("\n") if text else []


async def _base(path: Path, branch: str) -> tuple[str | None, str | None]:
    """What the branch is compared with, and the commit where it left it.

    The candidates are the remote's default branch (`origin/main`, say) and
    its local copy (`main` or `master`), but never the branch itself. Of these,
    the one the branch left most recently wins, so a stale local `main` does
    not count work merged in from upstream as the branch's own, and on `main`
    itself the comparison is with `origin/main`: what is not pushed. With no
    candidate, the upstream, if any.
    """
    ok, default = await git.run(
        path, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"
    )
    remote = default.strip() if ok else ""
    names = [remote, remote.removeprefix("origin/"), "main", "master"]
    best: tuple[str, str] | None = None
    for name in dict.fromkeys(n for n in names if n and n != branch):
        ok, fork = await git.run(path, "merge-base", "HEAD", name)
        if not ok:
            continue  # no such branch, or no history in common
        fork = fork.strip()
        if best is None:
            best = (name, fork)
        elif (
            fork != best[1]
            and (await git.run(path, "merge-base", "--is-ancestor", best[1], fork))[0]
        ):
            best = (name, fork)  # the branch left this one later
    if best is not None:
        return best
    ok, upstream = await git.run(
        path, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"
    )
    if not ok:
        return None, None
    ok, fork = await git.run(path, "merge-base", "HEAD", upstream.strip())
    return (upstream.strip(), fork.strip()) if ok else (None, None)
