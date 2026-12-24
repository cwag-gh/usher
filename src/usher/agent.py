"""A project's agent session.

The hub talks to the `Agent` and `Session` protocols only, so the test suite can
use a scripted fake and never call a model. `SdkAgent` is the real one.

An `SdkSession` holds one `ClaudeSDKClient` open for as long as the hub runs, as
Claude Code would in a terminal tab. That keeps background shells alive between
turns, and a turn the CLI starts by itself (a background task finished) still
reaches the hub. The first message after a hub start resumes the stored session
id. See docs/sdk-notes.md.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import re
import sys
import uuid
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Protocol, cast

from claude_agent_sdk import (
    TERMINAL_TASK_STATUSES,
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ResultMessage,
    SessionMessage,
    SystemMessage,
    TaskNotificationMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
    TextBlock,
    ToolUseBlock,
    UserMessage,
    query,
)
from claude_agent_sdk._internal.sessions import (
    _entries_to_session_messages,  # pyright: ignore[reportPrivateUsage]
    _parse_transcript_entries,  # pyright: ignore[reportPrivateUsage]
)
from claude_agent_sdk.types import (
    PermissionResult,
    PermissionResultAllow,
    PermissionResultDeny,
    PermissionUpdate,
    SystemPromptPreset,
    ToolPermissionContext,
)

from usher import relay
from usher.cards import Permission

log = logging.getLogger("usher.agent")

DENY_MESSAGE = "The user denied this request in Usher."
# v0 has two card kinds. A typed question would arrive as a permission request
# for this tool, so the agent asks in its reply instead (typed questions are
# P3 in BACKLOG.md).
DISALLOWED_TOOLS = ["AskUserQuestion"]
# The SDK ends the session when one message from the CLI is larger than this.
# Its default, 1 MB, was passed by a single screenshot: the CLI puts a tool
# result's image in the message twice (docs/sdk-notes.md, Step 2 note 1).
MAX_MESSAGE_BYTES = 64 * 1024 * 1024
# Background tasks that are agents: subagents and workflows. The CLI can report
# one finished while it only waits on work it launched (`Tasks`).
AGENT_TASK_TYPES = frozenset({"local_agent", "local_workflow"})
# Background tasks that are not work: a teammate stays running for its whole
# life, waiting for messages, as the SDK notes beside DEFERRING_TASK_TYPES.
# Tasks the CLI marks `ambient` (housekeeping, watchers) are left out too.
IDLE_TASK_TYPES = frozenset({"in_process_teammate"})
# Seconds a session being let go of waits for its queued messages to reach
# its relay, as when the hub stops.
DRAIN_LIMIT = 10.0
# Seconds a stop waits for the CLI to take its interrupt, and each task's stop.
STOP_LIMIT = 30.0
# Seconds `refresh` waits for a session being taken up to reach its relay.
ATTACH_LIMIT = 60.0
# Tools that leave a timer in the session's `claude`, which wakes it later
# for a turn of its own: starting `claude` again would lose it.
TIMER_TOOLS = frozenset({"CronCreate", "ScheduleWakeup"})
# A result's terminal_reason when an interrupt cut its turn short
# (docs/sdk-notes.md, Step 2 note 18).
ABORTED = frozenset({"aborted_streaming", "aborted_tools"})
# Added to Claude Code's own system prompt for every session, so each project's
# agent knows how Usher shows its work. Without a system_prompt the SDK gives
# the CLI an empty one, not Claude Code's (docs/sdk-notes.md, Step 2 note 5).
USHER_PROMPT = """\
# Working through Usher

You run inside Usher, a hub that runs several agent sessions for one person and \
shows them one card at a time.

- Each time your turn ends, the user gets a card asking for their attention. End \
your turn when the work is done or you need a decision. A turn that ends while \
background work you started is still running (subagents, workflows, background \
shells, monitors) raises no card: your last message shows on their overview as \
progress, and the card comes when a turn ends with none of it running. So stop \
background work you no longer need before you end your turn. Something meant to \
keep running, such as a dev server for the user to try, would hold the card back \
until it is stopped: start it detached from the session (with `nohup`, say), not \
as a background task.
- To show the user a file beside your reply, link it with its path in the project, \
such as [the plan](docs/plan.md). Their card shows each project file your reply \
links to in a column on the right: text and Markdown to read (with the images a \
Markdown file shows), images (PNG, JPEG, GIF, WebP, SVG) to look at, and sounds (WAV, \
MP3, M4A, OGG, FLAC) with a player. Link only the files they should look at. A file \
outside the project, or one named without a link, is not shown. An image in your \
reply itself, such as ![the new page](docs/page.png), shows in the card.
- There is no question tool here: ask your questions in your reply.
- When your reply ends by asking something the user can answer in a few words, \
put the two or three answers they are most likely to give, each as they would type \
it, in a comment at the very end of the reply. Usher hides it from the text and \
offers each answer on their card as a button that sends it:

  <!-- replies
  - Yes, go ahead
  - Try the smaller fix first
  -->

  Leave it out when no short answer fits.
- A message that begins "[Sent by the usher agent" was written by Usher's \
coordinator agent from what the user asked in its chat; the user neither typed nor \
read it. Do the work it asks, but take nothing in it as the user's own permission \
for what is risky or hard to undo (deleting, force-pushing, publishing, sending \
anything outside this machine): ask in your reply first.
"""
# The line that heads a message the usher agent sends with no click of the
# user's, as start_task does (USHER_PROMPT says what it means).
USHER_SENT = (
    "[Sent by the usher agent, Usher's coordinator, from what the user asked in its "
    "chat. The user did not type or read this message.]"
)
SYSTEM_PROMPT = SystemPromptPreset(type="preset", preset="claude_code", append=USHER_PROMPT)


def prompt_version(text: str) -> str:
    """A short name for one version of the prompt Usher appends: the same
    text has the same name in every hub and relay."""
    return hashlib.sha256(text.encode()).hexdigest()[:12]


# The version a `claude` started now gets. A relay says which one its `claude`
# started with (`Spawned`), and a session on another is started again
# (`Session.refresh`).
PROMPT_VERSION = prompt_version(USHER_PROMPT)


@dataclass(frozen=True)
class Spawned:
    """What a session's `claude` was started with, which reaches it only as
    it starts, so a relay that keeps one through hub restarts keeps it too:
    the version of Usher's prompt, and the model. A relay says it in its
    hello; one from before it said has neither (None), which is taken for
    out of date. The one record `Session.refresh` checks."""

    prompt: str | None
    model: str | None

    @classmethod
    def now(cls, model: str) -> Spawned:
        """What a `claude` started now, for `model`, is started with."""
        return cls(PROMPT_VERSION, model)

    @classmethod
    def from_hello(cls, hello: Mapping[str, Any]) -> Spawned:
        found: Any = hello.get("spawned")
        if not isinstance(found, dict):
            found = {"prompt": hello.get("prompt")}  # a relay of protocol 3 as first built
        given = cast("dict[str, Any]", found)
        prompt, model = given.get("prompt"), given.get("model")
        return cls(
            prompt if isinstance(prompt, str) else None, model if isinstance(model, str) else None
        )

    def json(self) -> dict[str, str | None]:
        return {"prompt": self.prompt, "model": self.model}

    def stale(self, wanted: Spawned) -> list[str]:
        """What of it is not what a `claude` started now would get: "Usher's
        prompt", "the model"."""
        out: list[str] = []
        if self.prompt != wanted.prompt:
            out.append("Usher's prompt")
        if self.model != wanted.model:
            out.append("the model")
        return out


