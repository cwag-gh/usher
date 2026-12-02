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
    """Staying on one project for a while: since when, and until when (None:
    until it is left)."""

    since: float
    until: float | None = None

    def active(self, now: float) -> bool:
        return self.until is None or now < self.until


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

    While a project is in focus its cards come first, skipped ones last among
    them. Other projects' cards follow, so they are seen while it works, but
    each only once: one skipped during the focus is left out until it ends.
    """
    staying = focus is not None and focus.active(now)
    since = focus.since if focus is not None else 0.0

    def key(card: Waiting) -> tuple[int, int, float, float, int]:
        group = 0 if staying and card.focused else 1
        if card.skipped_at is None:
            return (group, 0, -card.weight, card.created_at, card.card_id)
        return (group, 1, card.skipped_at, 0.0, card.card_id)

    def reason(card: Waiting) -> str:
        if staying and card.focused:
            return "in focus" if card.skipped_at is None else "in focus, skipped"
        if card.skipped_at is not None:
            return "skipped"
        return "while the focus works" if staying else f"weight {card.weight}"

    shown: list[Waiting] = []
    for card in cards:
        if card.snoozed_until is not None and card.snoozed_until > now:
            continue
        seen = card.skipped_at is not None and card.skipped_at >= since
        if staying and not card.focused and seen:
            continue  # shown once during the focus, and skipped
        shown.append(card)
    return [Placed(card, reason(card)) for card in sorted(shown, key=key)]


def queue_order(
    cards: Iterable[Waiting], now: float = 0.0, focus: Focus | None = None
) -> list[Waiting]:
    """The cards of `placed`, without the reasons."""
    return [p.card for p in placed(cards, now, focus)]
