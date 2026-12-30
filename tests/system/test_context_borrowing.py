"""Budget reallocation must preserve capacity, usage and guaranteed tokens."""

from __future__ import annotations

import pytest

from penguin.system.context_window import ContextWindowManager
from penguin.system.state import MessageCategory

_CONTEXT = MessageCategory.CONTEXT
_DIALOG = MessageCategory.DIALOG


@pytest.fixture
def window() -> ContextWindowManager:
    return ContextWindowManager(config_obj={}, token_counter=len)


@pytest.mark.parametrize("amount", [-2, 0, 0.5, True, False, None, "2"])
def test_invalid_transfer_preserves_all_budgets(
    window: ContextWindowManager, amount: object
) -> None:
    before = window.get_allocation_report()
    assert not window.borrow_tokens(_DIALOG, _CONTEXT, amount)
    assert window.get_allocation_report() == before


def test_self_transfer_has_no_effect(window: ContextWindowManager) -> None:
    before = window.get_allocation_report()
    assert not window.borrow_tokens(_DIALOG, _DIALOG, 1)
    assert window.get_allocation_report() == before


@pytest.mark.parametrize("usage", [0, 6, 13])
def test_donor_keeps_minimum_and_usage(
    window: ContextWindowManager, usage: int
) -> None:
    donor = window.get_budget(_DIALOG)
    donor.min_tokens = 6
    donor.current_tokens = usage
    recipient = window.get_budget(_CONTEXT)
    total = donor.max_category_tokens + recipient.max_category_tokens
    amount = donor.max_category_tokens - max(donor.min_tokens, usage)
    assert amount > 0
    before = window.get_allocation_report()
    assert not window.borrow_tokens(_DIALOG, _CONTEXT, amount + 1)
    assert window.get_allocation_report() == before
    assert window.borrow_tokens(_DIALOG, _CONTEXT, amount)
    assert donor.max_category_tokens == max(6, usage)
    assert donor.current_tokens == usage
    assert total == donor.max_category_tokens + recipient.max_category_tokens
    report = window.get_allocation_report()["categories"]["CONTEXT"]
    assert report["max_context_window_tokens"] == recipient.max_category_tokens
    assert not window.borrow_tokens(_DIALOG, _CONTEXT, 1)


@pytest.mark.parametrize(
    ("excess", "free", "transfer"),
    [(0, 4, 0), (1, 1, 0), (50, 0, 0), (50, 120, 50), (90, 101, 50)],
)
def test_automatic_borrowing_caps_half_of_lendable_tokens(
    window: ContextWindowManager, excess: int, free: int, transfer: int
) -> None:
    donor = window.get_budget(_DIALOG)
    recipient = window.get_budget(_CONTEXT)
    donor_before, recipient_before = (
        donor.max_category_tokens,
        recipient.max_category_tokens,
    )
    donor.min_tokens = donor_before - free
    recipient.current_tokens = recipient_before + excess
    movements = window.auto_rebalance_budgets()
    assert movements == ({"DIALOG -> CONTEXT": transfer} if transfer else {})
    assert donor.max_category_tokens == donor_before - transfer
    assert recipient.max_category_tokens == recipient_before + transfer
