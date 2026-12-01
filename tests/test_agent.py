from __future__ import annotations

from pathlib import Path
from typing import Literal, cast

import pytest
from claude_agent_sdk import ResultMessage, SessionMessage
from claude_agent_sdk.types import (
    MessageOrigin,
    PermissionResultAllow,
    PermissionResultDeny,
    PermissionRuleValue,
    PermissionUpdate,
)

from usher.agent import (
    MAX_MESSAGE_BYTES,
    SdkSession,
    SessionListener,
    SessionSpec,
    always_allow_updates,
    answers,
    describe_rule,
    last_assistant_uuid,
    permission_result,
    result_text,
    session_env_vars,
    user_message,
)
from usher.cards import Permission

RULE = PermissionUpdate(
    type="addRules",
    rules=[PermissionRuleValue("Bash", "npm test")],
    behavior="allow",
    destination="localSettings",
)
MODE = PermissionUpdate(type="setMode", mode="acceptEdits", destination="session")
DIRS = PermissionUpdate(type="addDirectories", directories=["/tmp"], destination="session")


def test_always_allow_keeps_only_rule_suggestions() -> None:
    assert always_allow_updates([MODE, RULE, DIRS]) == [RULE]


def test_a_session_takes_messages_larger_than_the_sdk_default(tmp_path: Path) -> None:
    """The SDK's 1 MB default ended a session whose tool result held a screenshot."""
    spec = SessionSpec(cwd=tmp_path, model="claude-opus-5-5", resume=None)
    session = SdkSession(spec, cast(SessionListener, None))
    options = session._options()  # pyright: ignore[reportPrivateUsage]
    assert options.max_buffer_size == MAX_MESSAGE_BYTES
    assert MAX_MESSAGE_BYTES >= 32 * 1024 * 1024


@pytest.mark.parametrize(
    ("update", "expected"),
    [
        (RULE, "Bash(npm test)"),
        (
            PermissionUpdate(
                type="addRules", rules=[PermissionRuleValue("Read")], behavior="allow"
            ),
            "Read",
        ),
        (
            PermissionUpdate(
                type="addRules",
                rules=[PermissionRuleValue("Bash", "ls"), PermissionRuleValue("Bash", "pwd")],
                behavior="allow",
            ),
            "Bash(ls), Bash(pwd)",
        ),
    ],
)
def test_describe_rule(update: PermissionUpdate, expected: str) -> None:
    assert describe_rule(update) == expected


@pytest.mark.parametrize(
    ("answer", "rules", "expected"),
    [
        (Permission.ALLOW_ONCE, [RULE], PermissionResultAllow(updated_input={"command": "x"})),
        (
            Permission.ALLOW_ALWAYS,
            [RULE],
            PermissionResultAllow(updated_input={"command": "x"}, updated_permissions=[RULE]),
        ),
        (Permission.ALLOW_ALWAYS, [], PermissionResultAllow(updated_input={"command": "x"})),
        (
            Permission.DENY,
            [RULE],
            PermissionResultDeny(message="The user denied this request in Usher."),
        ),
    ],
)
def test_permission_result(
    answer: Permission,
    rules: list[PermissionUpdate],
    expected: PermissionResultAllow | PermissionResultDeny,
) -> None:
    assert permission_result(answer, {"command": "x"}, rules) == expected


def _result(
    result: str | None = None,
    subtype: str = "success",
    is_error: bool = False,
    errors: list[str] | None = None,
    origin: str | None = None,
    uuids: list[str] | None = None,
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


def test_last_assistant_uuid() -> None:
    def m(type: Literal["user", "assistant"], uuid: str) -> SessionMessage:
        return SessionMessage(type=type, uuid=uuid, session_id="s", message={})

    assert last_assistant_uuid([m("user", "u1"), m("assistant", "a1"), m("user", "u2")]) == "a1"
    assert last_assistant_uuid([m("user", "u1")]) is None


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
