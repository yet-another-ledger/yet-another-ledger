"""Request validation and presentation of the bank opening amount."""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from jai.models.bank import BankOpening, BankOpeningRevision
from jai.schemas.bank import BankOpeningConfirm, BankSourceCreate
from jai.services.bank import _opening_read


def test_bank_source_normalizes_the_iban_and_limits_currency() -> None:
    source = BankSourceCreate.model_validate(
        {"label": " Synthetic ", "iban": "nl69 test 0000 0000 01"}
    )
    assert source.label == "Synthetic"
    assert source.iban == "NL69TEST0000000001"
    for fields in (
        {"iban": "NL99TEST0000000001"},
        {"iban": "NL₆₉TEST0000000001"},
        {"currency": "USD"},
        {"label": "\x00"},
    ):
        with pytest.raises(ValidationError):
            BankSourceCreate.model_validate({**source.model_dump(), **fields})


@pytest.mark.parametrize(
    ("canonical", "alias"),
    [
        ("NL02TEST0000000043", "NL99TEST0000000043"),
        ("NL97TEST0000000079", "NL00TEST0000000079"),
        ("NL98TEST0000000061", "NL01TEST0000000061"),
    ],
)
def test_bank_source_requires_canonical_check_digits(canonical: str, alias: str) -> None:
    assert BankSourceCreate(label="Synthetic", iban=canonical).iban == canonical
    with pytest.raises(ValidationError, match="valid checksum"):
        BankSourceCreate(label="Synthetic", iban=alias)


@pytest.mark.parametrize(
    "fields",
    [
        {"balance": 0},
        {"balance": 1.25},
        {"balance": "0.001"},
        {"balance": "1e-100"},
        {"balance": "1000000000000000.00"},
        {"balance": "NaN"},
        {"balance": "Infinity"},
        {"expected_version": False},
        {"expected_version": -1},
        {"expected_version": 1},
        {"expected_version": 1, "reason": " "},
        {"expected_version": 1, "reason": "\x00"},
    ],
)
def test_opening_confirmation_rejects_invalid_fields(fields: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        BankOpeningConfirm.model_validate(
            {"expected_version": 0, "opening_date": "2026-01-01", "balance": "-13.01", **fields}
        )


@pytest.mark.parametrize(
    "opening_date",
    [
        0,
        0.0,
        "0",
        None,
        False,
        date(2026, 1, 1),
        datetime(2026, 1, 1, tzinfo=UTC),
        "2026-01-01T00:00:00",
        "2026-01-01T00:00:00Z",
        "2026-01-01T00:00:00.000+05:00",
        "2026-1-01",
        "2026-01-01\n",
        "２０２６-０１-０１",
        "2026-02-30",
        "0000-01-01",
    ],
)
def test_opening_confirmation_rejects_noncanonical_dates(opening_date: object) -> None:
    with pytest.raises(ValidationError) as exc:
        BankOpeningConfirm.model_validate(
            {"expected_version": 0, "opening_date": opening_date, "balance": "0.00"}
        )
    assert exc.value.errors()[0]["loc"] == ("opening_date",)


def test_opening_confirmation_parses_date_only_strings() -> None:
    opening = BankOpeningConfirm.model_validate(
        {"expected_version": 0, "opening_date": "2024-02-29", "balance": "0.00"}
    )
    assert opening.opening_date == date(2024, 2, 29)
    assert opening.model_dump(mode="json")["opening_date"] == "2024-02-29"
    date_schema = BankOpeningConfirm.model_json_schema()["properties"]["opening_date"]
    assert date_schema["type"] == "string"
    assert date_schema["format"] == "date"


def test_opening_confirmation_accepts_balances_as_decimal_strings() -> None:
    fields = {"expected_version": 0, "opening_date": "2026-01-01"}
    for amount in (
        "0.00",
        "-012.30",
        "+1e-2",
        "0.010000000000000000000000000000000000",
        "999999999999999.99",
        "-999999999999999.99",
    ):
        assert BankOpeningConfirm.model_validate({**fields, "balance": amount}).balance == Decimal(
            amount
        )
    balance_schema = BankOpeningConfirm.model_json_schema()["properties"]["balance"]
    assert balance_schema["type"] == "string"


def test_opening_read_preserves_the_signed_eur_value_and_uses_latest_revision() -> None:
    assert _opening_read(None, None) is None
    initial = BankOpening(
        opening_date=date(2026, 1, 1),
        balance=Decimal("0.000"),
        confirmed_at=datetime(2026, 1, 2, tzinfo=UTC),
    )
    initial_read = _opening_read(initial, None)
    assert initial_read is not None
    assert initial_read.version == 1
    assert initial_read.model_dump(mode="json")["balance"] == "0.00"
    revision = BankOpeningRevision(
        version=2,
        opening_date=date(2026, 1, 2),
        balance=Decimal("-12.340"),
        confirmed_at=datetime(2026, 1, 3, tzinfo=UTC),
    )
    revision_read = _opening_read(initial, revision)
    assert revision_read is not None
    assert revision_read.version == 2
    assert revision_read.opening_date == revision.opening_date
    assert revision_read.model_dump(mode="json")["balance"] == "-12.34"
