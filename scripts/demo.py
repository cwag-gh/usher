"""A demo hub with made-up projects, for the README's screenshots.

    uv run python scripts/demo.py           # writes docs/overview.png and docs/card.png
    uv run python scripts/demo.py --serve   # the same demo, served until Ctrl-C

Everything in it is invented: four small repos (todo-app, weather-cli, blog and
recipe-api) and their tasks' worktrees, made in a scratch folder; transcripts
for their sessions; cards; and a chat with the usher agent. No model is called
and no relay is started: a stand-in agent answers any message with a note that
this is a demo. The screenshots come from headless Chrome over its DevTools
pipe, as tests/test_browser.py drives it (set USHER_CHROME to use another).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import datetime as dt
import json
import math
import os
import re
import select
import shutil
import socket
import struct
import subprocess
import threading
import time
import uuid
import wave
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, cast

import uvicorn

from usher import views
from usher.agent import Image, PermissionAsk, SessionListener, SessionSpec, TurnResult
from usher.cards import CardState, Kind, RunState
from usher.config import DEFAULT_MODEL, ProjectConfig
from usher.db import Store
from usher.hub import Hub, task_slug
from usher.usher_agent import BRIEF, ChatImage, Tool, TurnListener
from usher.web import create_app

ROOT = Path(__file__).resolve().parent.parent
MARK = ".usher-demo"  # in the scratch folder, so only a folder this made is ever wiped
MODEL = DEFAULT_MODEL
DEMO_REPLY = "_This is a demo: no agent runs here, so nothing was done._"
MAC_CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
WIDTH, HEIGHT, SCALE = 1440, 900, 2


# The scratch repos


def git(repo: Path, *args: str) -> str:
    config = ["-c", "user.name=Demo", "-c", "user.email=demo@example.com"]
    config += ["-c", "commit.gpgsign=false", "-c", "init.defaultBranch=main"]
    done = subprocess.run(
        ["git", "-C", str(repo), *config, *args], check=True, capture_output=True, text=True
    )
    return done.stdout


def write(repo: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def make_repo(path: Path, files: dict[str, str]) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q")
    write(path, files)
    git(path, "add", ".")
    git(path, "commit", "-qm", "Start")
    return path


def worktree(repo: Path, branch: str) -> Path:
    """A task's worktree, where Usher puts one: `<repo>_worktrees/<branch>`."""
    path = repo.parent / f"{repo.name}_worktrees" / branch
    git(repo, "worktree", "add", "-q", "-b", branch, str(path))
    return path


def commit(repo: Path, files: dict[str, str], message: str) -> None:
    write(repo, files)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", message)


def chime(path: Path) -> None:
    """A short two-note chime, E5 then A5, each fading out."""
    rate, length = 22050, 0.6
    frames = bytearray()
    for i in range(int(rate * length)):
        t = i / rate
        sample = 0.0
        for start, freq in ((0.0, 659.25), (0.15, 880.0)):
            if t >= start:
                u = t - start
                sample += math.sin(2 * math.pi * freq * u) * min(1.0, u / 0.005) * math.exp(-u * 7)
        frames += struct.pack("<h", int(max(-1.0, min(1.0, sample * 0.25)) * 32767))
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))


TODO_FILES = {
    "README.md": "# todo-app\n\nA small command-line todo list with due times.\n",
    "pyproject.toml": '[project]\nname = "todo-app"\nversion = "0.3.0"\n',
    "src/todo/__init__.py": "",
    "src/todo/cli.py": (
        "import argparse\n\n\ndef main() -> None:\n"
        '    parser = argparse.ArgumentParser(prog="todo")\n'
        '    parser.add_argument("command", choices=["add", "list", "done"])\n'
        "    parser.parse_args()\n"
    ),
    "src/todo/reminders.py": (
        '"""Reminders for tasks whose due time has passed."""\n\n'
        "from todo.store import Task\n\n\n"
        "def overdue(tasks: list[Task], now: float) -> list[Task]:\n"
        "    return [t for t in tasks if t.due is not None and t.due <= now and not t.done]\n"
    ),
    "tests/test_reminders.py": (
        "from todo.reminders import overdue\n\n\ndef test_nothing_due() -> None:\n"
        "    assert overdue([], 0.0) == []\n"
    ),
}

