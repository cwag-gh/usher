"""A scripted agent and a deterministic clock, so no test calls a model."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import uuid
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest

from usher import push, relay, views
from usher.agent import Image, PermissionAsk, SessionListener, SessionSpec, TurnResult
from usher.config import ProjectConfig
from usher.db import CardRow, ProjectRow, Store
from usher.hub import Hub
from usher.usher_agent import ChatImage, Tool, TurnListener, UsherAgent


@dataclass(frozen=True)
class Paused:
    """A turn's end that leaves background work running."""

    text: str
    running: tuple[str, ...]


# A scripted turn: given the prompt and the listener, return the reply text,
# or Paused when the turn leaves background work running.
Handler = Callable[[str, SessionListener], Awaitable[str | Paused]]


@dataclass(frozen=True)
class Sent:
    spec: SessionSpec
    prompt: str
    session: FakeSession
    images: tuple[Image, ...] = ()


class ScriptedAgent:
    """Each message runs the next scripted handler; with none left it echoes."""

    def __init__(self) -> None:
        self.sent: list[Sent] = []
        self.sessions: list[FakeSession] = []
        self.script: deque[Handler] = deque()
        # Each title request: the messages so far and the current title.
        self.title_requests: list[tuple[list[str], str | None]] = []
        self.title_error: Exception | None = None
        # Sessions that run on with no hub, as a relay keeps them, by folder.
        self.running_on: set[Path] = set()
        # Of those, the ones whose relay says no answer is to come.
        self.idle_on_attach: set[Path] = set()
        # Whether its sessions hold a message not yet written, as while a
        # session's `claude` starts.
        self.sending = False
        self.title_gate: asyncio.Event | None = None  # set, a title call waits for it
        # Each one-off request and its system prompt; the answer, or an error.
        self.one_offs: list[tuple[str, str]] = []
        self.one_off_answer = "Drafted title\n\nDrafted body."
        self.one_off_error: Exception | None = None
        # Each session asked to compact, by folder; whether a session takes
        # it (as one running here does); and, if set, what it waits for
        # before saying it is done, from 900K tokens to 40K.
        self.compactions: list[Path] = []
        self.compacts = True
        self.compact_gate: asyncio.Event | None = None
        # Each session asked to stop, by folder; whether a session takes it
        # (as one running here does); and what a stopped turn had said.
        self.stops: list[Path] = []
        self.stoppable = True
        self.said_before_stop = ""
        # Sessions whose `claude` started with an old prompt, by folder; the
        # model each folder's `claude` was started on, where it is not the
        # spec's; each one started again, with why; and, if set, what a
        # refresh waits for before it looks, as one taken up waits to reach
        # its relay.
        self.old_prompt: set[Path] = set()
        self.spawned_on: dict[Path, str] = {}
        self.refreshes: list[Path] = []
        self.restarted: list[tuple[Path, str]] = []
        self.refresh_gate: asyncio.Event | None = None

    def then(self, handler: Handler) -> ScriptedAgent:
        self.script.append(handler)
        return self

    def session(self, spec: SessionSpec, listener: SessionListener) -> FakeSession:
        session = FakeSession(self, spec, listener)
        self.sessions.append(session)
        return session

    def still_running(self, cwd: Path) -> bool:
        return cwd in self.running_on

    async def title(self, prompts: Sequence[str], current: str | None, model: str) -> str | None:
        """Keeps the current title, or names the first message."""
        self.title_requests.append((list(prompts), current))
        if self.title_gate is not None:
            await self.title_gate.wait()
        if self.title_error is not None:
            raise self.title_error
        return current or f"Titled: {prompts[0]}"

    async def one_off(self, request: str, system: str, model: str) -> str:
        self.one_offs.append((request, system))
        if self.one_off_error is not None:
            raise self.one_off_error
        return self.one_off_answer