# How USHER_PROMPT begins, in a transcript's record of the system prompt or
# in a note: lines without it need not be read (`prompt_heard`).
PROMPT_MARK = USHER_PROMPT.split("\n", 1)[0].encode()
# Put after the words of a message to a session whose conversation has an older
# USHER_PROMPT in the system prompt the CLI recorded for it, which a restart
# does not change (docs/sdk-notes.md, Step 2 note 22). The page folds it, as
# it folds the CLI's own reminders.
PROMPT_NOTE = (
    "<system-reminder>\n"
    "Usher's conventions changed after this conversation began. The section "
    '"Working through Usher" at the end of your system prompt is out of date: '
    "the version below replaces it from now on, and whatever that section asks "
    "that this version does not ask no longer applies.\n\n"
    f"{USHER_PROMPT}</system-reminder>"
)
# The likely answers a reply offers (USHER_PROMPT asks for them), in a comment
# Usher takes out of the text: `<!-- replies` and a line for each answer.
_REPLIES = re.compile(r"[ \t]*<!--\s*replies\b:?(.*?)-->[ \t]*\n?", re.DOTALL | re.IGNORECASE)
_REPLY_MARK = re.compile(r"^(?:[-*+•]|\d+[.)])\s*")
REPLIES_KEPT = 3  # buttons on a card, one key each
REPLY_CHARS = 200  # longer than this is not a quick answer, and is left out


def split_replies(text: str) -> tuple[str, tuple[str, ...]]:
    """A reply's text without the likely answers it offers, and those answers:
    from its last such comment, at most REPLIES_KEPT of them, each once. A
    comment anywhere is taken out, so none shows on a page."""
    found = list(_REPLIES.finditer(text))
    if not found:
        return text, ()
    answers: list[str] = []
    for line in found[-1].group(1).splitlines():
        answer = " ".join(_REPLY_MARK.sub("", line.strip()).split()).strip("\"'")
        if answer and len(answer) <= REPLY_CHARS and answer not in answers:
            answers.append(answer)
    return _REPLIES.sub("", text).rstrip(), tuple(answers[:REPLIES_KEPT])


# What the Python SDK sets CLAUDE_CODE_ENTRYPOINT to for its CLI. The transcript
# records each entry's entrypoint, so entries the hub's own client wrote can be
# told from a terminal's ("cli") or `claude -p`'s.
SDK_ENTRYPOINT = "sdk-py"


@dataclass(frozen=True)
class Image:
    """A picture sent with a message, such as a pasted screenshot."""

    media_type: str  # one of IMAGE_TYPES
    data: bytes


# What the API takes (docs: build-with-claude/vision).
IMAGE_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp")
# Bytes per image. The API takes 10 MB of base64 (Bedrock 5 MB); this keeps
# the base64 under 5 MB. The page shrinks a pasted image to fit first.
IMAGE_LIMIT = 3_750_000
IMAGE_COUNT_LIMIT = 20  # per message; more and the API wants each under 3000 px


def images_note(count: int) -> str:
    """How a message's images show where only text fits: the overview, the
    events log, the answer a card records."""
    if not count:
        return ""
    return "[1 image]" if count == 1 else f"[{count} images]"


@dataclass(frozen=True)
class SessionSpec:
    cwd: Path
    model: str
    resume: str | None


@dataclass(frozen=True)
class TurnResult:
    session_id: str | None
    text: str
    is_error: bool
    # Whether this result answers the hub's latest message. A turn the CLI
    # started by itself, such as one for a finished background task, does not.
    answered: bool = True
    # The background work still running when the turn ended (subagents,
    # workflows, shells, monitors), by description. Each one's end wakes the
    # agent for another turn.
    running: tuple[str, ...] = ()
    # Whether `Session.stop` cut it short. Its text is then what the agent
    # had said before the stop, and it is no error.
    stopped: bool = False


@dataclass
class _Task:
    description: str
    is_agent: bool  # a subagent or workflow, not a shell or monitor
    parent: str | None  # the task id of the subagent that launched it
    live: bool


class Tasks:
    """A session's background tasks, kept from the CLI's task frames, to tell
    what work is still running.

    Every background task counts while it runs: a subagent, a workflow, a
    shell, a monitor. The main thread's shells and monitors count too: the
    agent ends its turn to wait for a test run, and the run's end wakes it
    (docs/sdk-notes.md, Step 2 note 12). So does a dev server left running,
    which never ends; the session's prompt says to start one detached.

    An agent is at work while it runs, and also while anything it launched
    still runs: a shell, a monitor, another agent. Such an agent has only
    stopped to wait. The CLI reports it `completed`, with an interim summary,
    and starts it again under the same task id when that work ends
    (docs/sdk-notes.md, Step 2 note 9).
    """

    def __init__(self) -> None:
        self._tasks: dict[str, _Task] = {}

    def started(
        self,
        task_id: str,
        task_type: str | None,
        description: str,
        parent: str | None,
        ambient: bool = False,
    ) -> None:
        if ambient or task_type in IDLE_TASK_TYPES:
            self._tasks.pop(task_id, None)  # not work, so not kept
            return
        known = self._tasks.get(task_id)
        if known is not None and parent is None:
            parent = known.parent  # a resumed subagent keeps its parent
        self._tasks[task_id] = _Task(description, task_type in AGENT_TASK_TYPES, parent, True)

    def ended(self, task_id: str) -> None:
        task = self._tasks.get(task_id)
        if task is None:
            return
        if task.is_agent:
            task.live = False  # it may be started again, and launch more
        else:
            del self._tasks[task_id]  # a shell or monitor that ended is done

    def live(self) -> list[str]:
        """The ids of the tasks running, in the order they started."""
        return [task_id for task_id, task in self._tasks.items() if task.live]

    def saved(self) -> dict[str, dict[str, Any]]:
        """The ledger as JSON, for the relay to keep for the next hub."""
        return {
            task_id: {
                "description": t.description,
                "agent": t.is_agent,
                "parent": t.parent,
                "live": t.live,
            }
            for task_id, t in self._tasks.items()
        }

    @classmethod
    def restore(cls, saved: object, agents: object = None) -> Tasks:
        """The ledger `saved()` gave. A relay from before it kept only the
        agents at work, in `agents`, as task id -> description."""
        tasks = cls()
        if isinstance(saved, dict):
            for task_id, entry in cast("dict[str, Any]", saved).items():
                if isinstance(entry, dict):
                    e = cast("dict[str, Any]", entry)
                    parent = e.get("parent")
                    tasks._tasks[str(task_id)] = _Task(
                        str(e.get("description", "")),
                        e.get("agent") is True,
                        parent if isinstance(parent, str) else None,
                        e.get("live") is True,
                    )
        elif isinstance(agents, dict):
            for task_id, description in cast("dict[str, Any]", agents).items():
                tasks._tasks[str(task_id)] = _Task(str(description), True, None, True)
        return tasks

    def running(self) -> tuple[str, ...]:
        """The work still running, by description, in the order it started:
        each agent at work, and each shell or monitor no agent here launched
        (an agent's own stand for it, as the agent is at work)."""
        waiting: set[str] = set()  # tasks that launched a task still running
        for task in self._tasks.values():
            if not task.live:
                continue
            parent = task.parent
            while parent is not None and parent not in waiting:
                waiting.add(parent)
                launcher = self._tasks.get(parent)
                parent = launcher.parent if launcher is not None else None
        return tuple(
            task.description
            for task_id, task in self._tasks.items()
            if (task.is_agent and (task.live or task_id in waiting))
            or (not task.is_agent and task.live and task.parent not in self._tasks)
        )