REMINDERS_WITH_CHIME = (
    '"""Reminders for tasks whose due time has passed, with a chime."""\n\n'
    "import os\nfrom pathlib import Path\n\n"
    "from todo.sound import play\nfrom todo.store import Task\n\n"
    'CHIME = Path(__file__).parent.parent.parent / "assets" / "sounds" / "reminder-chime.wav"\n\n\n'
    "def overdue(tasks: list[Task], now: float) -> list[Task]:\n"
    "    return [t for t in tasks if t.due is not None and t.due <= now and not t.done]\n\n\n"
    "def remind(tasks: list[Task], now: float, chimed: set[int], quiet: bool = False) -> None:\n"
    '    """Chime once for each task that has just fallen due; never twice for one task."""\n'
    "    due = [t for t in overdue(tasks, now) if t.id not in chimed]\n"
    '    if due and not (quiet or os.environ.get("TODO_QUIET") == "1"):\n'
    "        play(CHIME)\n"
    "    chimed.update(t.id for t in due)\n"
)

SOUND_NOTES = """\
# Reminder sound

A two-note chime, made by `scripts/make_chime.py` with the standard library's
`wave` module, so the app gains no dependency.

| | |
| --- | --- |
| Length | 0.6 s |
| Notes | E5 (659 Hz), then A5 (880 Hz), 0.15 s apart |
| Envelope | 5 ms attack, exponential decay |
| Level | peaks at about -12 dBFS |
| Format | 22.05 kHz, mono, 16-bit WAV, 26 KB |

## When it plays

Once, when a task passes its due time, and never twice for the same task.
`--quiet`, or `TODO_QUIET=1`, turns it off.

## Dropped

- **A single beep at 1 kHz.** Clear, but it sounded like an error.
- **Three rising notes.** Pleasant, but at 1.1 s it outlasted a glance at the list.
"""

WEATHER_FILES = {
    "README.md": "# weather-cli\n\n`weather Berlin --days 3` prints a daily forecast.\n",
    "pyproject.toml": '[project]\nname = "weather-cli"\nversion = "1.2.0"\n',
    "src/weather/__init__.py": "",
    "src/weather/cli.py": (
        "import argparse\n\n\ndef main() -> None:\n"
        '    parser = argparse.ArgumentParser(prog="weather")\n'
        '    parser.add_argument("place")\n'
        '    parser.add_argument("--days", type=int, default=3)\n'
        "    parser.parse_args()\n"
    ),
    "src/weather/forecast.py": (
        '"""Fetch forecasts from the Open-Meteo API."""\n\n'
        'API = "https://api.open-meteo.com/v1/forecast"\n'
    ),
}

BLOG_FILES = {
    "README.md": "# blog\n\nA static blog: Markdown in `posts/`, built with `make build`.\n",
    "Makefile": "build:\n\tpython -m blog.build\n",
    "src/blog/build.py": '"""Build the site from posts/ into site/."""\n',
    "posts/2026-11-18-plain-text-notes.md": "# Plain-text notes, three years on\n\n...\n",
    "notes/sqlite-wal.md": (
        "- WAL = readers don't block the writer, writer doesn't block readers\n"
        "- checkpoint moves pages back into the main file\n"
        "- -wal and -shm files: don't copy the db without them\n"
        "- synchronous=NORMAL is fine in WAL mode for most apps\n"
    ),
}

BLOG_POST = """\
# What SQLite's WAL mode changes

SQLite's default journal copies each page it is about to change into a
rollback journal, then writes the change into the database file itself. A
reader has to wait while that happens. Write-ahead logging turns this around:
changes are appended to a separate `-wal` file, and the database file is left
alone until a *checkpoint* copies them back.

```
 writer ──append──▶ app.db-wal ──checkpoint──▶ app.db
 readers ◀────────── both, at their own snapshot
```

## What you notice

- **Readers stop waiting for the writer**, and the writer stops waiting for readers.
- **Two more files appear**, `-wal` and `-shm`. Copy all three, or none.
- **`synchronous = NORMAL` becomes safe enough** for most apps, and much faster.

## When not to

On a network filesystem, or when many processes on different machines share
the file. WAL needs shared memory, and that means one machine.
"""

RECIPE_FILES = {
    "README.md": "# recipe-api\n\nA small JSON API for a recipe collection.\n",
    "app.py": "from fastapi import FastAPI\n\napp = FastAPI()\n",
}


# Transcripts, as the CLI writes them