class FakeSession:
    def __init__(self, agent: ScriptedAgent, spec: SessionSpec, listener: SessionListener) -> None:
        self.agent = agent
        self.spec = spec
        self.listener = listener
        self.session_id = spec.resume
        self.closed = False  # ended, as finishing a task ends it
        self.attached = False  # taken up as it ran on from before a restart
        self.detached = False  # let go of, left running, as when the hub stops
        self._turns: set[asyncio.Task[None]] = set()
        self._answering: set[asyncio.Task[None]] = set()  # turns that answer a message

    async def send(self, prompt: str, images: Sequence[Image] = ()) -> None:
        self.agent.sent.append(Sent(self.spec, prompt, self, tuple(images)))
        handler = self.agent.script.popleft() if self.agent.script else echo
        task = asyncio.create_task(self._turn(handler, prompt))
        self._turns.add(task)
        self._answering.add(task)
        task.add_done_callback(self._turns.discard)
        task.add_done_callback(self._answering.discard)

    async def stop(self) -> bool:
        """Cuts the turn under way short, as the CLI's interrupt does: its
        result says it was stopped. With none under way, a stopped turn with
        no text, as `SdkSession.stop` says it."""
        if not self.agent.stoppable:
            return False
        self.agent.stops.append(self.spec.cwd)
        cut = [t for t in self._answering if not t.done()]
        for task in cut:
            task.cancel()
        await asyncio.gather(*cut, return_exceptions=True)
        text = self.agent.said_before_stop if cut else ""
        result = TurnResult(self.session_id, text, False, answered=bool(cut), stopped=True)
        await self.listener.turn_ended(result)
        return True

    async def attach(self) -> None:
        self.attached = True
        if self.spec.cwd in self.agent.idle_on_attach:
            await self.listener.nothing_under_way()

    def sending(self) -> bool:
        return self.agent.sending

    async def detach(self) -> None:
        self.detached = True
        for task in self._turns:
            task.cancel()
        await asyncio.gather(*self._turns, return_exceptions=True)

    async def close(self) -> None:
        self.closed = True
        for task in self._turns:
            task.cancel()
        await asyncio.gather(*self._turns, return_exceptions=True)

    async def compact(self) -> bool:
        if not self.agent.compacts:
            return False
        self.agent.compactions.append(self.spec.cwd)

        async def done() -> None:
            if self.agent.compact_gate is not None:
                await self.agent.compact_gate.wait()
            await self.listener.compacted(900_000, 40_000, False)

        task = asyncio.create_task(done())
        self._turns.add(task)
        task.add_done_callback(self._turns.discard)
        return True

    async def refresh(
        self, at_rest: Callable[[], bool], model: str, asked: bool = False
    ) -> str | None:
        """Starts again, as far as the test can tell, if its folder is in
        `old_prompt`, or its `claude` was started on another model than
        `model` (`spawned_on`, else its spec's), or `asked`; and no turn of its own runs, and
        `at_rest` holds. Says why, as SdkSession does."""
        if self.agent.refresh_gate is not None:
            await self.agent.refresh_gate.wait()
        cwd = self.spec.cwd
        stale = ["Usher's prompt"] if cwd in self.agent.old_prompt else []
        if self.agent.spawned_on.get(cwd, self.spec.model) != model:
            stale.append("the model")
        busy = any(not t.done() for t in self._turns)
        if not (stale or asked) or busy or not at_rest():
            return None
        self.agent.old_prompt.discard(cwd)
        self.agent.spawned_on.pop(cwd, None)
        self.spec = replace(self.spec, model=model)
        why = "asked" if asked else " and ".join(stale)
        self.agent.refreshes.append(cwd)
        self.agent.restarted.append((cwd, why))
        return why

    async def _turn(self, handler: Handler, prompt: str) -> None:
        if self.session_id is None:
            self.session_id = str(uuid.uuid4())
        await self.listener.session_started(self.session_id)
        await self.listener.activity()
        try:
            out = await handler(prompt, self.listener)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            await self.listener.session_ended(e)
            return
        text, running = (out.text, out.running) if isinstance(out, Paused) else (out, ())
        result = TurnResult(self.session_id, text, False, answered=True, running=running)
        await self.listener.turn_ended(result)


def reading(said: Sequence[views.Entry]) -> Callable[..., list[views.Entry]]:
    """A stand-in for views.transcript that reads `said` as it is when asked,
    so a test can make the session's conversation grow."""

    def transcript(session_id: str, directory: Path, live: bool = False) -> list[views.Entry]:
        return list(said)

    return transcript


