"""The queue rule, as one pure function."""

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


def queue_order(cards: Iterable[Waiting]) -> list[Waiting]:
    """Order open cards, next card first.

    Cards from the highest-weight project come first; ties go to the card that
    has waited longest. A skipped card goes to the back: behind every card that
    has not been skipped, whatever its weight, and behind cards skipped before it.
    """

    def key(card: Waiting) -> tuple[int, float, float, int]:
        if card.skipped_at is None:
            return (0, -card.weight, card.created_at, card.card_id)
        return (1, card.skipped_at, 0.0, card.card_id)

    return sorted(cards, key=key)