class Transcript:
    """A session's transcript: one JSON entry a line, each pointing at the one
    before, in the folder the CLI names for the session's directory."""

    def __init__(self, config_dir: Path, cwd: Path, session_id: str) -> None:
        folder = config_dir / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", os.path.realpath(cwd))
        folder.mkdir(parents=True, exist_ok=True)
        self.path = folder / f"{session_id}.jsonl"
        self.session_id = session_id
        self.cwd = cwd
        self.last: str | None = None

    def _add(self, role: str, content: object) -> None:
        entry_id = str(uuid.uuid4())
        entry = {
            "type": role,
            "uuid": entry_id,
            "parentUuid": self.last,
            "sessionId": self.session_id,
            "timestamp": dt.datetime.now(dt.UTC).isoformat(),
            "message": {"role": role, "content": content},
        }
        with self.path.open("a") as f:
            f.write(json.dumps(entry) + "\n")
        self.last = entry_id

    def you(self, text: str) -> Transcript:
        self._add("user", text)
        return self

    def agent(self, text: str) -> Transcript:
        self._add("assistant", [{"type": "text", "text": text}])
        return self

    def tool(self, name: str, tool_input: dict[str, Any], result: str | None = None) -> Transcript:
        """A tool call, and its result unless it is still waiting for one."""
        call_id = f"toolu_{uuid.uuid4().hex[:20]}"
        if "file_path" in tool_input:  # the CLI's are absolute
            tool_input = {**tool_input, "file_path": str(self.cwd / tool_input["file_path"])}
        self._add(
            "assistant", [{"type": "tool_use", "id": call_id, "name": name, "input": tool_input}]
        )
        if result is not None:
            self._add("user", [{"type": "tool_result", "tool_use_id": call_id, "content": result}])
        return self


# A stand-in agent: no model, no relay