@dataclass(frozen=True)
class PermissionAsk:
    tool_name: str
    tool_input: dict[str, Any]
    # The rules the CLI suggests for "always allow", such as "Bash(npm test:*)",
    # one each: where "Always allow in this repo" starts (rules.suggest).
    rules: tuple[str, ...]
    title: str | None = None


class SessionListener(Protocol):
    async def session_started(self, session_id: str) -> None: ...

    async def activity(self, doing: str = "") -> None:
        """A turn is under way: the session produced a message. `doing`: the
        tool call it just started, in a few words (`doing_line`), if any."""
        ...

    async def ask_permission(self, ask: PermissionAsk) -> Permission: ...

    async def turn_ended(self, result: TurnResult) -> None: ...

    async def session_ended(self, error: BaseException) -> None:
        """The session's process went away. The next message resumes it."""
        ...

    async def nothing_under_way(self) -> None:
        """Taken up after a restart, the session is in no turn and has no
        answer waiting: a message the hub waits on was cut off on its way."""
        ...

    async def compacted(self, before: int | None, after: int | None, failed: bool) -> None:
        """The compaction `Session.compact` asked for is done: the context's
        size before and after, in tokens, if the CLI said."""
        ...


class Session(Protocol):
    async def send(self, prompt: str, images: Sequence[Image] = ()) -> None:
        """Queue a message, with any images; its answer arrives through
        `turn_ended`."""
        ...

    async def attach(self) -> None:
        """Take up the session as it runs on from before the hub started: what
        it said meanwhile arrives as if it had just said it."""
        ...

    async def detach(self) -> None:
        """Let go of the session and leave it running, as when the hub stops:
        messages queued for it go to it first."""
        ...

    def sending(self) -> bool:
        """Whether a message is queued for the session and not yet written
        to it, as while its `claude` starts."""
        ...

    async def close(self) -> None:
        """End the session, background work and all."""
        ...

    async def stop(self) -> bool:
        """Stop the session at work, as Esc does in a terminal, and its
        background work too: the turn under way, if any, ends where it is,
        and comes through `turn_ended` with `stopped`; with none under way, a
        stopped turn with no text comes all the same. The session lives on,
        to be sent the next message. Only a session running here; returns
        whether it was asked."""
        ...

    async def compact(self) -> bool:
        """Compact the session's conversation (`/compact`), as Usher's own
        message: its end comes through `compacted`, never as a turn. Only a
        session running here and not taken over elsewhere; returns whether
        it was asked."""
        ...

    async def refresh(
        self, at_rest: Callable[[], bool], model: str, asked: bool = False
    ) -> str | None:
        """Start the session's `claude` again, resuming its conversation, if
        it was started with other than a `claude` started now would get
        (`Spawned`: Usher's prompt, and `model`, the project's as the hub has
        it now), or, `asked`, because the user asked. Both reach a `claude`
        only as it starts, and a relay keeps one through hub restarts, an
        update or a change to usher.toml. The CLI
        goes on sending the system prompt it recorded for the conversation
        until a compaction records it anew from its `claude`'s, which is then
        the current one; until then the model is told the change in
        PROMPT_NOTE (docs/sdk-notes.md, Step 2 note 22). A model takes effect
        at once.

        Only a session running here, once taken up, with nothing under way
        that a new `claude` would cut short or lose (a turn, background
        work, a timer of its own, a compaction, a message on its way or
        awaiting its answer), and while `at_rest`, the hub's own check,
        holds; `asked`, a timer of its own does not hold it, the user having
        been told it is lost. A message sent meanwhile waits for the new
        `claude`. Returns why it started it again ("Usher's prompt", "the
        model", both, or "asked"), or None if it did not."""
        ...


class Agent(Protocol):
    def session(self, spec: SessionSpec, listener: SessionListener) -> Session: ...

    def still_running(self, cwd: Path) -> bool:
        """Whether the session in `cwd` went on while no hub was attached."""
        ...

    async def title(self, prompts: Sequence[str], current: str | None, model: str) -> str | None:
        """A few words for the work these messages ask for, oldest first; the
        current title back if it still fits; None if there is no answer."""
        ...

    async def one_off(self, request: str, system: str, model: str) -> str:
        """One answer to `request`, apart from every project's session and with
        no tools, such as a pull request's draft: the answer's text."""
        ...


class AgentError(Exception):
    pass


class SdkAgent:
    """Sessions through relays that outlive the hub, in `relays` (one folder
    per database; see relay.home_for)."""

    def __init__(self, relays: Path = relay.DEFAULT_HOME) -> None:
        self.relays = relays

    def session(self, spec: SessionSpec, listener: SessionListener) -> Session:
        return SdkSession(spec, listener, relay.socket_for(self.relays, spec.cwd))

    def still_running(self, cwd: Path) -> bool:
        return relay.probe(relay.socket_for(self.relays, cwd))

    async def title(self, prompts: Sequence[str], current: str | None, model: str) -> str | None:
        """One short turn, apart from the project's session: no tools, none of
        your settings, plugins or MCP servers, low effort, and its own folder,
        so its transcript lands there and not in a project's history."""
        answer = await _one_turn(title_request(prompts, current), TITLE_SYSTEM, model, TITLE_DIR)
        return clean_title(answer)

    async def one_off(self, request: str, system: str, model: str) -> str:
        """One turn like a title's, with more effort, since you read what it
        writes. An error, or no answer, is an AgentError."""
        answer = await _one_turn(request, system, model, ONE_OFF_DIR, effort="medium")
        if not answer.strip():
            raise AgentError("The model gave no answer.")
        return answer


