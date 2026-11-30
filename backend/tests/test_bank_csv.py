"""Pure CSV interpretation and Decimal running-balance checks."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import UUID

import pytest
from pydantic import ValidationError

from jai.schemas.bank_import import BankCsvMapping, BankCsvPreviewRequest, BankStatementGroupRead
from jai.services import bank_csv

_IMPORT_ID = UUID("3ef0399e-1795-4ff9-8e52-1d53c2115f23")
_SOURCE_ID = UUID("722ef907-3883-44fd-9b9e-75181d2b010a")


def _parse(content: bytes, mapping: dict[str, object]) -> BankStatementGroupRead:
    body = BankCsvPreviewRequest.model_validate(
        {
            "expected_review_version": 4,
            "mapping": mapping,
            "source_id": _SOURCE_ID,
            "coverage_start": "2026-04-01",
            "coverage_end": "2026-04-30",
        }
    )
    return bank_csv.review_group(bank_csv.extract(content, _IMPORT_ID, body, None))


@pytest.mark.parametrize("delimiter", [",", ";", "\t", "|"])
def test_exact_money_and_independent_dates_on_supported_delimiters(delimiter: str) -> None:
    headers = (
        "Booked",
        "Transaction",
        "Value",
        "Gross",
        "Ccy",
        "Before",
        "After",
        "Desc",
        "Ref",
        "DbCr",
    )
    cells = (
        "2026-04-01",
        "2026-03-31",
        "2026-04-02",
        "0.01",
        "EUR",
        "900719925474099.02",
        "900719925474099.01",
        "Exact cent",
        "",
        "D",
    )
    data = (delimiter.join(headers) + "\r\n" + delimiter.join(cells) + "\r\n").encode()
    mapping = {
        "columns": {
            "booking_date": "Booked",
            "transaction_date": "Transaction",
            "value_date": "Value",
            "amount": "Gross",
            "currency": "Ccy",
            "balance_before": "Before",
            "balance_after": "After",
            "description": "Desc",
            "reference": "Ref",
            "direction": "DbCr",
        },
        "delimiter": delimiter,
        "amount_mode": "DIRECTION",
        "credit_values": ["C"],
        "debit_values": ["D"],
        "row_order": "DESCENDING",
    }
    group = _parse(data, mapping)
    assert group.diagnostics == []
    assert group.csv is not None and group.csv.resolved_order == "DESCENDING"
    assert group.csv.balance_check == "MATCHED"
    assert group.opening_balance == Decimal("900719925474099.02")
    assert group.closing_balance == Decimal("900719925474099.01")
    (candidate,) = group.candidates
    assert candidate.amount == Decimal("-0.01")
    assert (candidate.transaction_date, candidate.booking_date, candidate.value_date) == (
        date(2026, 3, 31),
        date(2026, 4, 1),
        date(2026, 4, 2),
    )
    assert candidate.reference is None and candidate.description == "Exact cent"
    assert candidate.csv is not None and candidate.csv.fields["Gross"] == "0.01"
    assert group == _parse(data, mapping)


def test_after_only_balance_chain_is_checked_and_line_anchors_follow_quoted_newlines() -> None:
    data = (
        b"\xef\xbb\xbfdate,amount,ccy,after,note\r\n"
        b'2026-04-02,5.00,EUR,25.00,"first\r\nmultiline"\r\n'
        b"\r\n"
        b"2026-04-03,-2.00,EUR,21.00,second\r\n"
    )
    group = _parse(
        data,
        {
            "columns": {
                "booking_date": "date",
                "amount": "amount",
                "currency": "ccy",
                "balance_after": "after",
                "description": "note",
            },
            "row_order": "ASCENDING",
        },
    )
    assert [row.source_location.row for row in group.candidates] == [2, 5]
    assert group.candidates[0].description == "first\r\nmultiline"
    assert group.opening_balance == Decimal("20.00")
    assert group.closing_balance == Decimal("21.00")
    issues = bank_csv.confirmation_issues(group)
    assert [i.code for i in issues] == ["BANK_CSV_BALANCE_CHAIN", "BANK_CSV_STATEMENT_BALANCE"]
    assert issues[0].location is not None and issues[0].location.row == 5


@pytest.mark.parametrize("before_only", [True, False])
def test_sparse_running_balances_use_known_amounts_and_identify_unknown_segments(
    before_only: bool,
) -> None:
    balance = "balance_before" if before_only else "balance_after"
    first, last = ("100.00", "103.00") if before_only else ("101.00", "104.00")
    data = (
        f"date,amount,ccy,{balance},note\n"
        f"2026-04-01,1.00,EUR,{first},first\n"
        '2026-04-02,2.00,EUR,,"notes\non two lines"\n'
        "\n"
        f"2026-04-03,1.00,EUR,{last},last\n"
    ).encode()
    mapping = {
        "columns": {
            "booking_date": "date",
            "amount": "amount",
            "currency": "ccy",
            balance: balance,
        }
    }
    group = _parse(data, mapping)
    assert group.diagnostics == []
    assert group.csv is not None and group.csv.balance_check == "MATCHED"
    assert [row.source_location.row for row in group.candidates] == [2, 3, 6]

    rows = list(group.candidates)
    rows[1] = rows[1].model_copy(update={"amount": None})
    unverified = bank_csv.review_group(group.model_copy(update={"candidates": rows}))
    assert unverified.csv is not None and unverified.csv.balance_check == "UNVERIFIED"
    (diagnostic,) = unverified.diagnostics
    assert diagnostic.code == "BANK_CSV_BALANCE_UNVERIFIED"
    assert diagnostic.location is not None and diagnostic.location.row == 3

    rows[1] = rows[1].model_copy(update={"amount": Decimal("2.01")})
    broken = bank_csv.review_group(group.model_copy(update={"candidates": rows}))
    assert broken.csv is not None and broken.csv.balance_check == "MISMATCH"
    assert broken.diagnostics[0].code == "BANK_CSV_BALANCE_CHAIN"
    assert broken.diagnostics[0].location is not None and broken.diagnostics[0].location.row == 6


@pytest.mark.parametrize(
    "file_case",
    [
        b"duplicate,amount,duplicate,currency\n",
        b"\xff,amount,currency\n",
        b'"unclosed,amount,currency\n',
    ],
)
def test_malformed_header_has_source_diagnostic(file_case: bytes) -> None:
    _, _, _, issues = bank_csv.inspect_header(file_case, ",")
    assert len(issues) == 1
    assert issues[0].severity == "BLOCKING"
    assert issues[0].location is not None and issues[0].location.row == 1


def test_only_value_date_does_not_establish_booking_or_coverage() -> None:
    data = b"value_date,amount,ccy\n2026-04-03,10.0,EUR\n"
    delimiter, headers, examples, issues = bank_csv.inspect_header(data, None, sample_rows=3)
    assert issues == []
    suggestion = bank_csv.suggest_mapping(delimiter, headers, examples)
    assert suggestion is not None
    assert suggestion.columns.booking_date is None
    group = _parse(data, suggestion.model_dump())
    assert group.candidates[0].booking_date is None
    assert group.candidates[0].value_date == date(2026, 4, 3)
    assert {issue.code for issue in group.diagnostics} == {
        "BANK_CSV_BOOKING_DATE_REQUIRED",
        "BANK_CSV_BOUNDARY_REQUIRED",
    }
    assert bank_csv.confirmation_issues(group) == []


def test_inferred_opening_stays_within_supported_eur_range() -> None:
    data = b"date,amount,ccy,after\n2026-04-01,-0.01,EUR,999999999999999.99\n"
    group = _parse(
        data,
        {
            "columns": {
                "booking_date": "date",
                "amount": "amount",
                "currency": "ccy",
                "balance_after": "after",
            }
        },
    )
    assert group.opening_balance == Decimal("1000000000000000.00")
    assert [i.code for i in bank_csv.confirmation_issues(group)] == ["BANK_CSV_BOUNDARY_RANGE"]


@pytest.mark.parametrize(
    "bad_label",
    [
        "COUNTERPARTY_IBAN",
        "Counter Party Account",
        "tegenrekening",
        "Payee IBAN",
    ],
)
def test_counterparty_column_cannot_be_used_as_statement_account(bad_label: str) -> None:
    with pytest.raises(ValidationError, match="Select a statement account column"):
        BankCsvMapping.model_validate(
            {
                "columns": {
                    "booking_date": "Booked",
                    "amount": "Gross",
                    "currency": "Ccy",
                    "account_identifier": bad_label,
                }
            }
        )
