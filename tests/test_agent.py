from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeSDKClient,
    ResultMessage,
    SystemMessage,
    TaskNotificationMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
    TextBlock,
    ToolUseBlock,
    UserMessage,
)
from claude_agent_sdk.types import (
    MessageOrigin,
    PermissionResultAllow,
    PermissionResultDeny,
    PermissionRuleValue,
    PermissionUpdate,
)

from usher import relay
from usher.agent import (
    MAX_MESSAGE_BYTES,
    PROMPT_NOTE,
    PROMPT_VERSION,
    USHER_PROMPT,
    Image,
    PermissionAsk,
    SdkSession,
    SessionListener,
    SessionSpec,
    Spawned,
    Tasks,
    TurnResult,
    answers,
    clean_title,
    doing_line,
    images_note,
    permission_result,
    prompt_heard,
    prompt_version,
    relay_options,
    result_text,
    scrub_secrets,
    secret_vars,
    session_env_vars,
    split_replies,
    suggested_rules,
    title_request,
    transcript_file,
    transcript_messages,
    user_message,
    without_venv,
    written_elsewhere,
)
from usher.cards import Permission
from usher.relay import Relay

from conftest import FakeCLI, result, until

RULE = PermissionUpdate(
    type="addRules",
    rules=[PermissionRuleValue("Bash", "npm test")],
    behavior="allow",
    destination="localSettings",
)
MODE = PermissionUpdate(type="setMode", mode="acceptEdits", destination="session")
DIRS = PermissionUpdate(type="addDirectories", directories=["/tmp"], destination="session")


def test_only_rule_suggestions_are_offered() -> None:
    assert suggested_rules([MODE, RULE, DIRS]) == ("Bash(npm test)",)


def test_a_session_takes_messages_larger_than_the_sdk_default(tmp_path: Path) -> None:
    """The SDK's 1 MB default ended a session whose tool result held a screenshot."""
    spec = SessionSpec(cwd=tmp_path, model="claude-opus-5-5", resume=None)
    session = SdkSession(spec, cast(SessionListener, None), tmp_path / "s.sock")
    options = session._options()  # pyright: ignore[reportPrivateUsage]
    assert options.max_buffer_size == MAX_MESSAGE_BYTES
    assert MAX_MESSAGE_BYTES >= 32 * 1024 * 1024


def test_a_title_request_lists_the_messages_and_the_title_to_keep() -> None:
    first = title_request(["fix the login bug", "x" * 3000], None)
    assert first.startswith(
        "The messages sent to the agent so far, oldest first:\n\n1. fix the login bug"
    )
    assert "2. " + "x" * 1500 + "\n" in first + "\n"  # each message is cut short
    assert first.endswith("There is no title yet.")
    later = title_request(["fix the login bug"], "Fix the login bug")
    assert "The current title is: Fix the login bug" in later


@pytest.mark.parametrize(
    ("answer", "title"),
    [
        ("Fix the login bug", "Fix the login bug"),
        ('\n"Fix the login bug."\nBecause ...', "Fix the login bug"),
        ("Title: **Add CSV export**", "Add CSV export"),
        ("", None),
        ("word " * 30, ("word " * 30)[:79].rstrip() + "…"),
    ],
)
def test_clean_title(answer: str, title: str | None) -> None:
    assert clean_title(answer) == title


def test_a_session_gets_claude_codes_prompt_and_usher_s_conventions(tmp_path: Path) -> None:
    """With no system_prompt the SDK sends an empty one (docs/sdk-notes.md, Step 2 note 5)."""
    session = SdkSession(
        SessionSpec(tmp_path, "m", None), cast(SessionListener, None), tmp_path / "s.sock"
    )
    options = session._options()  # pyright: ignore[reportPrivateUsage]
    assert options.system_prompt == {
        "type": "preset",
        "preset": "claude_code",
        "append": USHER_PROMPT,
    }
    assert "[the plan](docs/plan.md)" in USHER_PROMPT  # how to show a file beside the card


def test_a_relay_says_the_version_of_the_prompt_it_starts_claude_with() -> None:
    """What a relay's hello says (relay.main) is the version of the prompt
    `relay_options` gives its `claude`; any change makes another."""
    options = relay_options({"cwd": "/r", "model": "m", "resume": None})
    assert isinstance(options.system_prompt, dict)
    assert prompt_version(options.system_prompt.get("append", "")) == PROMPT_VERSION
    assert prompt_version(USHER_PROMPT.replace("sounds", "songs")) != PROMPT_VERSION
    assert len(PROMPT_VERSION) == 12


def test_the_prompts_example_of_likely_replies_is_what_usher_reads() -> None:
    """The form the prompt shows sessions is the form split_replies reads."""
    _, offered = split_replies(USHER_PROMPT)
    assert offered == ("Yes, go ahead", "Try the smaller fix first")


def test_a_replys_likely_answers_come_out_of_its_text() -> None:
    text = (
        "Shall I merge it?\n\n"
        '<!-- replies:\n- Yes, merge it\n* "Not yet"\n2. Try   again\n- Yes, merge it\n'
        f"- {'x' * 201}\n- One more\n- And another\n-->\n"
    )
    # Marks, quotes and runs of spaces go; an answer is offered once, and an
    # answer too long to be a quick one not at all; three at most.
    assert split_replies(text) == ("Shall I merge it?", ("Yes, merge it", "Not yet", "Try again"))
    # None offered: the text as it was.
    assert split_replies("Done.\n") == ("Done.\n", ())
    # Each comment is taken out, and the last one is the one offered.
    two = "A?\n<!-- REPLIES\n- a\n-->\nB?\n  <!-- replies\n- b\n-->"
    assert split_replies(two) == ("A?\nB?", ("b",))
    assert split_replies("<!-- replies -->") == ("", ())
    # Other comments are left alone.
    assert split_replies("<!-- a note -->") == ("<!-- a note -->", ())


