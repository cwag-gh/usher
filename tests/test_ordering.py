from __future__ import annotations

import pytest

from usher.ordering import Waiting, queue_order

W = Waiting


@pytest.mark.parametrize(
    ("cards", "expected"),
    [
        pytest.param([], [], id="empty"),
        pytest.param([W(1, 1, 10.0)], [1], id="one card"),
        pytest.param(
            [W(1, 1, 10.0), W(2, 3, 20.0), W(3, 2, 5.0)], [2, 3, 1], id="higher weight first"
        ),
        pytest.param(
            [W(1, 2, 30.0), W(2, 2, 10.0), W(3, 2, 20.0)],
            [2, 3, 1],
            id="same weight: longest waiting first",
        ),
        pytest.param(
            [W(1, 2, 10.0), W(2, 2, 10.0)], [1, 2], id="same weight and age: lower id first"
        ),
        pytest.param(
            [W(1, 5, 10.0, skipped_at=50.0), W(2, 1, 20.0)],
            [2, 1],
            id="skipped goes behind every unskipped card, whatever its weight",
        ),
        pytest.param(
            [W(1, 1, 10.0, skipped_at=60.0), W(2, 5, 20.0, skipped_at=50.0), W(3, 1, 99.0)],
            [3, 2, 1],
            id="skipped cards keep the order they were skipped in",
        ),
        pytest.param([W(1, -1, 10.0), W(2, 0, 20.0)], [2, 1], id="negative weights sort lowest"),
    ],
)
def test_queue_order(cards: list[Waiting], expected: list[int]) -> None:
    assert [c.card_id for c in queue_order(cards)] == expected


def test_queue_order_is_pure() -> None:
    cards = [W(2, 1, 20.0), W(1, 1, 10.0)]
    queue_order(cards)
    assert [c.card_id for c in cards] == [2, 1]
