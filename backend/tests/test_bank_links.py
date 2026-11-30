"""Unit checks for literal invoice matching and signed bank comparisons."""

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import ValidationError

from jai.schemas.bank_links import (
    BankBusinessLinkAllocation,
    BankBusinessLinkConfirm,
    BankBusinessLinkTarget,
)
from jai.services.bank_link_candidates import _match_sources
from jai.services.bank_links import BankBusinessLinkConflict, compare_amounts


@pytest.mark.parametrize(("text", "number", "matches"), [
    ("Payment for (inv-2026-041).", "INV-2026-041", True),
    ("Full invoice: 2026/041; thanks", "2026/041", True),
    ("Payment INV 2026/041, thanks", "INV 2026/041", True),
    ("INV-2026-0410", "INV-2026-041", False),
    ("INV-2026-041-extra", "INV-2026-041", False),
    ("INV-2026-041/extra", "INV-2026-041", False),
    ("INV-2026-041.2", "INV-2026-041", False),
    ("prefixINV-2026-041", "INV-2026-041", False),
    ("prefix--INV-2026-041", "INV-2026-041", False),
    ("prefix-INV-2026-0410; INV-2026-041.", "INV-2026-041", True),
    ("", "INV-2026-041", False),
    ("Payment", "", False),
])
def test_invoice_number_is_a_complete_literal_token(text: str, number: str, matches: bool) -> None:
    invoice_ids = {number: uuid4()} if number else {}
    assert bool(_match_sources({"DESCRIPTION": {text}}, invoice_ids)) is matches


def test_invoice_match_spans_do_not_cross_evidence_fields() -> None:
    short_id = uuid4()
    assert _match_sources({"DESCRIPTION": {"INV-041", "02"}}, {
        "INV-041": short_id, "INV-041 02": uuid4(),
    }) == {
        short_id: ["DESCRIPTION"],
    }


def _allocation(
    amount: str, portion: str | None = None, currency: str = "EUR",
) -> BankBusinessLinkAllocation:
    return BankBusinessLinkAllocation(
        target=BankBusinessLinkTarget(
            kind="PAYMENT" if Decimal(amount) > 0 else "REFUND",
            id=uuid4(),
            number=None,
            label=None,
            date=date(2026, 2, 1),
            amount=Decimal(amount),
            currency=currency,
            comparable_amount=Decimal(amount) if currency == "EUR" else None,
        ),
        allocated_amount=Decimal(portion) if portion is not None else None,
    )


def test_signed_business_difference_and_allocations() -> None:
    example = compare_amounts(Decimal("118"), [_allocation("120")], 0)
    assert example.business_amount == Decimal("120") and example.difference == Decimal("-2")
    payout = compare_amounts(Decimal("-118"), [_allocation("-120")], 0)
    assert payout.business_amount == Decimal("-120") and payout.difference == Decimal("2")
    group = compare_amounts(Decimal("115"), [_allocation("140", "120"), _allocation("-2")], 0)
    assert group.business_amount == Decimal("118") and group.difference == Decimal("-3")
    foreign = compare_amounts(Decimal("118"), [_allocation("120", currency="USD")], 0)
    assert foreign.business_amount is None and foreign.difference is None


def test_invalid_allocation_and_net_direction_are_rejected() -> None:
    with pytest.raises(BankBusinessLinkConflict) as error:
        compare_amounts(Decimal("118"), [_allocation("120", "121")], 0)
    assert error.value.detail.code == "BANK_BUSINESS_LINK_INVALID_ALLOCATION"
    with pytest.raises(BankBusinessLinkConflict) as error:
        compare_amounts(Decimal("118"), [_allocation("-120")], 4)
    assert error.value.detail.code == "BANK_BUSINESS_LINK_DIRECTION_MISMATCH"
    assert error.value.detail.current_version == 4


@pytest.mark.parametrize("portion", [120, "0", "-3", "0.123", "NaN"])
def test_allocation_requires_a_positive_exact_cent_string(portion: object) -> None:
    with pytest.raises(ValidationError):
        BankBusinessLinkConfirm.model_validate({
            "expected_version": 0,
            "reason": "Settle first part",
            "targets": [{"kind": "INVOICE", "id": uuid4(), "allocated_amount": portion}],
        })