class Transcript:
    """A session's transcript as the CLI writes it: one JSON entry a line, each
    pointing at the one before."""

    def __init__(self, path: Path, session_id: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.session_id = session_id
        self.last: str | None = None

    def write(self, type: str, **fields: object) -> str:
        """An entry after the last, unless `fields` give it another parent."""
        entry_id = str(uuid.uuid4())
        entry = {
            "type": type,
            "uuid": entry_id,
            "parentUuid": self.last,
            "sessionId": self.session_id,
            "timestamp": "2026-12-02T12:00:00.000Z",
            **fields,
        }
        with self.path.open("a") as f:
            f.write(json.dumps(entry) + "\n")
        self.last = entry_id
        return entry_id

    def add(self, role: str, text: str, **fields: object) -> str:
        content = text if role == "user" else [{"type": "text", "text": text}]
        return self.write(role, message={"role": role, "content": content}, **fields)

    def compact(self, summary: str, kept: int = 0, auto: bool = False) -> None:
        """What a compaction adds (docs/sdk-notes.md, Step 2 note 26): a
        boundary with no parent, naming the entry it came after; then the
        summary, and, but for the CLI's own (`auto`), the `/compact` that asked
        for it. The last `kept` entries stay in what the model sees: only the
        boundary says so, by their uuids."""
        ids = [json.loads(line)["uuid"] for line in self.path.read_text().splitlines()]
        uuids = ids[len(ids) - kept :]
        self.write(
            "system",
            subtype="compact_boundary",
            content="Conversation compacted",
            parentUuid=None,
            logicalParentUuid=self.last,
            compactMetadata={
                "trigger": "auto" if auto else "manual",
                "preservedMessages": {"uuids": uuids, "allUuids": uuids},
            },
        )
        if auto:
            self.write("attachment", attachment={"type": "file"})
        said = f"This session is being continued from a previous conversation. {summary}"
        self.add("user", said, isCompactSummary=True, isVisibleInTranscriptOnly=True)
        if auto:
            return
        self.add("user", "<local-command-caveat>Not for you.</local-command-caveat>", isMeta=True)
        self.add(
            "user",
            "<command-name>/compact</command-name>\n            "
            "<command-message>compact</command-message>\n            "
            "<command-args></command-args>",
        )
        self.add("user", "<local-command-stdout>Compacted </local-command-stdout>")


async def echo(prompt: str, listener: SessionListener) -> str:
    return f"echo: {prompt}"


def asks(command: str, rules: tuple[str, ...] = ()) -> Handler:
    async def handler(prompt: str, listener: SessionListener) -> str:
        answer = await listener.ask_permission(PermissionAsk("Bash", {"command": command}, rules))
        return f"permission: {answer.value}"

    return handler


def waits(release: asyncio.Event) -> Handler:
    async def handler(prompt: str, listener: SessionListener) -> str:
        await release.wait()
        return f"done: {prompt}"

    return handler


def raises(error: Exception) -> Handler:
    async def handler(prompt: str, listener: SessionListener) -> str:
        raise error

    return handler


def reports_later(text: str, release: asyncio.Event) -> Handler:
    """Answers at once, then later ends a turn of its own, as the CLI does when
    a background task the agent started finishes."""

    async def handler(prompt: str, listener: SessionListener) -> str:
        async def later() -> None:
            await release.wait()
            await listener.activity()
            await listener.turn_ended(TurnResult(None, text, False, answered=False))

        asyncio.get_running_loop().create_task(later())
        return f"started: {prompt}"

    return handler


def starts_agents(text: str, release: asyncio.Event, final: str) -> Handler:
    """Ends its turn with a background agent still at work, as an agent does
    when it waits for reviewers. When `release` is set, the agent finishes and
    the CLI runs a turn of its own that ends with `final` and nothing running."""

    async def handler(prompt: str, listener: SessionListener) -> Paused:
        async def later() -> None:
            await release.wait()
            await listener.activity()
            await listener.turn_ended(TurnResult(None, final, False, answered=False))

        asyncio.get_running_loop().create_task(later())
        return Paused(text, ("Review the code",))

    return handler


class FakeCLI(relay.Transport):
    """A stand-in for a relay's `claude`: answers each control request, and
    each user message with a result (unless `answers` is off); says more when
    told to."""

    def __init__(self) -> None:
        self.out: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self.got: list[dict[str, Any]] = []
        self.closed = False
        self.answers = True

    def say(self, message: dict[str, Any]) -> None:
        self.out.put_nowait(message)

    async def connect(self) -> None:
        pass

    async def write(self, data: str) -> None:
        message = json.loads(data)
        self.got.append(message)
        if message.get("type") == "control_request":
            reply: dict[str, Any] = {
                "subtype": "success",
                "request_id": message["request_id"],
                "response": {},
            }
            self.say({"type": "control_response", "response": reply})
        elif message.get("type") == "user" and self.answers:
            self.say(result(f"echo: {message['message']['content']}", message.get("uuid")))

    async def read_messages(self) -> AsyncIterator[dict[str, Any]]:
        while (message := await self.out.get()) is not None:
            yield message

    async def close(self) -> None:
        self.closed = True
        self.out.put_nowait(None)

    def is_ready(self) -> bool:
        return not self.closed

    async def end_input(self) -> None:
        pass


def result(text: str, answers: str | None = None) -> dict[str, Any]:
    """A result as `claude` says it, answering the message `answers`."""
    return {
        "type": "result",
        "subtype": "success",
        "duration_ms": 1,
        "duration_api_ms": 1,
        "is_error": False,
        "num_turns": 1,
        "session_id": "11111111-1111-4111-8111-111111111111",
        "result": text,
        "uuid": str(uuid.uuid4()),
        "user_message_uuids": [answers] if answers else [],
    }


class Clock:
    """Each call is one second after the last."""

    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        self.now += 1.0
        return self.now


def run_git(repo: Path, *args: str) -> None:
    """git with a name and email set, so commits work on any machine."""
    config = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "-C", str(repo), *config, *args], check=True, capture_output=True)