@pytest.mark.parametrize(
    ("update", "expected"),
    [
        (RULE, ("Bash(npm test)",)),
        (
            PermissionUpdate(
                type="addRules", rules=[PermissionRuleValue("Read")], behavior="allow"
            ),
            ("Read",),
        ),
        (
            PermissionUpdate(
                type="addRules",
                rules=[PermissionRuleValue("Bash", "ls"), PermissionRuleValue("Bash", "pwd")],
                behavior="allow",
            ),
            ("Bash(ls)", "Bash(pwd)"),
        ),
    ],
)
def test_suggested_rules_one_each(update: PermissionUpdate, expected: tuple[str, ...]) -> None:
    assert suggested_rules([update]) == expected


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (Permission.ALLOW_ONCE, PermissionResultAllow(updated_input={"command": "x"})),
        # A repo's rule is Usher's own: the CLI is never asked to keep one.
        (Permission.ALLOW_REPO, PermissionResultAllow(updated_input={"command": "x"})),
        (Permission.DENY, PermissionResultDeny(message="The user denied this request in Usher.")),
    ],
)
def test_permission_result(
    answer: Permission, expected: PermissionResultAllow | PermissionResultDeny
) -> None:
    assert permission_result(answer, {"command": "x"}) == expected


def _result(
    result: str | None = None,
    subtype: str = "success",
    is_error: bool = False,
    errors: list[str] | None = None,
    origin: str | None = None,
    uuids: list[str] | None = None,
    terminal_reason: str | None = None,
) -> ResultMessage:
    return ResultMessage(
        subtype=subtype,
        duration_ms=1,
        duration_api_ms=1,
        is_error=is_error,
        num_turns=1,
        session_id="s",
        result=result,
        errors=errors,
        origin=MessageOrigin(kind=origin) if origin else None,  # type: ignore[typeddict-item]
        user_message_uuids=uuids,
        user_message_uuid=uuids[-1] if uuids else None,
        terminal_reason=terminal_reason,
    )


@pytest.mark.parametrize(
    ("pending", "origin", "uuids", "expected"),
    [
        pytest.param(None, None, None, False, id="nothing sent"),
        pytest.param("m1", None, None, True, id="turn started by a message"),
        pytest.param("m1", "human", None, True, id="turn started by a person"),
        pytest.param("m1", None, ["m1"], True, id="listed"),
        pytest.param("m1", "task-notification", None, False, id="background task turn"),
        pytest.param("m1", "task-notification", ["m0"], False, id="background turn, other msg"),
        pytest.param("m1", "task-notification", ["m1"], True, id="taken into background turn"),
    ],
)
def test_answers(
    pending: str | None, origin: str | None, uuids: list[str] | None, expected: bool
) -> None:
    assert answers(pending, _result(origin=origin, uuids=uuids)) is expected


def test_user_message_carries_its_uuid() -> None:
    assert user_message("hi", "m1") == {
        "type": "user",
        "uuid": "m1",
        "message": {"role": "user", "content": "hi"},
        "parent_tool_use_id": None,
    }


def test_images_go_before_the_text_as_base64_blocks() -> None:
    png = Image("image/png", b"\x89PNG")
    image = {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw=="},
    }
    content = user_message("look", "m1", [png])["message"]["content"]
    assert content == [image, {"type": "text", "text": "look"}]
    # An image alone is a message too, with no empty text block.
    assert user_message("", "m1", [png])["message"]["content"] == [image]
    assert images_note(0) == ""
    assert (images_note(1), images_note(3)) == ("[1 image]", "[3 images]")


# Usher's prompt as it was before a change, as a conversation recorded it.
OLD_PROMPT = USHER_PROMPT.replace("and sounds (WAV", "and recordings (WAV")


def _snapshot(append: str, sidechain: bool = False) -> str:
    """The CLI's record of a conversation's system prompt (CLI 2.1.332), its
    last part the text Usher appends."""
    parts = ["You are Claude Code.", "__SYSTEM_PROMPT_DYNAMIC_BOUNDARY__", append]
    record = {"type": "prompt_snapshot", "systemPrompt": parts, "reminderFold": False}
    return json.dumps({"type": "attachment", "isSidechain": sidechain, "attachment": record})


def _said(content: object) -> str:
    message = {"role": "user", "content": content}
    return json.dumps({"type": "user", "isSidechain": False, "message": message})


NOTED = _said([{"type": "text", "text": PROMPT_NOTE}, {"type": "text", "text": "go on"}])
BOUNDARY = json.dumps({"type": "system", "subtype": "compact_boundary", "compactMetadata": {}})


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        pytest.param([], None, id="nothing recorded"),
        pytest.param([_snapshot(USHER_PROMPT), _said("go")], True, id="recorded as it is"),
        pytest.param([_snapshot(OLD_PROMPT), _said("go")], False, id="recorded as it was"),
        pytest.param([_snapshot(OLD_PROMPT), NOTED], True, id="told since"),
        pytest.param([_snapshot(OLD_PROMPT), NOTED, BOUNDARY], None, id="compacted, no record yet"),
        pytest.param(
            [_snapshot(OLD_PROMPT), NOTED, BOUNDARY, _snapshot(OLD_PROMPT)],
            False,
            id="recorded anew from an old claude",
        ),
        pytest.param(
            [_snapshot(OLD_PROMPT), BOUNDARY, _snapshot(USHER_PROMPT)],
            True,
            id="recorded anew from a new claude",
        ),
        pytest.param(
            [_snapshot(USHER_PROMPT), _snapshot(OLD_PROMPT, sidechain=True)],
            True,
            id="a subagent's is its own",
        ),
        pytest.param(
            [_snapshot(OLD_PROMPT), "not json", '"prompt_snapshot"', _said(None)],
            False,
            id="lines it cannot read",
        ),
    ],
)
def test_whether_a_conversation_has_the_current_prompt(
    tmp_path: Path, lines: list[str], expected: bool | None
) -> None:
    """What the model has is the record since the last compaction, and any
    note since (docs/sdk-notes.md, Step 2 note 22)."""
    path = tmp_path / "t.jsonl"
    path.write_text("".join(line + "\n" for line in lines))
    assert prompt_heard(path) is expected
    assert prompt_heard(tmp_path / "missing.jsonl") is None


CONNECTED = datetime(2026, 12, 1, 22, 0, tzinfo=UTC)


