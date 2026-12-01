"""The card lifecycle and project status, as pure functions."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class Kind(StrEnum):
    REPLY = "reply"
    PERMISSION = "permission"


class CardState(StrEnum):
    OPEN = "open"
    ANSWERED = "answered"
    CLOSED = "closed"
    # The session no longer waits on this card (its permission request was
    # cancelled, or the hub restarted while it was open).
    STALE = "stale"


class Action(StrEnum):
    # Buttons on a reply card.
    REPLY = "reply"
    SKIP = "skip"
    CLOSE = "close"
    # Buttons on a permission card.
    ALLOW_ONCE = "allow-once"
    ALLOW_ALWAYS = "allow-always"
    DENY = "deny"
    # Not buttons: an instruction sent from the overview answers the project's
    # open reply card, and a permission request that went away expires its card.
    SUPERSEDE = "supersede"
    EXPIRE = "expire"


class Permission(StrEnum):
    ALLOW_ONCE = "allow-once"
    ALLOW_ALWAYS = "allow-always"
    DENY = "deny"


@dataclass(frozen=True)
class Transition:
    state: CardState
    requeue: bool = False  # the card goes to the back of the queue
    send: bool = False  # the answer text goes to the session as the next message
    permission: Permission | None = None  # the answer to a waiting permission request


class CardError(Exception):
    pass


_TRANSITIONS: dict[tuple[Kind, Action], Transition] = {
    (Kind.REPLY, Action.REPLY): Transition(CardState.ANSWERED, send=True),
    (Kind.REPLY, Action.SKIP): Transition(CardState.OPEN, requeue=True),
    (Kind.REPLY, Action.CLOSE): Transition(CardState.CLOSED),
    (Kind.REPLY, Action.SUPERSEDE): Transition(CardState.ANSWERED),
    (Kind.PERMISSION, Action.ALLOW_ONCE): Transition(
        CardState.ANSWERED, permission=Permission.ALLOW_ONCE
    ),
    (Kind.PERMISSION, Action.ALLOW_ALWAYS): Transition(
        CardState.ANSWERED, permission=Permission.ALLOW_ALWAYS
    ),
    (Kind.PERMISSION, Action.DENY): Transition(CardState.ANSWERED, permission=Permission.DENY),
    (Kind.PERMISSION, Action.EXPIRE): Transition(CardState.STALE),
}


def transition(kind: Kind, state: CardState, action: Action) -> Transition:
    """What an action does to a card. Only open cards can be acted on."""
    if state is not CardState.OPEN:
        raise CardError(f"this card is already {state}")
    found = _TRANSITIONS.get((kind, action))
    if found is None:
        raise CardError(f"{action} does not apply to a {kind} card")
    return found


def actions_for(kind: Kind) -> list[Action]:
    """The buttons a card of this kind shows, in display order."""
    if kind is Kind.REPLY:
        return [Action.REPLY, Action.SKIP, Action.CLOSE]
    return [Action.ALLOW_ONCE, Action.ALLOW_ALWAYS, Action.DENY]


class RunState(StrEnum):
    """What the hub stores about a project's session."""

    IDLE = "idle"
    WORKING = "working"
    ERROR = "error"


class Status(StrEnum):
    """What the overview shows for a project."""

    WORKING = "working"
    WAITING = "waiting on you"
    IDLE = "idle"
    ERROR = "error"


def project_status(run_state: RunState, open_cards: int) -> Status:
    """Error first, then anything waiting on you, then the session's own state."""
    if run_state is RunState.ERROR:
        return Status.ERROR
    if open_cards > 0:
        return Status.WAITING
    if run_state is RunState.WORKING:
        return Status.WORKING
    return Status.IDLE