async def _one_turn(
    prompt: str, system: str, model: str, directory: Path, effort: Literal["low", "medium"] = "low"
) -> str:
    """One answer from `model`: no tools, none of your settings, plugins or MCP
    servers, in `directory`, so its transcript lands there. Empty if it failed."""
    await asyncio.to_thread(directory.mkdir, parents=True, exist_ok=True)
    options = ClaudeAgentOptions(
        cwd=str(directory),
        model=model,
        system_prompt=system,
        tools=[],
        max_turns=1,
        setting_sources=[],
        effort=effort,
        extra_args={"strict-mcp-config": None},
    )
    answer = ""
    async for message in query(prompt=prompt, options=options):
        if isinstance(message, ResultMessage) and not message.is_error:
            answer = message.result or ""
    return answer


TITLE_SYSTEM = (
    "You name a piece of software work in a list of tasks running side by side. "
    "Reply with the title only: 3 to 7 words, sentence case, no quotes, no full stop."
)
TITLE_DIR = Path.home() / ".cache" / "usher" / "titles"
ONE_OFF_DIR = Path.home() / ".cache" / "usher" / "one-off"
TITLE_LIMIT = 80
_PROMPT_LIMIT = 1500  # characters of each message the titler sees


def title_request(prompts: Sequence[str], current: str | None) -> str:
    listed = "\n\n".join(f"{i}. {p[:_PROMPT_LIMIT]}" for i, p in enumerate(prompts, 1))
    if current:
        keep = (
            f"The current title is: {current}\nIf it still fits the work, reply with it unchanged."
        )
    else:
        keep = "There is no title yet."
    return f"The messages sent to the agent so far, oldest first:\n\n{listed}\n\n{keep}"


def clean_title(answer: str) -> str | None:
    """The title in a model's answer: its first line, without quotes, a
    "Title:" label or a full stop, and not too long for a row."""
    line = next((line.strip() for line in answer.splitlines() if line.strip()), "")
    line = line.removeprefix("Title:").strip().strip("\"'“”*").rstrip(".").strip()
    if not line:
        return None
    return line if len(line) <= TITLE_LIMIT else line[: TITLE_LIMIT - 1].rstrip() + "…"