def _entry(minutes: int, writer: str | None, type: str = "assistant", **extra: object) -> str:
    """One transcript line, `minutes` after CONNECTED."""
    at = (CONNECTED + timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")
    fields: dict[str, object] = {"type": type, "timestamp": at, **extra}
    if writer is not None:
        fields["entrypoint"] = writer
    return json.dumps(fields)


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        pytest.param(
            [_entry(-1, "sdk-py"), _entry(1, "sdk-py")], False, id="only the hub's client"
        ),
        pytest.param(
            [_entry(1, "cli"), _entry(2, "sdk-py")], True, id="a terminal turn, then ours"
        ),
        pytest.param([_entry(1, "sdk-cli", type="user")], True, id="claude -p"),
        pytest.param(
            [_entry(-1, "cli"), _entry(1, "sdk-py")], False, id="before this client connected"
        ),
        pytest.param([_entry(1, "cli", isSidechain=True)], False, id="a subagent"),
        pytest.param(
            [_entry(1, None), "not json", _entry(1, "cli", type="summary")], False, id="other lines"
        ),
    ],
)
def test_written_elsewhere(tmp_path: Path, lines: list[str], expected: bool) -> None:
    path = tmp_path / "s.jsonl"
    path.write_text("\n".join(lines) + "\n")
    assert written_elsewhere(path, CONNECTED) is expected
    assert written_elsewhere(tmp_path / "missing.jsonl", CONNECTED) is False