def make_repo(path: Path) -> Path:
    """A git repo at `path` on main, with one commit."""
    run_git(path, "init", "-q", "-b", "main")
    (path / "README.md").write_text("hello\n")
    run_git(path, "add", ".")
    run_git(path, "commit", "-qm", "start")
    return path


def git_out(repo: Path, *args: str) -> str:
    """What git prints, stripped, as for a commit's sha."""
    done = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    return done.stdout.decode().strip()


def make_origin(repo: Path) -> Path:
    """A bare repo beside `repo`, as its `origin`, with main pushed to it and
    tracking it, as a clone from GitHub would be."""
    origin = repo.parent / f"{repo.name}-origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    run_git(repo, "remote", "add", "origin", str(origin))
    run_git(repo, "push", "-q", "-u", "origin", "main")
    return origin


def commit(repo: Path, name: str, text: str, message: str = "") -> None:
    """Write a file in `repo` and commit it."""
    (repo / name).write_text(text)
    run_git(repo, "add", name)
    run_git(repo, "commit", "-qm", message or f"write {name}")


FAKE_GH = """\
import json, pathlib, subprocess, sys
here = pathlib.Path(__file__).parent
made = here / "gh-pr.json"
args = sys.argv[1:]
with (here / "gh-calls.txt").open("a") as calls:
    calls.write(json.dumps(args) + "\\n")
if args[:2] == ["pr", "view"]:
    if not made.exists():
        sys.exit(print(f'no pull requests found for branch "{args[2]}"', file=sys.stderr) or 1)
    print(made.read_text())
elif args[:2] == ["pr", "create"]:
    title = args[args.index("--title") + 1]
    head = args[args.index("--head") + 1]
    oid = subprocess.run(["git", "rev-parse", head], capture_output=True, text=True).stdout
    pr = {"number": 7, "title": title, "url": "https://github.com/o/r/pull/7", "state": "OPEN"}
    pr["headRefOid"] = oid.strip()
    made.write_text(json.dumps(pr))
    (here / "gh-body.txt").write_text(sys.stdin.read())
    print(pr["url"])
else:
    sys.exit(2)
"""