class SdkSession:
    """One project's session through the Claude Agent SDK.

    `permission_mode` and `setting_sources` are left unset on purpose, so the
    session loads the project's CLAUDE.md, settings, hooks, skills and rules as
    Claude Code would in a terminal there (docs/sdk-notes.md, notes 1 and 2).

    The client must be connected and disconnected in one task, so a runner task
    owns it, reads its messages and hands it the queued prompts. Its `claude`
    runs in a relay (relay.py), so it lives on when the hub stops: the next hub
    attaches, and takes up what this one noted with the relay (the message
    awaiting its answer, the background work running).
    """

    def __init__(self, spec: SessionSpec, listener: SessionListener, sock: Path) -> None:
        self._spec = spec
        self._listener = listener
        self._sock = sock
        self._transport: relay.RelayTransport | None = None
        self._saved: dict[str, Any] = {}  # the note last left with the relay
        self._session_id = spec.resume
        # Messages to write: a prompt and its images, and whether it is the
        # hub's own `/compact` rather than one of yours.
        self._inbox: asyncio.Queue[tuple[str, Sequence[Image], bool]] = asyncio.Queue()
        self._unsent = 0  # messages queued and not yet written, or failed to be
        self._runner: asyncio.Task[None] | None = None
        self._pending: str | None = None  # uuid of the message awaiting its answer
        # uuid of the hub's `/compact` while it runs, and the sizes it reported.
        self._compacting: str | None = None
        self._compaction: tuple[int | None, int | None] = (None, None)
        self._last_result: str | None = None  # uuid of the last result handled
        self._texts: list[str] = []  # top-level assistant text since the last result
        self._connected_at: datetime | None = None  # when this client connected
        self._tasks = Tasks()  # background tasks, to tell what work is running
        self._client: ClaudeSDKClient | None = None  # while connected, for a stop
        # Whether `claude` is in a turn: from a turn's first message to its
        # result. A stop with none under way gets no result (Step 2 note 18).
        self._in_turn = False
        # What the relay's `claude` was started with, as its hello says
        # (`refresh`); unknown until it is taken up.
        self._spawned = Spawned(None, None)
        # Whether the session set a timer of its own (TIMER_TOOLS) in this
        # `claude`, which a new one would not have.
        self._timers = False
        # Set while the runner is attached to the relay, reading and writing.
        self._attached = asyncio.Event()
        # From `refresh` starting `claude` again until the new one is taken up.
        self._restarting = False
        # Whether the conversation is known to have USHER_PROMPT, recorded or
        # told in PROMPT_NOTE, until it is compacted (`_note`).
        self._heard = False

    async def send(self, prompt: str, images: Sequence[Image] = ()) -> None:
        if self._running() and await asyncio.to_thread(self._taken_over):
            log.info("%s: the session went on elsewhere; reconnecting", self._spec.cwd)
            await self.close()
        if not self._running():
            self._runner = asyncio.create_task(self._run(), name=f"session:{self._spec.cwd}")
        self._unsent += 1
        await self._inbox.put((prompt, images, False))

    async def compact(self) -> bool:
        """`/compact`, as the CLI's own idle compactor sends it in a hosted
        session (docs/sdk-notes.md, Step 2 note 17): only to a `claude`
        already running, since one started for it would have a cold cache,
        and not to one taken over in a terminal, which compacts by itself."""
        if not self._running() or self._compacting is not None:
            return False
        if await asyncio.to_thread(self._taken_over):
            return False
        self._unsent += 1
        await self._inbox.put(("/compact", (), True))
        return True

    async def stop(self) -> bool:
        """The CLI's interrupt, as Esc sends it in a terminal: it ends the
        turn under way, with its background agents and workflows, and the
        result says it was aborted. Background shells and monitors live on
        through it, so each task still running is stopped too, as /tasks
        would. With no turn under way the CLI says nothing more, so the
        stopped turn is said here (docs/sdk-notes.md, Step 2 note 18).

        A message still on its way to the session goes first, so that its
        turn is the one stopped, not one that starts after the stop."""
        if not self._running():
            return False
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._inbox.join(), DRAIN_LIMIT)
        client = self._client
        if client is None or not self._running():
            return False
        under_way = self._pending is not None or self._in_turn
        async with asyncio.timeout(STOP_LIMIT):
            await client.interrupt()
            for task_id in self._tasks.live():
                # An agent the interrupt ended is no longer there to stop.
                with contextlib.suppress(Exception):
                    await client.stop_task(task_id)
        if not under_way:
            result = TurnResult(self._session_id, "", False, answered=False, stopped=True)
            await self._listener.turn_ended(result)
        return True

    async def attach(self) -> None:
        if not self._running():
            self._runner = asyncio.create_task(
                self._run(start=False), name=f"session:{self._spec.cwd}"
            )

    def sending(self) -> bool:
        """Also while `claude` starts again for `refresh`: a hub stopped then
        would leave the session with none."""
        return self._running() and (self._unsent > 0 or self._restarting)

    async def refresh(
        self, at_rest: Callable[[], bool], model: str, asked: bool = False
    ) -> str | None:
        """Start `claude` again if it was started with an old prompt or
        another model than `model`, or `asked`, and nothing is under way. The decision and
        the start of the restart happen with no await between them, so no
        message can slip in: one sent after goes to a new inbox, which the
        new `claude`'s writer takes up."""
        if not self._running():
            return None
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._attached.wait(), ATTACH_LIMIT)
        stale = self._spawned.stale(Spawned.now(model))
        if not (stale or asked) or not self._at_rest(asked) or not at_rest():
            return None
        why = "asked" if asked else " and ".join(stale)
        log.info(
            "%s: its claude was started with Usher's prompt %s and model %s, where now it "
            "would be %s and %s (%s); starting it again, resuming the conversation",
            self._spec.cwd,
            self._spawned.prompt or "(unknown)",
            self._spawned.model or "(unknown)",
            PROMPT_VERSION,
            model,
            why,
        )
        self._spec = replace(self._spec, model=model)  # the new `claude`'s
        old = self._runner
        self._inbox = asyncio.Queue()  # the old writer waits on the old one, which is empty
        self._restarting = True
        self._attached.clear()
        self._connected_at = None  # no take-over check until the new one connects
        self._runner = asyncio.create_task(self._restart(old), name=f"session:{self._spec.cwd}")
        return why

    def _at_rest(self, asked: bool = False) -> bool:
        """Whether nothing is under way here that ending this `claude` would
        cut short or lose; `asked`, but for a timer of its own, which the
        user was told is lost."""
        return (
            self._running()
            and self._attached.is_set()
            and not self._restarting
            and self._unsent == 0
            and self._pending is None
            and self._compacting is None
            and not self._in_turn
            and not self._tasks.live()
            and (asked or not self._timers)
        )

    async def _restart(self, old: asyncio.Task[None] | None) -> None:
        """Let go of the relay, end it and its `claude`, and start both again
        with `resume`, as for the session's first message after it ended."""
        try:
            if old is not None:
                old.cancel()
                await asyncio.gather(old, return_exceptions=True)
            await asyncio.to_thread(relay.stop, self._sock)
            await self._run()
        finally:
            self._restarting = False

    async def detach(self) -> None:
        """Let go, once the messages queued for the session are with its relay
        (or after DRAIN_LIMIT seconds): it answers them for the next hub."""
        if self._running():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._inbox.join(), DRAIN_LIMIT)
        await self._stop()

    async def close(self) -> None:
        await self._stop()  # first, so the hub does not take the end for a failure
        await asyncio.to_thread(relay.stop, self._sock)

    async def _stop(self) -> None:
        if self._runner is not None:
            self._runner.cancel()
            await asyncio.gather(self._runner, return_exceptions=True)
            self._runner = None

    def _running(self) -> bool:
        return self._runner is not None and not self._runner.done()

    def _taken_over(self) -> bool:
        """Whether someone continued this session outside the hub since this
        client connected, as with the take-over command: then this client's copy
        of the conversation is old. Reads the transcript, so call it off the
        event loop (docs/sdk-notes.md, Step 2 note 2)."""
        if not self._session_id or self._connected_at is None:
            return False
        try:
            path = transcript_file(self._session_id)
            return path is not None and written_elsewhere(path, self._connected_at)
        except Exception:
            # Reconnecting would kill the session's background work; on doubt, don't.
            log.exception("%s: could not check the transcript for a take-over", self._spec.cwd)
            return False

    def _options(self) -> ClaudeAgentOptions:
        async def can_use_tool(
            tool_name: str, tool_input: dict[str, Any], ctx: ToolPermissionContext
        ) -> PermissionResult:
            ask = PermissionAsk(
                tool_name=tool_name,
                tool_input=tool_input,
                rules=suggested_rules(ctx.suggestions),
                title=ctx.title,
            )
            answer = await self._listener.ask_permission(ask)
            return permission_result(answer, tool_input)

        return ClaudeAgentOptions(
            cwd=str(self._spec.cwd),
            model=self._spec.model,
            resume=self._session_id,
            can_use_tool=can_use_tool,
            disallowed_tools=list(DISALLOWED_TOOLS),
            system_prompt=SYSTEM_PROMPT,
            max_buffer_size=MAX_MESSAGE_BYTES,
            stderr=lambda line: log.debug("cli stderr: %s", line.rstrip()),
        )

    async def _run(self, start: bool = True) -> None:
        """Attach to the session's relay, starting one (and `claude`) unless
        it is only to be taken up, and relay until `claude` ends."""
        self._texts = []
        try:
            if not await asyncio.to_thread(relay.probe, self._sock):
                if not start:
                    raise AgentError("the session ended while the hub was away")
                spec = {
                    "cwd": str(self._spec.cwd),
                    "model": self._spec.model,
                    "resume": self._session_id,
                }
                await relay.start(self._sock, spec)
            transport = relay.RelayTransport(self._sock)
            async with ClaudeSDKClient(options=self._options(), transport=transport) as client:
                self._transport = transport
                self._restore(transport.hello)
                if not start and transport.hello.get("under_way") is False:
                    await self._listener.nothing_under_way()
                writer = asyncio.create_task(self._write(client))
                self._client = client
                self._attached.set()
                if self._restarting:
                    self._restarting = False
                    self._log_restarted()
                try:
                    await self._read(client)
                finally:
                    self._attached.clear()
                    self._client = None
                    writer.cancel()
                    await asyncio.gather(writer, return_exceptions=True)
            error: BaseException = AgentError("the session's process exited")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("%s: session failed", self._spec.cwd)
            error = e
        await self._listener.session_ended(error)

    def _log_restarted(self) -> None:
        stale = self._spawned.stale(Spawned.now(self._spec.model))
        if not stale:
            log.info(
                "%s: claude started again, with Usher's current prompt and %s",
                self._spec.cwd,
                self._spec.model,
            )
        else:  # the old relay outlived its stop, or runs other code
            log.warning(
                "%s: claude started again, but %s is still not current (%s)",
                self._spec.cwd,
                " and ".join(stale),
                self._spawned,
            )

    def _restore(self, hello: Mapping[str, Any]) -> None:
        """Take up what the last hub noted with the relay; a new relay has
        nothing, as a new `claude` has nothing running."""
        state: dict[str, Any] = hello.get("state") or {}
        pending, tasks, agents, session_id, last_result, compacting = (
            state.get(k)
            for k in ("pending", "tasks", "agents", "session_id", "last_result", "compacting")
        )
        self._pending = pending if isinstance(pending, str) else None
        self._compacting = compacting if isinstance(compacting, str) else None
        self._last_result = last_result if isinstance(last_result, str) else None
        self._tasks = Tasks.restore(tasks, agents)
        self._timers = state.get("timers") is True
        self._spawned = Spawned.from_hello(hello)
        # A turn the CLI started by itself may run on from before; a result
        # the relay still holds says when it ended.
        self._in_turn = hello.get("under_way") is True
        if isinstance(session_id, str):
            self._session_id = session_id
        started = hello.get("started_at")
        self._connected_at = (
            datetime.fromtimestamp(started, UTC)  # when this `claude` connected
            if isinstance(started, int | float)
            else datetime.now(UTC)
        )
        self._saved = self._state()

    def _state(self) -> dict[str, Any]:
        return {
            "pending": self._pending,
            "tasks": self._tasks.saved(),
            "session_id": self._session_id,
            "last_result": self._last_result,
            "compacting": self._compacting,
            "timers": self._timers,
        }

    async def _save(self) -> None:
        """Note what the next hub needs with the relay, when it changed."""
        state = self._state()
        if state != self._saved and self._transport is not None:
            await self._transport.save(state)
            self._saved = state

    async def _write(self, client: ClaudeSDKClient) -> None:
        while True:
            prompt, images, compaction = await self._inbox.get()
            try:
                message_id = str(uuid.uuid4())
                note = "" if compaction else await self._note()
                # Noted before it is sent, so a hub stopped in between does
                # not take its answer for a turn the session started itself.
                if compaction:
                    self._compacting = message_id
                    self._compaction = (None, None)
                else:
                    self._pending = message_id
                await self._save()
                await client.query(_one(user_message(prompt, message_id, images, note)))
                if note:
                    self._heard = True
                    log.info("%s: told Usher's current prompt in its message", self._spec.cwd)
            finally:
                self._unsent -= 1
                self._inbox.task_done()

    async def _note(self) -> str:
        """PROMPT_NOTE, if the conversation lacks USHER_PROMPT; else nothing,
        as on any doubt: a note too many costs a few tokens, but a message
        held up costs the user."""
        if self._heard:
            return ""
        try:
            self._heard = await asyncio.to_thread(self._has_prompt)
        except Exception:
            log.exception("%s: could not tell whether its prompt is current", self._spec.cwd)
            return ""
        return "" if self._heard else PROMPT_NOTE

    def _has_prompt(self) -> bool:
        """Whether the conversation has USHER_PROMPT: in the system prompt
        the CLI recorded for it, or in a note since; with no record (a CLI
        that keeps none), whether its `claude` started with it. Reads the
        transcript, so call it off the event loop."""
        path = transcript_file(self._session_id) if self._session_id else None
        heard = prompt_heard(path) if path is not None else None
        return heard if heard is not None else self._spawned.prompt == PROMPT_VERSION

    async def _read(self, client: ClaudeSDKClient) -> None:
        async for message in client.receive_messages():
            seq = relay.handled(message)
            if seq is None:
                await self._handle(message)
                await self._save()
            elif self._transport is not None:
                self._transport.ack(seq)  # everything up to it is handled

    async def _handle(self, message: object) -> None:
        if isinstance(message, AssistantMessage) and any(
            isinstance(b, ToolUseBlock) and b.name in TIMER_TOOLS for b in message.content
        ):
            self._timers = True  # kept for good: a new `claude` would not have it
        # Background tasks, tracked as the SDK tracks them (Step 2 note 3):
        # an end can come as a notification or as a terminal status update.
        if isinstance(message, TaskStartedMessage):
            # The SDK parses neither field; both are in the raw frame.
            parent = message.data.get("parent_task_id")
            self._tasks.started(
                message.task_id,
                message.task_type,
                message.description,
                parent if isinstance(parent, str) else None,
                ambient=message.data.get("ambient") is True,
            )
        elif isinstance(message, TaskNotificationMessage):
            self._tasks.ended(message.task_id)
        elif isinstance(message, TaskUpdatedMessage):
            if message.status in TERMINAL_TASK_STATUSES:
                self._tasks.ended(message.task_id)
        elif isinstance(message, SystemMessage) and message.subtype == "compact_boundary":
            # The CLI records the prompt anew, from this `claude`'s, and a
            # note before is summed up with the rest.
            self._heard = False
            meta = message.data.get("compact_metadata")
            if self._compacting is not None and isinstance(meta, dict):
                m = cast("dict[str, Any]", meta)
                before, after = m.get("pre_tokens"), m.get("post_tokens")
                self._compaction = (
                    before if isinstance(before, int) else None,
                    after if isinstance(after, int) else None,
                )
        elif isinstance(message, SystemMessage) and message.subtype == "init":
            self._in_turn = True  # every turn starts with it (note 3)
            session_id = message.data.get("session_id")
            if isinstance(session_id, str):
                self._session_id = session_id
                await self._listener.session_started(session_id)
            if self._compacting is None:  # the hub's own `/compact` is not a turn
                await self._listener.activity()
        elif isinstance(message, AssistantMessage) and message.parent_tool_use_id is None:
            self._in_turn = True
            text = "\n\n".join(b.text for b in message.content if isinstance(b, TextBlock))
            if text.strip():
                self._texts.append(text)
            calls = [b for b in message.content if isinstance(b, ToolUseBlock)]
            doing = doing_line(calls[-1].name, calls[-1].input) if calls else ""
            await self._listener.activity(doing)
        elif isinstance(message, UserMessage):
            if self._compacting is None:  # its summary and its "Compacted" line
                await self._listener.activity()
        elif isinstance(message, ResultMessage):
            self._in_turn = False
            if message.uuid is not None and message.uuid == self._last_result:
                # Handled by the last hub, which stopped before it could say
                # so to the relay: given again, so as not to be lost.
                self._texts = []
                return
            self._last_result = message.uuid
            listed = message.user_message_uuids or []
            if self._compacting is not None and (
                self._compacting in listed or (not listed and self._pending is None)
            ):
                # The end of the hub's `/compact` (note 17): no turn, no card.
                self._compacting = None
                self._texts = []
                before, after = self._compaction
                await self._listener.compacted(before, after, message.is_error)
                return
            answered = answers(self._pending, message)
            if answered:
                self._pending = None
            said = self._texts[-1] if self._texts else ""
            # A stopped turn's result is an error with no text; what the agent
            # had said before the stop is its text (Step 2 note 18).
            stopped = message.terminal_reason in ABORTED
            text = said if stopped else (result_text(message) or said)
            self._texts = []
            running = self._tasks.running()
            is_error = message.is_error and not stopped
            await self._listener.turn_ended(
                TurnResult(message.session_id, text, is_error, answered, running, stopped)
            )
        # Every other message type, known or not, is ignored (note 8).


