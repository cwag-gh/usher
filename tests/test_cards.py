from __future__ import annotations

import pytest

from usher.cards import (
    Action,
    CardError,
    CardState,
    Kind,
    Permission,
    RunState,
    Status,
    Transition,
    actions_for,
    project_status,
    transition,
)

OPEN = CardState.OPEN


@pytest.mark.parametrize(
    ("kind", "action", "expected"),
    [
        (Kind.REPLY, Action.REPLY, Transition(CardState.ANSWERED, send=True)),
        (Kind.REPLY, Action.SKIP, Transition(OPEN, requeue=True)),
        (Kind.REPLY, Action.CLOSE, Transition(CardState.CLOSED)),
        (Kind.REPLY, Action.SUPERSEDE, Transition(CardState.ANSWERED)),
        (
            Kind.PERMISSION,
            Action.ALLOW_ONCE,
            Transition(CardState.ANSWERED, permission=Permission.ALLOW_ONCE),
        ),
        (
            Kind.PERMISSION,
            Action.ALLOW_ALWAYS,
            Transition(CardState.ANSWERED, permission=Permission.ALLOW_ALWAYS),
        ),
        (Kind.PERMISSION, Action.DENY, Transition(CardState.ANSWERED, permission=Permission.DENY)),
        (Kind.PERMISSION, Action.EXPIRE, Transition(CardState.STALE)),
    ],
)
def test_transitions(kind: Kind, action: Action, expected: Transition) -> None:
    assert transition(kind, OPEN, action) == expected


@pytest.mark.parametrize(
    ("kind", "action"),
    [
        (Kind.REPLY, Action.ALLOW_ONCE),
        (Kind.REPLY, Action.ALLOW_ALWAYS),
        (Kind.REPLY, Action.DENY),
        (Kind.REPLY, Action.EXPIRE),
        (Kind.PERMISSION, Action.REPLY),
        (Kind.PERMISSION, Action.SKIP),
        (Kind.PERMISSION, Action.CLOSE),
        (Kind.PERMISSION, Action.SUPERSEDE),
    ],
)
def test_action_does_not_apply_to_kind(kind: Kind, action: Action) -> None:
    with pytest.raises(CardError, match="does not apply"):
        transition(kind, OPEN, action)


@pytest.mark.parametrize("state", [CardState.ANSWERED, CardState.CLOSED, CardState.STALE])
@pytest.mark.parametrize("action", [Action.REPLY, Action.SKIP, Action.CLOSE])
def test_only_open_cards_take_actions(state: CardState, action: Action) -> None:
    with pytest.raises(CardError, match="already"):
        transition(Kind.REPLY, state, action)


def test_every_button_is_a_valid_action() -> None:
    for kind in Kind:
        for action in actions_for(kind):
            transition(kind, OPEN, action)


@pytest.mark.parametrize(
    ("run_state", "open_cards", "expected"),
    [
        (RunState.IDLE, 0, Status.IDLE),
        (RunState.IDLE, 1, Status.WAITING),
        (RunState.WORKING, 0, Status.WORKING),
        (RunState.WORKING, 2, Status.WAITING),
        (RunState.ERROR, 0, Status.ERROR),
        (RunState.ERROR, 1, Status.ERROR),
    ],
)
def test_project_status(run_state: RunState, open_cards: int, expected: Status) -> None:
    assert project_status(run_state, open_cards) is expected