class DemoSession:
    def __init__(
        self, spec: SessionSpec, listener: SessionListener, ask: PermissionAsk | None
    ) -> None:
        self.spec = spec
        self.listener = listener
        self.ask = ask
        self.session_id = spec.resume or str(uuid.uuid4())
        self._tasks: set[asyncio.Task[Any]] = set()

    def _start(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def send(self, prompt: str, images: Sequence[Image] = ()) -> None:
        async def answer() -> None:
            await self.listener.session_started(self.session_id)
            await self.listener.activity()
            await asyncio.sleep(1.5)
            await self.listener.turn_ended(TurnResult(self.session_id, DEMO_REPLY, False))

        self._start(answer())

    async def attach(self) -> None:
        """A session that was asking permission asks again, as a relay's does
        of a hub that starts while it waits."""
        if self.ask is not None:
            self._start(self.listener.ask_permission(self.ask))

    def sending(self) -> bool:
        return False  # a message is answered at once; nothing waits to be written

    async def _stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def detach(self) -> None:
        await self._stop()

    async def close(self) -> None:
        await self._stop()

    async def compact(self) -> bool:
        return False  # the demo's conversations are short, and made up

    async def refresh(
        self, at_rest: Callable[[], bool], model: str, asked: bool = False
    ) -> str | None:
        return None  # it has no `claude`, nor a prompt or a model

    async def stop(self) -> bool:
        """Cuts whatever it is doing short, and says so, as a real one does."""
        await self._stop()
        result = TurnResult(self.session_id, "", False, stopped=True)
        await self.listener.turn_ended(result)
        return True


class DemoAgent:
    def __init__(self, running: set[Path], asks: dict[Path, PermissionAsk]) -> None:
        self.running = running
        self.asks = asks

    def session(self, spec: SessionSpec, listener: SessionListener) -> DemoSession:
        return DemoSession(spec, listener, self.asks.pop(spec.cwd, None))

    def still_running(self, cwd: Path) -> bool:
        return cwd in self.running

    async def title(self, prompts: Sequence[str], current: str | None, model: str) -> str | None:
        return current or " ".join(prompts[0].split()[:5])

    async def one_off(self, request: str, system: str, model: str) -> str:
        return "A demo draft\n\nNo model runs in the demo."


class DemoBrain:
    """The usher agent's model, stood in for."""

    async def ask(
        self,
        prompt: str,
        session_id: str | None,
        tools: Sequence[Tool],
        images: Sequence[ChatImage] = (),
        listener: TurnListener | None = None,
    ) -> tuple[str, str | None]:
        return "This is a demo: no model runs here, so the usher agent cannot answer.", None

    async def close(self) -> None:
        pass


# The demo's state


class Seeder:
    def __init__(self, base: Path, now: float) -> None:
        self.base = base
        self.now = now
        self.config_dir = base / "claude"
        self.store = Store.open(base / "usher.db")
        self.running: set[Path] = set()
        self.asks: dict[Path, PermissionAsk] = {}
        self.names: list[str] = []

    def ago(self, minutes: float) -> float:
        return self.now - minutes * 60

    def repo(self, name: str, path: Path, weight: int) -> ProjectConfig:
        config = ProjectConfig(name=name, path=path, model=MODEL, weight=weight)
        self.store.sync_projects([config])
        self.names.append(name)
        return config

    def task(self, repo: ProjectConfig, instruction: str, minutes_ago: float) -> tuple[str, Path]:
        branch = task_slug(instruction)
        path = worktree(repo.path, branch)
        name = f"{repo.name}-{branch}"
        self.store.add_task(name, path, MODEL, repo.weight, repo.name, branch)
        at = self.ago(minutes_ago)
        self.store.log(name, "task_started", {"repo": repo.name, "branch": branch}, at)
        return name, path

    def work(
        self,
        name: str,
        path: Path,
        instruction: str,
        sent_ago: float,
        active_ago: float,
        title: str,
        state: RunState = RunState.IDLE,
        progress: str | None = None,
    ) -> Transcript:
        """A session that was sent `instruction`, with its transcript begun."""
        session_id = str(uuid.uuid4())
        self.store.set_session_id(name, session_id)
        self.store.log(
            name, "instruction_sent", {"text": instruction, "images": 0}, self.ago(sent_ago)
        )
        self.store.set_last_instruction(name, instruction)
        self.store.set_title(name, title)
        self.store.log(name, "titled", {"title": title}, self.ago(sent_ago))
        self.store.set_state(name, state)
        self.store.set_progress(name, progress)
        self.store.touch(name, self.ago(active_ago))
        self.running.add(path)
        return Transcript(self.config_dir, path, session_id).you(instruction)

    def card(self, name: str, body: str, minutes_ago: float, replies: Sequence[str] = ()) -> int:
        at = self.ago(minutes_ago)
        card_id = self.store.add_card(name, Kind.REPLY, body, at, replies)
        self.store.log(name, "card_created", {"card": card_id, "kind": "reply"}, at)
        return card_id

    def chat(
        self, role: str, text: str, minutes_ago: float, payload: dict[str, Any] | None = None
    ) -> None:
        self.store.add_chat(1, role, text, self.ago(minutes_ago), payload)


def seed(base: Path, now: float) -> tuple[Store, DemoAgent, list[str]]:
    s = Seeder(base, now)
    src = base / "src"

    todo = s.repo("todo-app", make_repo(src / "todo-app", TODO_FILES), 3)
    weather = s.repo("weather-cli", make_repo(src / "weather-cli", WEATHER_FILES), 2)
    blog = s.repo("blog", make_repo(src / "blog", BLOG_FILES), 1)
    recipes = s.repo("recipe-api", make_repo(src / "recipe-api", RECIPE_FILES), 1)

    # recipe-api: nothing going on since yesterday, so one compact line.
    s.store.set_session_id(recipes.name, str(uuid.uuid4()))
    s.store.touch(recipes.name, s.ago(26 * 60))
    s.store.log(recipes.name, "work_cleared", {}, s.ago(26 * 60))

    # todo-app's own session is idle; its two tasks' rows stand for it.
    s.store.touch(todo.name, s.ago(3 * 60))

    # A task with a sound to listen to: the card the card page shows.
    said = (
        "Play a short chime when a task's due time passes. Keep it under a second and "
        "pleasant rather than alarming, and let me hear it before you wire it in."
    )
    chime_task, chime_path = s.task(todo, said, 55)
    chime(chime_path / "assets" / "sounds" / "reminder-chime.wav")
    commit(
        chime_path,
        {
            "docs/reminder-sound.md": SOUND_NOTES,
            "src/todo/reminders.py": REMINDERS_WITH_CHIME,
            "src/todo/sound.py": (
                '"""Play a sound file without blocking, where the platform can."""\n\n'
                "import subprocess\nimport sys\nfrom pathlib import Path\n\n\n"
                "def play(path: Path) -> None:\n"
                '    player = "afplay" if sys.platform == "darwin" else "aplay"\n'
                "    subprocess.Popen([player, str(path)], stdout=subprocess.DEVNULL, "
                "stderr=subprocess.DEVNULL)\n"
            ),
            "tests/test_reminders.py": TODO_FILES["tests/test_reminders.py"]
            + (
                "\n\ndef test_a_task_chimes_once(monkeypatch) -> None:\n"
                "    played = []\n"
                '    monkeypatch.setattr("todo.reminders.play", played.append)\n'
                "    ...\n"
            ),
        },
        "Play a chime when a task falls due",
    )
    reply = (
        "The chime is ready to hear: two soft notes, E5 then A5, that fade out so it doesn't "
        "click at the end.\n"
        "[reminder-chime.wav](assets/sounds/reminder-chime.wav) is 0.6 s long.\n\n"
        "- `src/todo/reminders.py` plays it once when a task passes its due time, never "
        "twice for the same task.\n"
        "- `--quiet`, or `TODO_QUIET=1`, turns it off.\n"
        "- 42 tests pass, two of them new, for the once-per-task rule.\n\n"
        "How it is made, and the two versions I dropped, are in "
        "[the sound notes](docs/reminder-sound.md). Is it the sound you want, or shall I "
        "change it?"
    )
    (
        s.work(chime_task, chime_path, said, 55, 12, "Reminder chime for due tasks")
        .agent(
            "I'll make the chime with the standard library's `wave` module, so there is no new "
            "dependency, and put playback behind one function the tests can replace."
        )
        .tool("Write", {"file_path": "scripts/make_chime.py", "content": "..."}, "File created.")
        .tool(
            "Bash",
            {"command": "uv run python scripts/make_chime.py", "description": "Make the chime"},
            "wrote assets/sounds/reminder-chime.wav (0.6 s, 22.05 kHz, mono)",
        )
        .tool(
            "Edit",
            {
                "file_path": "src/todo/reminders.py",
                "old_string": "def overdue(",
                "new_string": "def remind(",
            },
            "The file has been updated.",
        )
        .tool(
            "Write",
            {"file_path": "docs/reminder-sound.md", "content": SOUND_NOTES},
            "File created.",
        )
        .tool(
            "Bash",
            {"command": "uv run pytest -q", "description": "Run the tests"},
            "..........................................                     [100%]\n"
            "42 passed in 1.31s",
        )
        .tool(
            "Bash",
            {"command": 'git commit -am "Play a chime when a task falls due"'},
            "[play-short-chime-when 4c1e2a7] Play a chime when a task falls due\n 5 files changed",
        )
        .agent(reply)
    )
    s.card(chime_task, reply, 12, ["Make it a little softer", "Try a single note"])

    # A task paused while two reviewers it started work on.
    said = (
        "Add recurring tasks: daily, weekly and monthly repeats, set with --every. "
        "Marking one done makes the next."
    )
    repeat_task, repeat_path = s.task(todo, said, 35)
    write(repeat_path, {"src/todo/repeat.py": '"""Recurring tasks."""\n'})
    progress = (
        "Two reviewers are checking the date math for monthly repeats (31 January, leap years); "
        "I'll report when they finish."
    )
    (
        s.work(
            repeat_task,
            repeat_path,
            said,
            35,
            2,
            "Recurring tasks (daily, weekly, monthly)",
            RunState.WORKING,
            progress,
        )
        .tool("Write", {"file_path": "src/todo/repeat.py", "content": "..."}, "File created.")
        .tool("Bash", {"command": "uv run pytest -q"}, "51 passed in 1.62s")
        .tool("Agent", {"description": "Review monthly date math", "prompt": "..."})
        .tool("Agent", {"description": "Review the --every parsing", "prompt": "..."})
        .agent(progress)
    )

    # weather-cli's own session, waiting on a permission.
    said = (
        "Add --hours N to show an hourly forecast for the next N hours, as a compact "
        "table. The daily view stays the default."
    )
    write(weather.path, {"src/weather/hourly.py": '"""The hourly table."""\n'})
    command = (
        'curl -s "https://api.open-meteo.com/v1/forecast?latitude=52.52&longitude=13.41'
        '&hourly=temperature_2m,precipitation" -o tests/fixtures/hourly.json'
    )
    (
        s.work(
            weather.name,
            weather.path,
            said,
            25,
            14,
            "Hourly forecast with --hours",
            RunState.WORKING,
        )
        .agent(
            "I'll add the flag and a table for it, then record one real response as a test "
            "fixture, so the tests never call the API."
        )
        .tool("Read", {"file_path": "src/weather/cli.py"}, "...")
        .tool("Edit", {"file_path": "src/weather/cli.py", "old_string": "", "new_string": ""}, "OK")
        .tool("Write", {"file_path": "src/weather/hourly.py", "content": "..."}, "File created.")
        .tool("Bash", {"command": command, "description": "Record an hourly response"})
    )
    s.asks[weather.path] = PermissionAsk(
        "Bash",
        {"command": command, "description": "Record an hourly response as a test fixture"},
        ("Bash(curl -s:*)",),
    )

    # A weather-cli task with a card set aside with "not now".
    said = (
        "Cache forecast responses for ten minutes under ~/.cache/weather-cli, so running it "
        "twice in a row doesn't hit the API twice."
    )
    cache_task, cache_path = s.task(weather, said, 80)
    commit(cache_path, {"src/weather/cache.py": '"""A ten-minute cache."""\n'}, "Cache responses")
    reply = (
        "Responses are cached for ten minutes, keyed by place and options, in "
        "`~/.cache/weather-cli/`. `--fresh` skips the cache. 31 tests pass. Nothing else to "
        "decide; it is ready to merge when you are."
    )
    (
        s.work(cache_task, cache_path, said, 80, 30, "Cache API responses for ten minutes")
        .tool("Write", {"file_path": "src/weather/cache.py", "content": "..."}, "File created.")
        .tool("Bash", {"command": "uv run pytest -q"}, "31 passed in 0.94s")
        .agent(reply)
    )
    cache_card = s.card(cache_task, reply, 30)
    s.store.snooze_card(cache_card, s.ago(8) + 60 * 60)

    # blog's own session, with a draft post to read.
    said = (
        "Turn my notes in notes/sqlite-wal.md into a post. Keep my voice, stay under "
        "900 words, and add one small diagram if it helps."
    )
    write(blog.path, {"posts/2026-12-02-sqlite-wal.md": BLOG_POST})
    reply = (
        "The draft post is ready: about 230 words, with a three-line diagram of the WAL file "
        'and a short "when not to" section.\n'
        "It is in [posts/2026-12-02-sqlite-wal.md](posts/2026-12-02-sqlite-wal.md). I kept "
        "your bullet points' order, and `make build` passes. Shall I add it to the index, or "
        "do you want to edit it first?"
    )
    (
        s.work(blog.name, blog.path, said, 70, 40, "Post: what SQLite's WAL mode changes")
        .tool("Read", {"file_path": "notes/sqlite-wal.md"}, BLOG_FILES["notes/sqlite-wal.md"])
        .tool("Write", {"file_path": "posts/2026-12-02-sqlite-wal.md", "content": BLOG_POST}, "OK")
        .tool("Bash", {"command": "make build"}, "Built 24 pages in 0.8 s")
        .agent(reply)
    )
    s.card(blog.name, reply, 40)

    # A blog task the usher agent started a few minutes ago.
    said = "Add an RSS feed for posts: the ten latest, at /feed.xml, with a test that validates it."
    rss_task, rss_path = s.task(blog, said, 7)
    (
        s.work(rss_task, rss_path, said, 7, 1, "RSS feed for posts", RunState.WORKING).tool(
            "Read", {"file_path": "src/blog/build.py"}, "..."
        )
    )

    # The focus, as the usher agent set it, and the chat that led to it.
    hour = 3600
    until = (math.floor(now / hour) + 2) * hour  # the next whole hour at least an hour away
    s.store.set_setting(
        "focus",
        {
            "project": todo.name,
            "since": s.ago(8),
            "until": until,
            "by": "usher",
            "why": "The reminder chime wired in.",
        },
    )
    today = dt.date.fromtimestamp(now).isoformat()
    s.store.set_setting("usher_chat", {"n": 1, "day": today, "session_id": None})
    s.chat("you", BRIEF, 10)
    s.chat(
        "usher",
        "Three cards wait on you:\n\n"
        "- **weather-cli** asks to run `curl` against the forecast API, to record a test "
        "fixture. Quick to decide.\n"
        "- **todo-app: Reminder chime** has a sound for you to listen to before it's wired in.\n"
        "- **blog** has a draft post on SQLite's WAL mode to read.\n\n"
        "The cache task in weather-cli only reports that it's done, so it can wait. Recurring "
        "tasks is still working, with two reviewers out. I'd take the permission first, then "
        "the chime, and leave the post for when you have a quiet half hour.",
        10,
    )
    s.chat(
        "you",
        f"todo-app until {views.hour(until)}: I want the reminder chime wired in. "
        "Set the cache card aside for an hour, then start a task in blog: an RSS feed for the "
        "ten latest posts, with a test. And "
        "remind me to read the post when the focus ends.",
        8,
    )
    s.chat(
        "tool", f"Staying on todo-app until {views.hour(until)}: the reminder chime wired in.", 8
    )
    s.chat("tool", f"Card {cache_card} set aside for 1 hour: it only reports that it's done.", 8)
    s.chat("tool", f"Started {rss_task}.", 7, {"task": rss_task})
    s.chat("tool", "Remembered: - Blog posts wait for a quiet half hour.", 7, {"memory": True})
    (base / "usher.memory.md").write_text(
        "# Memory\n\n## Preferences\n\n- Mornings are for todo-app.\n"
        "- Blog posts wait for a quiet half hour.\n\n## People\n\n"
        "- Sam: reviews the blog's drafts.\n\n## Projects\n\n"
        "- weather-cli: --hours is next, then its README.\n\n## Ongoing threads\n\n"
        "- RSS feed for the blog: the ten latest posts, validated.\n\n## Decisions\n\n"
        "- todo-app keeps its reminders local; no push service.\n"
    )
    post = "Read blog's draft post on SQLite's WAL mode."
    s.store.add_timer(s.ago(7), until, post, wake=False)
    s.chat("tool", f"Reminder at {views.hour(until)}: {post}", 7)
    s.chat(
        "proposal",
        "",
        7,
        {
            "kind": "task",
            "project": weather.name,
            "text": (
                "The README's usage section still shows only --days. Add an example for "
                "--hours once it lands, and check that every example in it still runs."
            ),
            "why": "its README will be out of date once --hours lands",
            "status": "open",
        },
    )
    s.chat(
        "usher",
        f"Done. Only todo-app's cards come up until {views.hour(until)}; the other projects work "
        "on, and theirs are held until then. The RSS task was told to put "
        f"the feed at `/feed.xml` and test that it validates. At {views.hour(until)} I'll "
        "remind you of the post.\n\n"
        "Above is a small task for weather-cli's README, if you want it.",
        7,
    )
    return s.store, DemoAgent(s.running, s.asks), s.names


# Serving it


class Served:
    """The app on a port, its event loop in a thread."""

    def __init__(self, hub: Hub, port: int, memory: Path | None = None) -> None:
        self.hub = hub
        self.memory = memory  # the usher agent's
        self._sock = socket.socket()
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", port))
        self.url = f"http://127.0.0.1:{self._sock.getsockname()[1]}"
        app = create_app(hub, brain=DemoBrain(), usher_memory=self.memory)
        self._server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="on"))
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 10
        while not self._server.started:
            if time.monotonic() > deadline or not self._thread.is_alive():
                raise RuntimeError("The demo hub did not start")
            time.sleep(0.02)

    def _run(self) -> None:
        self._loop.run_until_complete(self._server.serve(sockets=[self._sock]))

    def call[T](self, fn: Callable[[], T]) -> T:
        async def run() -> T:
            return fn()

        return asyncio.run_coroutine_threadsafe(run(), self._loop).result(5)

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(10)
        self._sock.close()