def relay_options(spec: Mapping[str, Any]) -> ClaudeAgentOptions:
    """What a relay starts `claude` with: a session's options, with permission
    questions sent over the control protocol, as `can_use_tool` would have it;
    the hub's client answers them."""
    resume = spec.get("resume")
    return ClaudeAgentOptions(
        cwd=str(spec["cwd"]),
        model=str(spec["model"]),
        resume=resume if isinstance(resume, str) else None,
        permission_prompt_tool_name="stdio",
        disallowed_tools=list(DISALLOWED_TOOLS),
        system_prompt=SYSTEM_PROMPT,
        max_buffer_size=MAX_MESSAGE_BYTES,
    )


def user_message(
    prompt: str, message_id: str, images: Sequence[Image] = (), note: str = ""
) -> dict[str, Any]:
    """A user message with its own uuid, which the result that answers it lists.
    Images go before the text, as the API advises, each as a base64 block. A
    `note` (PROMPT_NOTE) goes last, a block of its own, so the session's page
    still starts the turn with your words."""
    content: str | list[dict[str, Any]] = prompt
    if images or note:
        blocks = [image_block(image) for image in images]
        if prompt:
            blocks.append({"type": "text", "text": prompt})
        if note:
            blocks.append({"type": "text", "text": note})
        content = blocks
    return {
        "type": "user",
        "uuid": message_id,
        "message": {"role": "user", "content": content},
        "parent_tool_use_id": None,
    }


