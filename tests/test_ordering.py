from __future__ import annotations

import pytest

from usher.ordering import Focus, Waiting, placed, queue_order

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


def ids(cards: list[Waiting]) -> list[int]:
    return [c.card_id for c in cards]


def test_a_card_set_aside_comes_back_in_its_place() -> None:
    cards = [W(1, 1, 10.0), W(2, 3, 20.0, snoozed_until=100.0)]
    assert ids(queue_order(cards, now=50.0)) == [1]  # out of the queue for now
    assert ids(queue_order(cards, now=100.0)) == [2, 1]  # back, in its place


def test_a_focus_holds_every_other_projects_card_until_it_ends() -> None:
    focus = Focus(until=300.0)
    cards = [
        W(1, 9, 10.0),  # heavy, but not in focus
        W(2, 1, 50.0, focused=True),
        W(3, 1, 40.0, skipped_at=160.0, focused=True),  # in focus, skipped: after the rest
        W(4, 1, 30.0, skipped_at=90.0),
        W(5, 1, 20.0, snoozed_until=250.0, focused=True),  # "not now" still counts in it
    ]
    order = placed(cards, now=200.0, focus=focus)
    assert [(p.card.card_id, p.reason) for p in order] == [
        (2, "in focus"),
        (3, "in focus, skipped"),
    ]
    # Once its time is up, every card is back, in the usual order.
    assert ids(queue_order(cards, now=300.0, focus=focus)) == [1, 5, 2, 4, 3]