def backdate_permission(served: Served, minutes: float) -> None:
    """The permission card is raised as the hub starts; make it as old as
    the transcript says it is."""
    deadline = time.monotonic() + 5
    while True:
        cards = served.call(lambda: served.hub.store.open_cards("weather-cli"))
        asks = [c for c in cards if c.kind is Kind.PERMISSION and c.state is CardState.OPEN]
        if asks:
            break
        if time.monotonic() > deadline:
            raise RuntimeError("weather-cli never asked its permission")
        time.sleep(0.05)
    at = time.time() - minutes * 60
    conn = served.hub.store._conn  # pyright: ignore[reportPrivateUsage]  (a demo's shortcut)
    served.call(
        lambda: conn.execute("UPDATE cards SET created_at = ? WHERE id = ?", (at, asks[0].id))
    )


# Headless Chrome, as tests/test_browser.py drives it


class Chrome:
    """Headless Chrome over --remote-debugging-pipe: commands on its fd 3,
    answers on its fd 4, each a JSON message ended by a NUL."""

    def __init__(self, path: str, profile: Path) -> None:
        theirs_in, self._out = os.pipe()
        self._in, theirs_out = os.pipe()
        args = [
            "--headless=new",
            "--remote-debugging-pipe",
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--hide-scrollbars",
            f"--window-size={WIDTH},{HEIGHT}",
            "about:blank",
        ]
        script = f'exec "$0" "$@" 3<&{theirs_in} 4>&{theirs_out}'
        self._proc = subprocess.Popen(
            ["/bin/sh", "-c", script, path, *args],
            pass_fds=(theirs_in, theirs_out),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        os.close(theirs_in)
        os.close(theirs_out)
        self._buffer = b""
        self._last = 0

    def send(self, method: str, params: dict[str, Any] | None = None, session: str = "") -> Any:
        self._last += 1
        message: dict[str, Any] = {"id": self._last, "method": method, "params": params or {}}
        if session:
            message["sessionId"] = session
        data = json.dumps(message).encode() + b"\0"
        while data:
            data = data[os.write(self._out, data) :]
        while True:
            reply = self._read()
            if reply.get("id") == self._last:
                if "error" in reply:
                    raise RuntimeError(f"{method}: {reply['error']}")
                return reply["result"]

    def _read(self, timeout: float = 15.0) -> dict[str, Any]:
        while b"\0" not in self._buffer:
            ready, _, _ = select.select([self._in], [], [], timeout)
            if not ready:
                raise TimeoutError("Chrome did not answer")
            chunk = os.read(self._in, 1 << 16)
            if not chunk:
                raise RuntimeError("Chrome went away")
            self._buffer += chunk
        message, self._buffer = self._buffer.split(b"\0", 1)
        return cast("dict[str, Any]", json.loads(message))

    def open(self, url: str) -> Page:
        target = self.send("Target.createTarget", {"url": "about:blank"})["targetId"]
        attached = self.send("Target.attachToTarget", {"targetId": target, "flatten": True})
        page = Page(self, str(attached["sessionId"]))
        metrics = {"width": WIDTH, "height": HEIGHT, "deviceScaleFactor": SCALE, "mobile": False}
        self.send("Emulation.setDeviceMetricsOverride", metrics, page.session)
        # Light, whatever the Mac's appearance is at the time.
        light = {"features": [{"name": "prefers-color-scheme", "value": "light"}]}
        self.send("Emulation.setEmulatedMedia", light, page.session)
        self.send("Page.navigate", {"url": url}, page.session)
        page.until(f"location.href === {json.dumps(url)} && document.readyState === 'complete'")
        return page

    def close(self) -> None:
        self._proc.terminate()
        try:
            self._proc.wait(5)
        except subprocess.TimeoutExpired:
            self._proc.kill()
        os.close(self._in)
        os.close(self._out)


class Page:
    def __init__(self, chrome: Chrome, session: str) -> None:
        self._chrome = chrome
        self.session = session

    def eval(self, expression: str) -> Any:
        params = {"expression": expression, "returnByValue": True, "awaitPromise": True}
        found = self._chrome.send("Runtime.evaluate", params, self.session)
        if "exceptionDetails" in found:
            raise RuntimeError(f"{expression}: {found['exceptionDetails']}")
        return found["result"].get("value")

    def until(self, expression: str, timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        while True:
            try:
                if self.eval(expression):
                    return
            except RuntimeError:  # between pages while one loads
                pass
            if time.monotonic() > deadline:
                raise RuntimeError(f"Never true: {expression}")
            time.sleep(0.05)

    def settle(self) -> None:
        self.eval("document.fonts.ready.then(() => new Promise((d) => setTimeout(d, 300)))")

    def screenshot(self, path: Path) -> None:
        shot = self._chrome.send("Page.captureScreenshot", {"format": "png"}, self.session)
        path.write_bytes(base64.b64decode(shot["data"]))
        print(f"wrote {path.relative_to(ROOT) if path.is_relative_to(ROOT) else path}")


def find_chrome() -> str | None:
    named = os.environ.get("USHER_CHROME")
    if named:
        return named
    for name in ("google-chrome", "chromium", "chromium-browser", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    return MAC_CHROME if Path(MAC_CHROME).exists() else None


def capture(served: Served, out: Path, base: Path) -> None:
    path = find_chrome()
    if path is None:
        raise SystemExit("demo: Chrome not found; set USHER_CHROME to it")
    chrome = Chrome(path, base / "chrome")
    try:
        page = chrome.open(f"{served.url}/overview")
        # One row open, as ⋯ opens it: its history and tools. (The other
        # projects' rows are folded away, by the focus.)
        page.eval(
            "document.querySelector('.row[data-name^=\"todo-app-play\"] .more-toggle').click()"
        )
        page.until("!!document.querySelector('.row[data-name^=\"todo-app-play\"] .row-log .who')")
        page.settle()
        page.screenshot(out / "overview.png")

        # The next card, the focus's, with its Changes tab open beside it.
        page = chrome.open(f"{served.url}/")
        page.until("!!document.querySelector('#focus .card')")
        page.eval("document.querySelector('#focus .card .show-changes').click()")
        page.until("!!document.querySelector('#focus .artifact.changes .change-files')")
        page.eval(
            "[...document.querySelectorAll('#focus .change-files a')]"
            ".find((a) => a.textContent.includes('reminders.py')).click()"
        )
        page.settle()
        page.screenshot(out / "card.png")
    finally:
        chrome.close()


def scratch(path: Path) -> Path:
    """An empty folder at `path`; one left by an earlier run is wiped, and
    nothing else ever is."""
    if path.exists():
        if not (path / MARK).exists():
            raise SystemExit(f"demo: {path} exists and is not a demo folder; choose another --dir")
        shutil.rmtree(path)
    path.mkdir(parents=True)
    (path / MARK).write_text("Made by scripts/demo.py; wiped by its next run.\n")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--dir", type=Path, default=Path("/tmp/usher-demo"), help="scratch folder")
    parser.add_argument("--out", type=Path, default=ROOT / "docs", help="where the PNGs go")
    parser.add_argument("--serve", action="store_true", help="serve the demo until Ctrl-C")
    parser.add_argument("--port", type=int, default=0, help="for --serve; 0 picks a free one")
    args = parser.parse_args()

    base = scratch(args.dir)
    os.environ["CLAUDE_CONFIG_DIR"] = str(base / "claude")  # where transcripts are read from
    store, agent, names = seed(base, time.time())
    hub = Hub(store, agent, names)
    hub.recover()
    served = Served(hub, args.port, base / "usher.memory.md")
    try:
        backdate_permission(served, 14)
        if args.serve:
            print(f"The demo hub is at {served.url}/overview. Ctrl-C stops it.")
            while True:
                time.sleep(3600)
        capture(served, args.out, base)
    except KeyboardInterrupt:
        pass
    finally:
        served.stop()
        store.close()


if __name__ == "__main__":
    main()
