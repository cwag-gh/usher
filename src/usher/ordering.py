"""The queue rule, as pure functions."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass


@dataclass(frozen=True)
class Waiting:
    """An open card as the queue sees it."""

    card_id: int
    weight: int
    created_at: float
    skipped_at: float | None = None
    snoozed_until: float | None = None  # "not now": out of the queue until then
    focused: bool = False  # its project is the one in focus


@dataclass(frozen=True)
class Focus:
    """A focus block: staying on one project, until when."""

    until: float

    def active(self, now: float) -> bool:
        return now < self.until


@dataclass(frozen=True)
class Placed:
    """A card in the queue, and why it is where it is."""

    card: Waiting
    reason: str


def placed(cards: Iterable[Waiting], now: float, focus: Focus | None = None) -> list[Placed]:
    """Order open cards, next card first, each with the reason for its place.

    A card parked with "not now" stays out until its time comes, then takes its
    place again as if never skipped. The rest: cards from the highest-weight
    project first; ties go to the card that has waited longest. A skipped card
    goes to the back: behind every card that has not been skipped, whatever its
    weight, and behind cards skipped before it.

    While a project is in focus (a focus block) only its cards are in the
    queue; every other project's is held, and back in its place when the
    block ends.
    """
    staying = focus is not None and focus.active(now)

    def key(card: Waiting) -> tuple[int, float, float, int]:
        if card.skipped_at is None:
            return (0, -card.weight, card.created_at, card.card_id)
        return (1, card.skipped_at, 0.0, card.card_id)

    def reason(card: Waiting) -> str:
        if card.skipped_at is not None:
            return "in focus, skipped" if staying else "skipped"
        return "in focus" if staying else f"weight {card.weight}"

    shown = [
        card
        for card in cards
        if (card.snoozed_until is None or card.snoozed_until <= now)
        and (card.focused or not staying)
    ]
    return [Placed(card, reason(card)) for card in sorted(shown, key=key)]


def queue_order(
    cards: Iterable[Waiting], now: float = 0.0, focus: Focus | None = None
) -> list[Waiting]:
    """The cards of `placed`, without the reasons."""
    return [p.card for p in placed(cards, now, focus)]