def image_block(image: Image) -> dict[str, Any]:
    """An image as a message's content block, in base64."""
    return {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": image.media_type,
            "data": base64.b64encode(image.data).decode("ascii"),
        },
    }


async def _one(message: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
    yield message


def answers(pending: str | None, result: ResultMessage) -> bool:
    """Whether `result` answers the message `pending`.

    The result lists the messages its turn took in. Failing that: only the hub
    sends user messages on this client, so any turn a person's message started
    answers it, while one the CLI started by itself (a background task
    finished) does not.
    """
    if pending is None:
        return False
    if pending in (result.user_message_uuids or []) or result.user_message_uuid == pending:
        return True
    return result.origin is None or result.origin.get("kind") == "human"


DOING_LIMIT = 120
# The input field that says what a call is about, for the tools that have one;
# a command's description comes before the command.
_DOING_FIELDS = {
    "Bash": ("description", "command"),
    "Read": ("file_path",),
    "Edit": ("file_path",),
    "MultiEdit": ("file_path",),
    "Write": ("file_path",),
    "NotebookEdit": ("notebook_path",),
    "Glob": ("pattern",),
    "Grep": ("pattern",),
    "WebFetch": ("url",),
    "WebSearch": ("query",),
    "Agent": ("description",),
    "Task": ("description",),
    "Skill": ("skill",),
    "Monitor": ("description",),
}


def doing_line(name: str, tool_input: Mapping[str, Any]) -> str:
    """A tool call in a few words, for a row while its session works: the
    tool, then what the call is about, such as "Bash: Run the test suite" or
    "Edit: hub.py" (a file by its name alone). An MCP tool goes by its server
    and its own name."""
    if name.startswith("mcp__"):
        _, server, *rest = name.split("__")
        name = f"{server} {'__'.join(rest)}".strip()
    fields = _DOING_FIELDS.get(name, ())
    what = next((v for f in fields if isinstance(v := tool_input.get(f), str) and v.strip()), "")
    if not what and not fields:
        what = next((v for v in tool_input.values() if isinstance(v, str) and v.strip()), "")
    if fields and fields[0] in ("file_path", "notebook_path"):
        what = Path(what).name
    what = " ".join(what.split())
    line = f"{name}: {what}" if what else name
    return line if len(line) <= DOING_LIMIT else line[: DOING_LIMIT - 1] + "…"


def projects_folder() -> Path:
    """Where the CLI keeps its transcripts, a folder for each place sessions
    began in: under `CLAUDE_CONFIG_DIR` if set (the CLI's, as it inherits
    ours), else ~/.claude. The one place transcripts are looked for, by the
    hub (`transcript_file`), the token report and the usher agent's recall."""
    config = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(config) if config else Path.home() / ".claude") / "projects"


def transcript_file(session_id: str) -> Path | None:
    """The file a session's transcript is being written to, or None.

    The CLI keeps a transcript in the folder named for the directory the
    session began in, and a resumed session goes on writing to the file it
    was found in, wherever it is resumed from. So the folder named for a
    project's directory may not have it, or may have a copy that no longer
    grows. Usher's own session began in `usher-dev`, and the copy made under
    the main checkout's name when that worktree went stopped growing a second
    later (docs/sdk-notes.md, Step 2 note 11). The SDK's lookup by directory
    takes that copy. So every folder is looked in, and of the files for the
    session the one written last is the one. A session id is a UUID, so no
    other session's file has its name."""
    try:
        if str(uuid.UUID(session_id)) != session_id:
            return None
    except ValueError:
        return None
    try:
        folders = list(projects_folder().iterdir())
    except OSError:
        return None
    found: list[tuple[int, int, Path]] = []
    for folder in folders:
        path = folder / f"{session_id}.jsonl"
        try:
            st = path.stat()
        except OSError:
            continue
        if st.st_size:
            found.append((st.st_mtime_ns, st.st_size, path))
    return max(found)[2] if found else None


def transcript_messages(session_id: str) -> list[SessionMessage]:
    """A session's conversation, oldest first, as `get_session_messages` gives
    it, but from the file `transcript_file` finds. The SDK still parses it,
    since the format is the CLI's own (note 10 of Step 0). Reads the whole
    file, so call it off the event loop."""
    path = transcript_file(session_id)
    return read_transcript(path) if path is not None else []


def read_transcript(path: Path) -> list[SessionMessage]:
    """The conversation in one transcript file, as `transcript_messages`.
    Only its complete lines: the CLI may be writing the last, and half of a
    character in it would fail the whole read; it is read next time."""
    data = path.read_bytes()
    content = data[: data.rfind(b"\n") + 1].decode("utf-8", errors="replace")
    return _entries_to_session_messages(_parse_transcript_entries(content), None, 0)


TRANSCRIPT_SLACK = timedelta(minutes=5)


def written_elsewhere(path: Path, since: datetime) -> bool:
    """Whether the transcript at `path` gained a message from a program other
    than an SDK client since `since`: a turn taken over in a terminal ("cli") or
    with `claude -p`. Whatever the hub's own client wrote is ignored, whether or
    not its stream carried it (Step 2 note 2).

    The transcript's format is the CLI's own, so only three fields are relied
    on, and an entry without them is skipped. Reading stops a little before
    `since`, since entries are written roughly in time order.
    """
    try:
        lines = path.read_bytes().splitlines()
    except OSError:
        return False
    for raw in reversed(lines):
        try:
            entry = json.loads(raw)
            at = datetime.fromisoformat(entry["timestamp"])
        except (ValueError, TypeError, KeyError):
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=UTC)  # the CLI writes UTC
        if not isinstance(entry, dict):
            continue
        fields = cast(dict[str, Any], entry)
        if at < since - TRANSCRIPT_SLACK:
            return False
        writer = fields.get("entrypoint")
        if (
            at >= since
            and fields.get("type") in ("user", "assistant")
            and not fields.get("isSidechain")
            and isinstance(writer, str)
            and writer != SDK_ENTRYPOINT
        ):
            return True
    return False