def test_transcript_file_is_the_one_written_last(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session's transcript may sit under any directory's name, as when it
    was resumed from another checkout, and a copy may have stopped growing:
    the file written last is the one the CLI writes to."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    session_id = "11503b56-6e24-4b7a-a771-b8b2d81a068f"
    assert transcript_file(session_id) is None  # no projects folder yet
    line = json.dumps(
        {
            "type": "user",
            "uuid": "u1",
            "parentUuid": None,
            "sessionId": session_id,
            "message": {"role": "user", "content": "hello"},
        }
    )

    def write(folder: str, text: str, at: int) -> Path:
        path = tmp_path / "projects" / folder / f"{session_id}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        os.utime(path, (at, at))
        return path

    began = write("-old-checkout", line + "\n", 2_000)
    write("-new-checkout", line[:-1] + "\n", 1_000)  # a copy, left behind
    write("-elsewhere", "", 3_000)  # empty: not a transcript yet
    (tmp_path / "projects" / "stray-file").write_text("")
    assert transcript_file(session_id) == began
    assert [(m.type, m.message) for m in transcript_messages(session_id)] == [
        ("user", {"role": "user", "content": "hello"})
    ]

    resumed_here = write("-new-checkout", line + "\n", 4_000)  # the copy written to now
    assert transcript_file(session_id) == resumed_here

    assert transcript_file("not-a-uuid") is None
    assert transcript_file("../" + session_id) is None
    assert transcript_messages("6f1c7f9e-0000-4000-8000-000000000000") == []


class _Recorder:
    """A listener that keeps each turn's result."""

    def __init__(self) -> None:
        self.results: list[TurnResult] = []
        self.idle = False  # told nothing is under way
        self.doing: list[str] = []  # each activity's tool call, "" for none
        self.compactions: list[tuple[int | None, int | None, bool]] = []

    async def session_started(self, session_id: str) -> None:
        pass

    async def activity(self, doing: str = "") -> None:
        self.doing.append(doing)

    async def ask_permission(self, ask: PermissionAsk) -> Permission:
        raise AssertionError("no permission expected")

    async def turn_ended(self, result: TurnResult) -> None:
        self.results.append(result)

    async def session_ended(self, error: BaseException) -> None:
        pass

    async def nothing_under_way(self) -> None:
        self.idle = True

    async def compacted(self, before: int | None, after: int | None, failed: bool) -> None:
        self.compactions.append((before, after, failed))


class _Stream:
    def __init__(self, messages: list[object]) -> None:
        self.messages = messages

    async def receive_messages(self) -> AsyncIterator[object]:
        for m in self.messages:
            yield m


def _started(
    task_id: str,
    task_type: str,
    description: str,
    parent: str | None = None,
    ambient: bool = False,
) -> TaskStartedMessage:
    data: dict[str, Any] = {"parent_task_id": parent} if parent else {}
    if ambient:
        data["ambient"] = True
    return TaskStartedMessage(
        subtype="task_started",
        data=data,  # the SDK keeps these only in data
        task_id=task_id,
        description=description,
        uuid=task_id,
        session_id="s",
        task_type=task_type,
    )


def _notified(task_id: str, summary: str = "") -> TaskNotificationMessage:
    return TaskNotificationMessage(
        subtype="task_notification",
        data={},
        task_id=task_id,
        status="completed",
        output_file="",
        summary=summary,
        uuid="n",
        session_id="s",
    )


def test_a_tool_call_in_a_few_words() -> None:
    assert doing_line("Bash", {"command": "uv run pytest", "description": "Run the tests"}) == (
        "Bash: Run the tests"
    )
    assert doing_line("Bash", {"command": "uv  run\npytest"}) == "Bash: uv run pytest"
    assert doing_line("Edit", {"file_path": "/repo/src/usher/hub.py", "old_string": "x"}) == (
        "Edit: hub.py"
    )
    assert doing_line("Agent", {"description": "Review the diff", "prompt": "…"}) == (
        "Agent: Review the diff"
    )
    assert doing_line("mcp__atlassian__search", {"query": "release"}) == "atlassian search: release"
    assert doing_line("Glob", {}) == "Glob"
    assert len(doing_line("Bash", {"description": "x" * 500})) == 120


@pytest.mark.anyio
async def test_a_session_says_which_tool_call_it_started(tmp_path: Path) -> None:
    recorder = _Recorder()
    session = SdkSession(SessionSpec(tmp_path, "m", None), recorder, tmp_path / "s.sock")
    stream = _Stream(
        [
            AssistantMessage([TextBlock("Let me look.")], "m"),
            AssistantMessage(
                [
                    ToolUseBlock("1", "Read", {"file_path": "/r/a.py"}),
                    ToolUseBlock("2", "Bash", {"command": "ls"}),
                ],
                "m",
            ),
            # A subagent's own calls are its business: its Agent call says it.
            AssistantMessage([ToolUseBlock("3", "Bash", {"command": "rm"})], "m", "1"),
        ]
    )
    await session._read(cast(ClaudeSDKClient, stream))  # pyright: ignore[reportPrivateUsage]
    assert recorder.doing == ["", "Bash: ls"]


@pytest.mark.anyio
async def test_the_hubs_own_compaction_is_no_turn(tmp_path: Path) -> None:
    """The frames `/compact` brings (docs/sdk-notes.md, Step 2 note 17): no
    activity, no turn, and its sizes for the hub. A result that names
    another message is that message's answer, as before."""
    recorder = _Recorder()
    session = SdkSession(SessionSpec(tmp_path, "m", None), recorder, tmp_path / "s.sock")
    session._compacting = "c1"  # pyright: ignore[reportPrivateUsage]
    session._pending = "m1"  # pyright: ignore[reportPrivateUsage]  (sent after it, waiting)
    boundary = {
        "compact_metadata": {"trigger": "manual", "pre_tokens": 912_000, "post_tokens": 40_000}
    }
    stream = _Stream(
        [
            SystemMessage("status", {"status": "compacting"}),
            SystemMessage("init", {"session_id": "s"}),
            SystemMessage("compact_boundary", boundary),
            UserMessage("This session is being continued from a previous conversation..."),
            UserMessage("<local-command-stdout>Compacted </local-command-stdout>"),
            _result(result="", uuids=["c1"]),
            _result(result="Done.", uuids=["m1"]),
        ]
    )
    await session._read(cast(ClaudeSDKClient, stream))  # pyright: ignore[reportPrivateUsage]
    assert recorder.compactions == [(912_000, 40_000, False)]
    [answer] = recorder.results
    assert (answer.text, answer.answered) == ("Done.", True)
    assert session._state()["compacting"] is None  # pyright: ignore[reportPrivateUsage]


@pytest.mark.anyio
async def test_a_turn_reports_the_background_work_still_running(tmp_path: Path) -> None:
    recorder = _Recorder()
    session = SdkSession(SessionSpec(tmp_path, "m", None), recorder, tmp_path / "s.sock")
    killed = TaskUpdatedMessage(  # the SDK's parser sets status from the patch
        subtype="task_updated", data={}, task_id="a3", patch={"status": "killed"}, status="killed"
    )
    stream = _Stream(
        [
            _started("a1", "local_agent", "Review the code"),
            _started("a2", "local_agent", "Review the UI"),
            _started("a3", "local_workflow", "A workflow"),
            _started("b1", "local_bash", "Preview hub"),
            _started("w1", "local_bash", "Housekeeping", ambient=True),  # not work
            _started("t1", "in_process_teammate", "A teammate"),  # waits for good
            _notified("a2"),
            killed,
            _result(result="Waiting for the reviewers."),
        ]
    )
    await session._read(cast(ClaudeSDKClient, stream))  # pyright: ignore[reportPrivateUsage]
    [result] = recorder.results
    assert result.running == ("Review the code", "Preview hub")
    assert result.text == "Waiting for the reviewers."


@pytest.mark.anyio
async def test_a_turn_that_waits_on_a_shell_and_a_monitor_is_not_the_end(tmp_path: Path) -> None:
    # What the user saw on 2026-12-03: the agent started two test suites in a
    # background shell and a Monitor on their log, and ended its turn to wait.
    # The monitor's event woke it; it said where things stood and waited on.
    recorder = _Recorder()
    session = SdkSession(SessionSpec(tmp_path, "m", None), recorder, tmp_path / "s.sock")
    stream = _Stream(
        [
            _started("b1", "local_bash", "Run lib/python, then p0078"),
            _started("m1", "local_bash", "Wait for the p0078 header"),  # a Monitor
            _result(result="The runs are in progress."),
            _notified("m1"),
            _result(result="lib/python passed; p0078 is running.", origin="task-notification"),
            _notified("b1"),
            _result(result="Both suites passed.", origin="task-notification"),
        ]
    )
    await session._read(cast(ClaudeSDKClient, stream))  # pyright: ignore[reportPrivateUsage]
    started, halfway, done = recorder.results
    assert started.running == ("Run lib/python, then p0078", "Wait for the p0078 header")
    assert halfway.running == ("Run lib/python, then p0078",)
    assert done.running == ()


@pytest.mark.anyio
async def test_an_agent_waiting_on_its_own_shell_is_still_at_work(tmp_path: Path) -> None:
    # The frames a live session sent on 2026-12-01 (docs/sdk-notes.md, Step 2
    # note 9): the agent stops while its shell runs, the CLI reports it
    # completed and wakes the main thread, then starts it again when the shell
    # ends, under the same task id and without a parent.
    recorder = _Recorder()
    session = SdkSession(SessionSpec(tmp_path, "m", None), recorder, tmp_path / "s.sock")
    stream = _Stream(
        [
            _started("a1", "local_agent", "Implement #12"),
            _started("b1", "local_bash", "Run the tests", parent="a1"),
            _notified("a1", "The tests are running in the background."),
            _result(result="The implementer is waiting on its tests.", origin="task-notification"),
            _notified("b1"),
            _started("a1", "local_agent", "Implement #12"),
            _notified("a1", "Done: 14 files changed."),
            _result(result="The implementer is done.", origin="task-notification"),
        ]
    )
    await session._read(cast(ClaudeSDKClient, stream))  # pyright: ignore[reportPrivateUsage]
    waiting, done = recorder.results
    assert waiting.running == ("Implement #12",)
    assert done.running == ()


@pytest.mark.anyio
async def test_a_stopped_turn_is_no_error_and_keeps_what_was_said(tmp_path: Path) -> None:
    """The frames an interrupt brought on 2026-12-12 (docs/sdk-notes.md,
    Step 2 note 18): what the model had written so far, the CLI's marker,
    and a result that is an error with no text, aborted, naming the message."""
    recorder = _Recorder()
    session = SdkSession(SessionSpec(tmp_path, "m", None), recorder, tmp_path / "s.sock")
    session._pending = "m1"  # pyright: ignore[reportPrivateUsage]
    diagnostic = ["[ede_diagnostic] result_type=user last_content_type=n/a stop_reason=null"]
    stream = _Stream(
        [
            SystemMessage("init", {"session_id": "s"}),
            AssistantMessage([TextBlock("one\ntwo\nthree")], "m"),
            UserMessage("[Request interrupted by user]"),
            _result(
                subtype="error_during_execution",
                is_error=True,
                errors=diagnostic,
                uuids=["m1"],
                terminal_reason="aborted_streaming",
            ),
            # An error the turn ended with by itself is still one.
            _result(subtype="error_max_turns", is_error=True, terminal_reason="max_turns"),
        ]
    )
    await session._read(cast(ClaudeSDKClient, stream))  # pyright: ignore[reportPrivateUsage]
    stopped, failed = recorder.results
    assert stopped == TurnResult("s", "one\ntwo\nthree", False, True, (), stopped=True)
    assert failed.is_error and not failed.stopped
    assert failed.text.startswith("The turn ended with an error (error_max_turns).")


class _Noting(FakeCLI):
    """A fake `claude` that notes, as each message comes, what its relay holds
    as the message awaiting an answer."""

    def __init__(self) -> None:
        super().__init__()
        self.relay: Relay | None = None
        self.noted_first: list[bool] = []

    async def write(self, data: str) -> None:
        message = json.loads(data)
        if message.get("type") == "user" and self.relay is not None:
            self.noted_first.append(self.relay.state.get("pending") == message["uuid"])
        await super().write(data)


@pytest.fixture
def relay_sock() -> Iterator[Path]:
    """A short path: a unix socket's has a limit of about 100 bytes."""
    folder = Path(tempfile.mkdtemp(prefix="ua", dir="/tmp"))
    yield folder / "s.sock"
    shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture(autouse=True)
def no_transcripts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Transcripts are looked for in the test's own folder, never yours."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))


async def _relay(
    sock: Path, cli: FakeCLI, prompt: str | None = PROMPT_VERSION, model: str = "m"
) -> tuple[Relay, asyncio.Task[None]]:
    """A relay in this process, whose `claude` was started with `prompt` and
    `model` (by default the current prompt, and the tests' sessions' model;
    with no prompt, a relay from before it said what it was started with)."""
    found = Relay(sock, cli, spawned=None if prompt is None else Spawned(prompt, model).json())
    task = asyncio.create_task(found.run())
    await until(sock.exists)
    return found, task


@pytest.mark.anyio
async def test_a_session_through_its_relay_acknowledges_only_what_it_handled(
    tmp_path: Path, relay_sock: Path
) -> None:
    """Through the SDK's own client: what a hub handled is forgotten by the
    relay; what came after it goes to the next hub; and the message awaiting
    an answer is noted before it is sent."""
    cli = _Noting()
    found, task = await _relay(relay_sock, cli)
    cli.relay = found
    spec = SessionSpec(tmp_path, "m", None)
    first = _Recorder()
    session = SdkSession(spec, first, relay_sock)
    await session.send("go")
    await until(lambda: first.results)
    assert first.results[0].text == "echo: go" and first.results[0].answered
    assert cli.noted_first == [True]
    await until(lambda: not found.backlog)  # each handled, so acknowledged
    await session.detach()
    assert found.state["pending"] is None

    cli.say(result("finished while no hub was attached"))
    second = _Recorder()
    await SdkSession(spec, second, relay_sock).attach()
    await until(lambda: second.results)
    assert second.results[0].text == "finished while no hub was attached"
    assert not second.results[0].answered  # a turn the session started itself
    assert not second.idle
    await cli.close()
    await task


@pytest.mark.anyio
async def test_a_message_queued_as_the_hub_stops_still_reaches_the_session(
    tmp_path: Path, relay_sock: Path
) -> None:
    """Let go of at once, before the message was written: it goes to the
    relay first, so the session answers it, for the next hub."""
    cli = FakeCLI()
    cli.answers = False
    _, task = await _relay(relay_sock, cli)
    session = SdkSession(SessionSpec(tmp_path, "m", None), _Recorder(), relay_sock)
    await session.send("go")
    assert session.sending()  # its client still connecting
    await session.detach()
    assert [m["message"]["content"] for m in cli.got if m.get("type") == "user"] == ["go"]
    assert not session.sending()
    await cli.close()
    await task


@pytest.mark.anyio
async def test_a_result_the_last_hub_handled_is_not_handled_again(
    tmp_path: Path, relay_sock: Path
) -> None:
    """A hub stopped between handling a result and acknowledging it: the
    relay gives it again, and the note says it was handled."""
    cli = FakeCLI()
    found, task = await _relay(relay_sock, cli)
    seen = result("the answer, handled already")
    found.state = {"last_result": seen["uuid"]}
    cli.say(seen)
    cli.say(result("the next one"))
    recorder = _Recorder()
    session = SdkSession(SessionSpec(tmp_path, "m", None), recorder, relay_sock)
    await session.attach()
    await until(lambda: recorder.results)
    await asyncio.sleep(0.05)
    assert [r.text for r in recorder.results] == ["the next one"]
    await session.detach()
    await cli.close()
    await task


@pytest.mark.anyio
async def test_a_session_taken_up_with_nothing_under_way_says_so(
    tmp_path: Path, relay_sock: Path
) -> None:
    cli = FakeCLI()
    found, task = await _relay(relay_sock, cli)
    cli.say({"type": "system", "subtype": "session_state_changed", "state": "idle"})
    await until(lambda: found.backlog)
    recorder = _Recorder()
    session = SdkSession(SessionSpec(tmp_path, "m", None), recorder, relay_sock)
    await session.attach()
    await until(lambda: recorder.idle)
    await session.detach()

    # Not when the session is started for a message: that one is under way.
    fresh = _Recorder()
    session = SdkSession(SessionSpec(tmp_path, "m", None), fresh, relay_sock)
    await session.send("go")
    await until(lambda: fresh.results)
    assert not fresh.idle
    await session.detach()
    await cli.close()
    await task


class _Interruptible(FakeCLI):
    """A fake `claude` that works on each message until it is interrupted,
    as the CLI does (docs/sdk-notes.md, Step 2 note 18): the interrupt ends
    the turn under way with an aborted result, and ends background agents;
    a shell lives on until `stop_task` stops it. With no turn under way it
    answers the interrupt and says nothing more."""

    def __init__(self) -> None:
        super().__init__()
        self.answers = False
        self.working_on: str | None = None  # the uuid of the message in hand

    async def write(self, data: str) -> None:
        message: dict[str, Any] = json.loads(data)
        request: dict[str, Any] = message.get("request") or {}
        if message.get("type") == "user":
            self.working_on = message.get("uuid")
            self.say({"type": "system", "subtype": "init", "session_id": "s"})
            text = {"type": "text", "text": "Rewriting everything…"}
            content = {"role": "assistant", "content": [text], "model": "m"}
            self.say({"type": "assistant", "message": content, "parent_tool_use_id": None})
        elif request.get("subtype") == "interrupt" and self.working_on is not None:
            aborted = result("", self.working_on)
            aborted |= {"subtype": "error_during_execution", "is_error": True, "result": None}
            self.say(aborted | {"terminal_reason": "aborted_tools"})
            self.working_on = None
        elif request.get("subtype") == "stop_task":
            self.say(_task_frame("task_updated", request["task_id"], patch={"status": "killed"}))
        await super().write(data)


def _task_frame(subtype: str, task_id: str, **fields: Any) -> dict[str, Any]:
    frame = {"type": "system", "subtype": subtype, "task_id": task_id, "uuid": task_id}
    return frame | {"session_id": "s", **fields}


def _sent(cli: FakeCLI, subtype: str) -> list[dict[str, Any]]:
    """The control requests of `subtype` the hub sent the CLI."""
    return [
        m["request"]
        for m in cli.got
        if m.get("type") == "control_request" and m["request"].get("subtype") == subtype
    ]


@pytest.mark.anyio
async def test_a_stop_ends_the_turn_and_the_work_it_left_running(
    tmp_path: Path, relay_sock: Path
) -> None:
    """Through its relay, as for a session that outlived a restart: the
    interrupt ends the turn, whose result says it was stopped, and each
    task still running is stopped too."""
    cli = _Interruptible()
    _, task = await _relay(relay_sock, cli)
    recorder = _Recorder()
    session = SdkSession(SessionSpec(tmp_path, "m", None), recorder, relay_sock)
    await session.send("rewrite the parser")
    await until(lambda: cli.working_on is not None)
    cli.say(_task_frame("task_started", "b1", description="Tests", task_type="local_bash"))
    await until(lambda: "" in recorder.doing and len(recorder.doing) >= 2)
    await asyncio.sleep(0.05)  # the task frame handled
    assert await session.stop()
    await until(lambda: recorder.results)
    [stopped] = recorder.results
    assert (stopped.stopped, stopped.is_error, stopped.answered) == (True, False, True)
    assert stopped.text == "Rewriting everything…"
    assert len(_sent(cli, "interrupt")) == 1
    assert [r["task_id"] for r in _sent(cli, "stop_task")] == ["b1"]
    await session.detach()
    await cli.close()
    await task


@pytest.mark.anyio
async def test_a_stop_with_no_turn_under_way_is_said_by_the_session(
    tmp_path: Path, relay_sock: Path
) -> None:
    """Its turn over, a background shell left running: the CLI says
    nothing after the interrupt, so the session says the stopped turn."""
    cli = FakeCLI()
    _, task = await _relay(relay_sock, cli)
    recorder = _Recorder()
    session = SdkSession(SessionSpec(tmp_path, "m", None), recorder, relay_sock)
    cli.say(_task_frame("task_started", "b1", description="Dev server", task_type="local_bash"))
    await session.send("start the server")
    await until(lambda: recorder.results)
    assert recorder.results[0].running == ("Dev server",)
    assert await session.stop()
    assert recorder.results[1] == TurnResult(None, "", False, answered=False, stopped=True)
    assert [r["task_id"] for r in _sent(cli, "stop_task")] == ["b1"]
    await session.detach()
    assert not await session.stop()  # let go of: nothing here to stop
    await cli.close()
    await task


class _Starts:
    """A stand-in for `relay.start`: a relay in this process, whose `claude`
    (a FakeCLI) starts with the current prompt. It keeps each spec, and
    waits for `gate`, if set, as a real `claude` takes a while to start."""

    def __init__(self) -> None:
        self.specs: list[dict[str, Any]] = []
        self.clis: list[FakeCLI] = []
        self.tasks: list[asyncio.Task[None]] = []
        self.gate: asyncio.Event | None = None

    async def __call__(self, sock: Path, spec: dict[str, Any], spawn: object = None) -> None:
        self.specs.append(spec)
        if self.gate is not None:
            await self.gate.wait()
        cli = FakeCLI()
        self.clis.append(cli)
        spawned = Spawned.now(str(spec["model"])).json()
        self.tasks.append(asyncio.create_task(Relay(sock, cli, spawned=spawned).run()))
        await until(sock.exists)

    async def close(self) -> None:
        for cli in self.clis:
            await cli.close()
        await asyncio.gather(*self.tasks)


def _users(cli: FakeCLI) -> list[str]:
    """The messages the hub wrote to this `claude`, as the user wrote them."""
    said: list[str] = []
    for m in cli.got:
        if m.get("type") == "user":
            content = m["message"]["content"]
            said.append(content if isinstance(content, str) else content[0]["text"])
    return said


def _noted(cli: FakeCLI) -> list[bool]:
    """Whether each message the hub wrote to this `claude` ended with
    PROMPT_NOTE, as a block of its own."""
    return [
        isinstance(m["message"]["content"], list)
        and m["message"]["content"][-1] == {"type": "text", "text": PROMPT_NOTE}
        for m in cli.got
        if m.get("type") == "user"
    ]


@pytest.mark.anyio
async def test_a_session_on_an_old_prompt_starts_again_and_carries_on(
    tmp_path: Path, relay_sock: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its relay's `claude` started before Usher's prompt changed (a relay
    from before prompts had versions says none): at rest, the relay is ended
    and started again, resuming the session, and the next message goes to
    the new `claude`, even one sent while it starts."""
    old = FakeCLI()
    _, old_task = await _relay(relay_sock, old, prompt=None)
    starts = _Starts()
    starts.gate = asyncio.Event()
    monkeypatch.setattr(relay, "start", starts)
    recorder = _Recorder()
    session_id = "6f1c7f9e-0000-4000-8000-000000000001"
    session = SdkSession(SessionSpec(tmp_path, "m", session_id), recorder, relay_sock)
    await session.send("go")
    await until(lambda: recorder.results)

    assert await session.refresh(lambda: True, "m")
    assert session.sending()  # its `claude` is starting again
    await session.send("again")
    await old_task  # the old relay ended, and its `claude` with it
    assert old.closed and _users(old) == ["go"]
    assert _noted(old) == [True]  # told the current prompt, as it had another
    starts.gate.set()
    await until(lambda: len(recorder.results) == 2)
    assert recorder.results[1].answered
    assert [s["resume"] for s in starts.specs] == [session_id]
    assert _users(starts.clis[0]) == ["again"]
    assert _noted(starts.clis[0]) == [False]  # told once is enough
    assert not session.sending()
    assert not await session.refresh(lambda: True, "m")  # it has the current prompt now
    assert len(starts.specs) == 1
    await session.detach()
    await starts.close()


@pytest.mark.anyio
async def test_a_session_on_another_model_starts_again_and_one_can_be_asked_to(
    tmp_path: Path, relay_sock: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The case of 2026-12-23: usher.toml set a repo's model to "opus" and
    the hub started again, but its relay kept the `claude` started on
    claude-opus-5-5. The relay says what its `claude` was started with, the
    prompt and the model in one record, and one check starts it again, on
    the model its project has now. The user may ask for it too, with the
    same care: only at rest."""
    old = FakeCLI()
    _, old_task = await _relay(relay_sock, old, model="claude-opus-5-5")
    starts = _Starts()
    monkeypatch.setattr(relay, "start", starts)
    recorder = _Recorder()
    session_id = "6f1c7f9e-0000-4000-8000-000000000002"
    session = SdkSession(SessionSpec(tmp_path, "opus", session_id), recorder, relay_sock)
    await session.send("go")
    await until(lambda: recorder.results)
    assert await session.refresh(lambda: False, "opus") is None  # the hub's own check holds it
    assert await session.refresh(lambda: True, "opus") == "the model"
    await old_task
    await until(lambda: starts.clis)
    assert [(s["model"], s["resume"]) for s in starts.specs] == [("opus", session_id)]
    await session.send("again")
    await until(lambda: len(recorder.results) == 2)
    assert _noted(starts.clis[0]) == [False]  # the prompt was current: no note
    assert await session.refresh(lambda: True, "opus") is None  # current in both now
    # Asked: started again though nothing is out of date, resuming.
    assert await session.refresh(lambda: True, "opus", asked=True) == "asked"
    await until(lambda: len(starts.clis) == 2)
    await session.send("once more")
    await until(lambda: len(recorder.results) == 3)
    assert [s["resume"] for s in starts.specs] == [session_id, session_id]
    await session.detach()
    await starts.close()


def test_what_a_claude_was_spawned_with_is_one_record() -> None:
    """A relay's hello, read: protocol 3 as first built said the prompt
    alone; one from before said nothing, which is out of date in both."""
    now = Spawned.now("opus")
    assert Spawned.from_hello({"spawned": now.json()}).stale(now) == []
    assert Spawned.from_hello({"spawned": {"prompt": PROMPT_VERSION, "model": "x"}}).stale(now) == [
        "the model"
    ]
    assert Spawned.from_hello({"prompt": PROMPT_VERSION}).stale(now) == ["the model"]
    assert Spawned.from_hello({}).stale(now) == ["Usher's prompt", "the model"]


@pytest.mark.anyio
async def test_a_conversation_recorded_with_an_old_prompt_is_told_the_new_one(
    tmp_path: Path, relay_sock: Path
) -> None:
    """The CLI sends a conversation the system prompt it recorded, even from
    a `claude` started with the current one, so the next message carries the
    current one in a note, once; and again after a compaction recorded an
    old one. A conversation that has it is told nothing, whatever its
    `claude` started with."""
    session_id = "6f1c7f9e-0000-4000-8000-000000000002"
    transcript = tmp_path / "claude" / "projects" / "-repo" / f"{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(_snapshot(OLD_PROMPT) + "\n")
    cli = FakeCLI()
    _, task = await _relay(relay_sock, cli)  # a `claude` with the current prompt
    recorder = _Recorder()
    session = SdkSession(SessionSpec(tmp_path, "m", session_id), recorder, relay_sock)
    await session.send("go")
    await until(lambda: recorder.results)
    await session.send("go on")
    await until(lambda: len(recorder.results) == 2)
    assert _users(cli) == ["go", "go on"] and _noted(cli) == [True, False]

    cli.say({"type": "system", "subtype": "compact_boundary", "compact_metadata": {}})
    transcript.write_text(BOUNDARY + "\n" + _snapshot(OLD_PROMPT) + "\n")
    await session.send("and then")
    await until(lambda: len(recorder.results) == 3)
    assert _noted(cli)[-1]
    await session.detach()

    transcript.write_text(_snapshot(USHER_PROMPT) + "\n")
    old = FakeCLI()
    await cli.close()
    await task
    _, task = await _relay(relay_sock, old, prompt=None)
    session = SdkSession(SessionSpec(tmp_path, "m", session_id), _Recorder(), relay_sock)
    await session.send("go")
    await until(lambda: _users(old))
    assert _noted(old) == [False]
    await session.detach()
    await old.close()
    await task


@pytest.mark.anyio
async def test_a_session_on_an_old_prompt_keeps_it_while_anything_is_under_way(
    tmp_path: Path, relay_sock: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never while a turn runs, an answer is to come, background work runs or
    the session set a timer of its own, which a new `claude` would not
    have; nor when the hub says no."""
    cli = FakeCLI()
    cli.answers = False
    found, task = await _relay(relay_sock, cli, prompt=None)
    starts = _Starts()
    monkeypatch.setattr(relay, "start", starts)
    recorder = _Recorder()
    session = SdkSession(SessionSpec(tmp_path, "m", None), recorder, relay_sock)
    assert not await session.refresh(lambda: True, "m")  # not running here

    await session.send("run the tests")
    await until(lambda: _users(cli))
    assert not await session.refresh(lambda: True, "m")  # its answer is to come
    [sent] = [m for m in cli.got if m.get("type") == "user"]
    cli.say(_task_frame("task_started", "b1", description="Tests", task_type="local_bash"))
    cli.say(result("Waiting for the tests.", sent["uuid"]))
    await until(lambda: recorder.results)
    assert not await session.refresh(lambda: True, "m")  # its background shell runs

    cli.say(_task_frame("task_updated", "b1", patch={"status": "completed"}))
    cli.say({"type": "system", "subtype": "init", "session_id": "s"})  # a turn of its own
    await until(lambda: recorder.doing)  # its first activity
    assert not await session.refresh(lambda: True, "m")  # in a turn
    call = {"type": "tool_use", "id": "t1", "name": "ScheduleWakeup", "input": {"delay": 600}}
    content = {"role": "assistant", "content": [call], "model": "m"}
    cli.say({"type": "assistant", "message": content, "parent_tool_use_id": None})
    cli.say(result("The tests passed. Checking again in ten minutes."))
    await until(lambda: len(recorder.results) == 2)
    assert not await session.refresh(lambda: True, "m")  # its timer would be lost
    assert found.state["timers"] is True  # for the next hub too
    session._timers = False  # pyright: ignore[reportPrivateUsage]  (as if it had none)
    assert not await session.refresh(lambda: False, "m")  # the hub says no
    assert starts.specs == []
    # Asked, from the row whose confirm says a timer of its own is lost: it goes.
    session._timers = True  # pyright: ignore[reportPrivateUsage]
    assert await session.refresh(lambda: True, "m", asked=True) == "asked"
    await until(lambda: starts.specs)
    await session.detach()
    await cli.close()
    await task


def test_tasks_count_an_agent_while_anything_it_launched_runs() -> None:
    tasks = Tasks()
    tasks.started("a", "local_agent", "Lead", None)
    tasks.started("b", "local_agent", "Helper", "a")
    tasks.started("m", "monitor", "Watch the log", "b")  # the helper's stands for it
    tasks.started("s", "local_bash", "Dev server", None)  # the main thread's
    assert tasks.running() == ("Lead", "Helper", "Dev server")
    tasks.ended("s")
    assert tasks.running() == ("Lead", "Helper")
    tasks.ended("a")
    tasks.ended("b")
    assert tasks.running() == ("Lead", "Helper")  # both wait on the monitor
    tasks.ended("m")
    assert tasks.running() == ()
    tasks.started("b", "local_agent", "Helper", None)  # resumed: keeps its parent
    tasks.started("t", "local_bash", "Tests", "b")
    tasks.ended("b")
    assert tasks.running() == ("Lead", "Helper")
    tasks.ended("t")
    tasks.ended("unknown")
    assert tasks.running() == ()


def test_tasks_survive_the_relay_as_json() -> None:
    tasks = Tasks()
    tasks.started("a", "local_agent", "Implement", None)
    tasks.started("t", "local_bash", "Tests", "a")
    tasks.started("d", "local_bash", "Done shell", "a")
    tasks.ended("d")  # an ended shell is dropped, so the note stays small
    tasks.ended("a")
    saved = json.loads(json.dumps(tasks.saved()))
    assert set(saved) == {"a", "t"}
    again = Tasks.restore(saved)
    assert again.running() == ("Implement",)
    again.ended("t")
    assert again.running() == ()
    # A relay noted by a hub from before the ledger kept only agents at work.
    assert Tasks.restore(None, {"a": "Review"}).running() == ("Review",)
    assert Tasks.restore(None, None).running() == ()


def test_tasks_with_an_unknown_or_looping_parent() -> None:
    tasks = Tasks()
    tasks.started("s", "local_bash", "Tests", "gone")  # launched by an agent not tracked
    assert tasks.running() == ("Tests",)  # still work, with no agent to stand for it
    tasks.ended("s")
    tasks.started("a", "local_agent", "A", "b")
    tasks.started("b", "local_agent", "B", "a")
    tasks.ended("a")
    assert tasks.running() == ("A", "B")


def test_result_text() -> None:
    assert result_text(_result(result="All done.")) == "All done."
    assert result_text(_result(result=None)) == ""
    text = result_text(_result(subtype="error_max_turns", is_error=True, errors=["too many"]))
    assert "error_max_turns" in text
    assert "too many" in text


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"PATH": "/bin", "CLAUDE_CONFIG_DIR": "/x"}, []),
        (
            {
                "CLAUDECODE": "1",
                "CLAUDE_CODE_SESSION_ID": "s",
                "CLAUDE_CODE_MESSAGING_SOCKET": "/s",
                "CLAUDE_CODE_CHILD_NOTES_DIR": "/n",
                "CLAUDE_EFFORT": "high",
                "CLAUDE_CONFIG_DIR": "/x",
                "CLAUDE_CODE_USE_BEDROCK": "1",
                "PATH": "/bin",
            },
            [
                "CLAUDECODE",
                "CLAUDE_CODE_CHILD_NOTES_DIR",
                "CLAUDE_CODE_MESSAGING_SOCKET",
                "CLAUDE_CODE_SESSION_ID",
                "CLAUDE_EFFORT",
            ],
        ),
    ],
)
def test_session_env_vars(env: dict[str, str], expected: list[str]) -> None:
    assert session_env_vars(env) == expected


def test_without_venv_drops_the_hubs_venv() -> None:
    env = {
        "PATH": "/hub/.venv/bin:/usr/local/bin::/hub/.venv/bin/:/usr/bin",
        "VIRTUAL_ENV": "/hub/.venv/",
        "VIRTUAL_ENV_PROMPT": "usher",
        "UV_RUN_RECURSION_DEPTH": "1",
        "HOME": "/home/me",
    }
    assert without_venv(env, "/hub/.venv") == {
        "PATH": "/usr/local/bin::/usr/bin",
        "HOME": "/home/me",
    }


def test_without_venv_keeps_another_venv() -> None:
    env = {"PATH": "/proj/.venv/bin:/usr/bin", "VIRTUAL_ENV": "/proj/.venv"}
    assert without_venv(env, "/hub/.venv") == env


def test_what_looks_like_a_secret_leaves_the_environment_sessions_inherit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A token exported in the shell that starts the hub reached every command
    every session ran. The CLI's own sign-in stays, as does what usher.toml
    keeps."""
    env = {
        "CONFLUENCE_API_TOKEN": "t",
        "GH_TOKEN": "t",
        "AWS_SECRET_ACCESS_KEY": "t",
        "AWS_SESSION_TOKEN": "t",
        "DB_PASSWORD": "t",
        "STRIPE_SECRET": "t",
        "GOOGLE_APPLICATION_CREDENTIALS": "t",
        "npm_config_token": "t",
        "ANTHROPIC_API_KEY": "t",  # the session's `claude` signs in with it
        "CLAUDE_CODE_OAUTH_TOKEN": "t",
        "PATH": "/usr/bin",
        "SSH_AUTH_SOCK": "/tmp/agent",
        "MONKEY": "x",
        "KEYBOARD": "x",
        "TOKENIZERS_PARALLELISM": "false",
    }
    assert secret_vars(env, keep=["GH_TOKEN"]) == [
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "CONFLUENCE_API_TOKEN",
        "DB_PASSWORD",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "STRIPE_SECRET",
        "npm_config_token",
    ]
    for name in secret_vars(os.environ):  # this run's own, put back after it
        monkeypatch.delenv(name)
    monkeypatch.setenv("CONFLUENCE_API_TOKEN", "t")
    monkeypatch.setenv("GH_TOKEN", "t")
    assert scrub_secrets(keep=["GH_TOKEN"]) == ["CONFLUENCE_API_TOKEN"]
    assert "CONFLUENCE_API_TOKEN" not in os.environ and os.environ["GH_TOKEN"] == "t"