def fake_gh(folder: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A stand-in for GitHub's `gh`, that keeps one pull request in a file,
    `gh-pr.json` in `folder`; a test may write it, as GitHub would change it."""
    folder.mkdir()
    script = folder / "gh"
    script.write_text(f"#!{sys.executable}\n{FAKE_GH}")
    script.chmod(0o755)
    monkeypatch.setattr(push, "GH", str(script))
    return folder


def gh_calls(folder: Path) -> list[list[str]]:
    return [json.loads(line) for line in (folder / "gh-calls.txt").read_text().splitlines()]


def project_row(store: Store, name: str) -> ProjectRow:
    row = store.project(name)
    assert row is not None
    return row


def card_row(store: Store, card_id: int) -> CardRow:
    row = store.card(card_id)
    assert row is not None
    return row


async def until(predicate: Callable[[], object], limit: float = 2.0) -> None:
    async with asyncio.timeout(limit):
        while not predicate():  # noqa: ASYNC110  (polling hub state is the point here)
            await asyncio.sleep(0.001)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def no_real_gh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No test reaches GitHub: `gh` is missing unless a test fakes it."""
    monkeypatch.setattr(push, "GH", str(tmp_path / "no-gh"))


@pytest.fixture
def projects(tmp_path: Path) -> list[ProjectConfig]:
    configs: list[ProjectConfig] = []
    for name, weight in (("alpha", 1), ("beta", 2)):
        path = tmp_path / name
        path.mkdir()
        configs.append(ProjectConfig(name=name, path=path, model="test-model", weight=weight))
    return configs


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "usher.db"


@pytest.fixture
def store(db_path: Path, projects: list[ProjectConfig]) -> Iterator[Store]:
    s = Store.open(db_path)
    s.sync_projects(projects)
    yield s
    s.close()


@pytest.fixture
def agent() -> ScriptedAgent:
    return ScriptedAgent()


@pytest.fixture
def config_path(tmp_path: Path, projects: list[ProjectConfig]) -> Path:
    """A usher.toml with the projects in it, as the hub was started with."""
    path = tmp_path / "usher.toml"
    tables = [
        f'[[project]]\nname = "{p.name}"\npath = "{p.path}"\nweight = {p.weight}\n'
        for p in projects
    ]
    path.write_text('# Mine.\ndb = "usher.db"\n\n' + "\n".join(tables))
    return path


@pytest.fixture
def hub(
    store: Store, agent: ScriptedAgent, projects: list[ProjectConfig], config_path: Path
) -> Hub:
    h = Hub(store, agent, [p.name for p in projects], clock=Clock(), config=config_path)
    h.recover()
    return h


# The usher agent's model, scripted


Turn = Callable[[str], Awaitable[str]]


class ScriptedBrain:
    """Each turn runs the next scripted step, which may call the agent's tools
    through `UsherAgent.call`, and returns the agent's text."""

    def __init__(self) -> None:
        self.script: list[Turn] = []
        self.asked: list[tuple[str, str | None]] = []  # each prompt, and its session
        self.images: list[list[ChatImage]] = []  # the images with each prompt
        self.failure: Exception | None = None
        self.closed = False
        self.listener: TurnListener | None = None  # the turn's, for a step to search or fetch

    def read(self, tool: str, target: str, refused: str | None = None) -> str | None:
        """A search or fetch, as SdkBrain makes one: refused by its hook while
        the web is not allowed (returning why), else told to the turn's `web`,
        with why the fetch check refused it, if it did."""
        assert self.listener is not None
        held = self.listener.refused()
        if held is not None:
            return held
        self.listener.saw(tool, target, refused)
        return None

    def compact(self) -> None:
        """The CLI compacts the conversation, as a step may have it do."""
        assert self.listener is not None
        self.listener.compacted()

    async def ask(
        self,
        prompt: str,
        session_id: str | None,
        tools: Sequence[Tool],
        images: Sequence[ChatImage] = (),
        listener: TurnListener | None = None,
    ) -> tuple[str, str | None]:
        self.asked.append((prompt, session_id))
        self.images.append(list(images))
        self.listener = listener
        if self.failure is not None:
            raise self.failure
        text = await self.script.pop(0)(prompt) if self.script else "Noted."
        return text, "s-usher"

    async def close(self) -> None:
        self.closed = True


def said(usher: UsherAgent) -> list[tuple[str, str]]:
    """The usher agent's chat, each line its role and its text."""
    return [(r.role, r.text) for r in usher.rows()]