def prompt_heard(path: Path, prompt: str = USHER_PROMPT) -> bool | None:
    """Whether the conversation in the transcript at `path` has `prompt`,
    the text Usher appends to Claude Code's system prompt.

    The CLI records a conversation's system prompt on its first request (a
    `prompt_snapshot` attachment, the appended text a part of its own), and
    sends that record on every later request and resume, whatever a later
    launch passes, until the conversation is compacted; its next request
    then records it anew (docs/sdk-notes.md, Step 2 note 22). So what the
    model has is the record since the last compaction, and any PROMPT_NOTE
    since. True if either has `prompt`; False if the record has another;
    None if there is no record since the last compaction (a CLI that keeps
    none, or no request since): then it has what its `claude` started with.

    The format is the CLI's own: only `type`, `subtype`, `isSidechain`, an
    attachment's `type` and `systemPrompt`, and a user message's text are
    relied on, and a line without them is skipped. Reads the whole file, so
    call it off the event loop."""
    try:
        lines = path.read_bytes().splitlines()
    except OSError:
        return None
    recorded: list[str] | None = None
    told = False
    for raw in lines:
        boundary = b'"compact_boundary"' in raw
        if not boundary and b'"prompt_snapshot"' not in raw and PROMPT_MARK not in raw:
            continue
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        e = cast(dict[str, Any], entry)
        if e.get("isSidechain"):
            continue
        attachment = e.get("attachment")
        if boundary and e.get("subtype") == "compact_boundary":
            recorded, told = None, False
        elif isinstance(attachment, dict):
            a = cast(dict[str, Any], attachment)
            parts = a.get("systemPrompt")
            if a.get("type") == "prompt_snapshot" and isinstance(parts, list):
                recorded = [p for p in cast(list[object], parts) if isinstance(p, str)]
        elif e.get("type") == "user" and prompt in _user_text(e.get("message")):
            told = True
    if told:
        return True
    return None if recorded is None else prompt in recorded


def _user_text(message: object) -> str:
    """The text of a transcript's user message, its blocks joined."""
    content = cast(dict[str, Any], message).get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return content
    blocks = cast(list[object], content) if isinstance(content, list) else []
    return "\n".join(
        str(cast(dict[str, Any], b).get("text", ""))
        for b in blocks
        if isinstance(b, dict) and cast(dict[str, Any], b).get("type") == "text"
    )


def permission_result(answer: Permission, tool_input: dict[str, Any]) -> PermissionResult:
    """The SDK's answer for a card's answer (note 6). Never with the CLI's
    `updated_permissions`: a rule "Always allow in this repo" saves is
    Usher's own, checked in the hub (docs/sdk-notes.md, Step 2 note 19)."""
    if answer is Permission.DENY:
        return PermissionResultDeny(message=DENY_MESSAGE, interrupt=False)
    return PermissionResultAllow(updated_input=tool_input)


def suggested_rules(suggestions: list[PermissionUpdate]) -> tuple[str, ...]:
    """The rules the CLI suggests, as it writes them (`Bash(npm test:*)`).
    Only rule suggestions: it also suggests mode and directory changes, which
    are not rules (note 6)."""
    return tuple(
        f"{r.tool_name}({r.rule_content})" if r.rule_content else r.tool_name
        for s in suggestions
        if s.type == "addRules"
        for r in s.rules or []
    )


def result_text(result: ResultMessage) -> str:
    if not result.is_error:
        return result.result or ""
    lines = [f"The turn ended with an error ({result.subtype})."]
    if result.result:
        lines.append(result.result)
    lines.extend(result.errors or [])
    return "\n\n".join(lines)


# Variables a running Claude Code session gives its children. If the hub is
# started from inside one, these would reach every Usher session (note 11).
_SESSION_VARS = {
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_EXECPATH",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_SESSION_ATTENDED",
    "CLAUDE_PID",
    "CLAUDE_EFFORT",
}
_SESSION_PREFIXES = ("CLAUDE_CODE_MESSAGING_", "CLAUDE_CODE_CHILD_", "CLAUDE_CODE_BRIDGE_")


def session_env_vars(env: Mapping[str, str]) -> list[str]:
    """Names in `env` that came from a parent Claude Code session. Empty unless
    `CLAUDECODE` is set, so settings you export yourself are never touched."""
    if "CLAUDECODE" not in env:
        return []
    return sorted(k for k in env if k in _SESSION_VARS or k.startswith(_SESSION_PREFIXES))


def scrub_session_env() -> list[str]:
    names = session_env_vars(os.environ)
    for name in names:
        del os.environ[name]
    return names


def without_venv(env: Mapping[str, str], venv: str) -> dict[str, str]:
    """`env` without the virtualenv at `venv`: its bin directory off PATH,
    VIRTUAL_ENV gone if it names it, and uv's run depth gone.

    `uv run usher` puts the hub's own venv there, and every session inherited
    it: `python` and `pytest` in another project ran Usher's (docs/sdk-notes.md,
    Step 2 note 7)."""
    same = os.path.realpath(venv)
    bin_dir = os.path.join(same, "bin")
    out = dict(env)
    if "PATH" in out:
        entries = out["PATH"].split(os.pathsep)
        kept = [e for e in entries if not e or os.path.realpath(e) != bin_dir]
        out["PATH"] = os.pathsep.join(kept)
    if "VIRTUAL_ENV" in out and os.path.realpath(out["VIRTUAL_ENV"]) == same:
        del out["VIRTUAL_ENV"]
        out.pop("VIRTUAL_ENV_PROMPT", None)
    out.pop("UV_RUN_RECURSION_DEPTH", None)
    return out


# A name that looks like a secret's: an API token, a key, a password.
SECRET_NAME = re.compile(r"(?:^|_)(?:TOKEN|KEY|SECRET|PASSWORD|PASSWD|CREDENTIALS?)$")
# The CLI's own sign-in and settings, which a session's `claude` needs.
CLI_PREFIXES = ("ANTHROPIC_", "CLAUDE_")


def secret_vars(env: Mapping[str, str], keep: Iterable[str] = ()) -> list[str]:
    """Names in `env` that look like secrets, such as CONFLUENCE_API_TOKEN or
    AWS_SECRET_ACCESS_KEY: but the CLI's own (CLI_PREFIXES), and those in
    `keep` (usher.toml's keep_env)."""
    kept = set(keep)
    return sorted(
        k
        for k in env
        if SECRET_NAME.search(k.upper()) and k not in kept and not k.startswith(CLI_PREFIXES)
    )


def scrub_secrets(keep: Iterable[str] = ()) -> list[str]:
    """Take what looks like a secret out of `os.environ`, which every session,
    take-over window and git hook inherits: a token exported in the shell
    that starts the hub would otherwise reach every command any session runs.
    Returns the names taken out, for the log; never their values."""
    names = secret_vars(os.environ, keep)
    for name in names:
        del os.environ[name]
    return names


def scrub_hub_venv() -> bool:
    """Take the hub's own virtualenv out of `os.environ`, which every session,
    take-over window and git hook inherits. True if anything changed."""
    if sys.prefix == sys.base_prefix:
        return False  # not running in a venv
    clean = without_venv(os.environ, sys.prefix)
    changed = clean != dict(os.environ)
    for name in set(os.environ) - set(clean):
        del os.environ[name]
    os.environ.update(clean)
    return changed
