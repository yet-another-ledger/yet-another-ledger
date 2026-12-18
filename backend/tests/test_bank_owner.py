"""Owner-capital amount validation and the opening-date boundary."""

from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import ValidationError

from jai.schemas.bank import BankOpeningRead
from jai.schemas.bank_owner import (
    BankEffect,
    BankEntryClassify,
    BankOwnerDirection,
    BankOwnerMovementInput,
)
from jai.services.bank_owner_history import bank_effect, owner_direction

_MANUAL = {
    "movement_date": "2026-02-14",
    "direction": "CONTRIBUTION",
    "explanation": "Bank owner test.",
}


@pytest.mark.parametrize("amount", ["0", "-120.00", "120.001", "1000000000000000", 120, "NaN"])
def test_owner_manual_amount_requires_positive_eur_decimal_text(amount: str | int) -> None:
    with pytest.raises(ValidationError):
        BankOwnerMovementInput.model_validate({**_MANUAL, "amount": amount})


def test_owner_manual_amount_remains_decimal() -> None:
    entry = BankOwnerMovementInput.model_validate({**_MANUAL, "amount": "120.01"})
    assert entry.amount == Decimal("120.01")
    assert entry.model_dump(mode="json")["amount"] == "120.01"


@pytest.mark.parametrize("version", [0, -1, "1", 1.0, True])
def test_distinct_manual_confirmation_requires_positive_integer_versions(version: object) -> None:
    with pytest.raises(ValidationError):
        BankEntryClassify.model_validate({
            "expected_version": 0,
            "classification": "OWNER_CONTRIBUTION",
            "reason": "Separate owner contribution.",
            "distinct_manual_versions": {str(uuid4()): version},
        })


@pytest.mark.parametrize("version", [0, -1, "1", 1.0, True])
def test_distinct_bank_confirmation_requires_positive_integer_versions(version: object) -> None:
    with pytest.raises(ValidationError):
        BankOwnerMovementInput.model_validate({
            **_MANUAL,
            "amount": "120.00",
            "distinct_bank_versions": {str(uuid4()): version},
        })


@pytest.mark.parametrize(
    ("amount", "expected"),
    [("120.01", "CONTRIBUTION"), ("-120.01", "DRAWING"), ("-0.00", None)],
)
def test_owner_direction_uses_the_signed_bank_amount(
    amount: str, expected: BankOwnerDirection | None,
) -> None:
    assert owner_direction(Decimal(amount)) == expected


@pytest.mark.parametrize(
    ("day", "expected"),
    [
        (date(2026, 2, 28), "PRE_OPENING"),
        (date(2026, 3, 1), "BOOKED"),
        (date(2026, 3, 2), "BOOKED"),
        (None, "UNKNOWN"),
    ],
)
def test_bank_activity_on_opening_date_is_on_the_opening_chain(
    day: date | None, expected: BankEffect,
) -> None:
    opening = BankOpeningRead(
        version=1,
        opening_date=date(2026, 3, 1),
        balance=Decimal("120.00"),
        confirmed_at=datetime(2026, 3, 4, tzinfo=UTC),
    )
    assert bank_effect(day, opening) == expected


@pytest.mark.parametrize("version", [0, -1, "1", 1.0, True])
def test_reimbursement_reference_requires_positive_integer_version(version: object) -> None:
    with pytest.raises(ValidationError):
        BankEntryClassify.model_validate({
            "expected_version": 0,
            "classification": "REIMBURSEMENT_RETURN",
            "reason": "Returned the excess.",
            "reimbursement": {"entry_id": str(uuid4()), "version": version},
        })
