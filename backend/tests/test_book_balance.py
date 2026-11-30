"""Database-free checks for the annual book balance and owner reconciliation."""

from decimal import Decimal

import pytest

from jai.schemas.income_tax import (
    BookAmount,
    BookBalanceRow,
    BookBalanceTotals,
    BookEquityCheck,
    BookRowId,
    IncomeTaxProfitLoss,
    IncomeTaxWorksheet,
)
from jai.services.reporting.book_balance import _ROWS, _compute_equity, _totals


def _amount(value: str | None) -> BookAmount:
    amount = Decimal(value) if value is not None else None
    return BookAmount(
        native_amount=amount,
        supplemental_amount=None,
        amount=amount,
        status="unknown" if amount is None else "calculated",
        explanation_key="",
        evidence=[],
        supplement=None,
        can_edit=True,
        can_mark_not_applicable=False,
    )


def _row(
    row_id: BookRowId,
    opening: str | None = None,
    closing: str | None = None,
    *,
    period: str | None = None,
) -> BookBalanceRow:
    section = _ROWS[row_id]
    flow = section == "owner_movements"
    return BookBalanceRow(
        id=row_id,
        section=section,
        explanation_key="",
        opening=None if flow else _amount(opening),
        closing=None if flow else _amount(closing),
        period=_amount(period) if flow else None,
    )


def test_totals_count_reserves_once_and_preserve_cent_differences() -> None:
    rows = [
        _row("bank", "99999999999999.90", "99999999999999.90"),
        _row("cash", "0.20", "0.19"),
        _row("capital", "99999999999999.90", "99999999999999.90"),
        _row("reserves", "0.10", "0.10"),
        _row("trade_creditors", "0.09", "0.09"),
        _row("owner_contributions", period="100.00"),
    ]

    assert _totals(rows, "opening") == BookBalanceTotals(
        assets=Decimal("100000000000000.10"),
        equity=Decimal("100000000000000.00"),
        liabilities=Decimal("0.09"),
        liabilities_and_equity=Decimal("100000000000000.09"),
        difference=Decimal("0.01"),
    )
    assert _totals(rows, "closing") == BookBalanceTotals(
        assets=Decimal("100000000000000.09"),
        equity=Decimal("100000000000000.00"),
        liabilities=Decimal("0.09"),
        liabilities_and_equity=Decimal("100000000000000.09"),
        difference=Decimal("0.00"),
    )


@pytest.mark.parametrize("unknown", ["assets", "equity", "liabilities"])
def test_unknown_balances_propagate_only_to_their_side_and_difference(unknown: str) -> None:
    rows = [
        _row("bank", None if unknown == "assets" else "20.00", "23.00"),
        _row("capital", "15.00", "15.00"),
        _row("reserves", None if unknown == "equity" else "2.00", "2.00"),
        _row("trade_creditors", None if unknown == "liabilities" else "3.00", "9.00"),
    ]

    assert _totals(rows, "opening") == BookBalanceTotals(
        assets=None if unknown == "assets" else Decimal("20.00"),
        equity=None if unknown == "equity" else Decimal("17.00"),
        liabilities=None if unknown == "liabilities" else Decimal("3.00"),
        liabilities_and_equity=Decimal("20.00") if unknown == "assets" else None,
        difference=None,
    )
    assert _totals(rows, "closing").difference == Decimal("-3.00")


def _worksheet(period_result: Decimal | None) -> IncomeTaxWorksheet:
    native_profit = Decimal("87.56")
    supplemental_profit = period_result - native_profit if period_result is not None else None
    return IncomeTaxWorksheet(
        country_code="NL",
        year=2026,
        availability="supported",
        availability_key="",
        available_years=[2026],
        edition=None,
        accounting_basis="supported",
        currency="EUR",
        basis_status="provisional",
        basis_version=None,
        allocation_version=None,
        profit_loss=IncomeTaxProfitLoss(
            revenue=Decimal("240.00"),
            expenses=Decimal("152.44"),
            profit=native_profit,
            unassigned_revenue=Decimal("0.00"),
            unassigned_expenses=Decimal("0.00"),
            fixed_asset_depreciation=Decimal("120.00"),
            fixed_asset_depreciation_provisional=True,
            supplemental_revenue=supplemental_profit,
            supplemental_expenses=None,
            supplemental_profit_delta=supplemental_profit,
            period_result=period_result,
        ),
        rows=[],
        sources=[],
        unassigned_source_ids=[],
    )


@pytest.mark.parametrize(
    ("closing_capital", "contributions", "drawings"),
    [("1768.19", "100.20", "20.20"), ("1608.19", "20.20", "100.20")],
    ids=["net-contribution", "net-drawing"],
)
def test_equity_applies_owner_flow_signs_and_uses_adjusted_period_profit(
    closing_capital: str, contributions: str, drawings: str,
) -> None:
    rows = [
        _row("capital", "1600.06", closing_capital),
        _row("owner_contributions", period=contributions),
        _row("owner_drawings", period=drawings),
    ]

    assert _compute_equity(
        _worksheet(Decimal("88.14")), "EUR", rows,
        _totals(rows, "opening"), _totals(rows, "closing"),
    ) == BookEquityCheck(
        opening_equity=Decimal("1600.06"),
        closing_equity=Decimal(closing_capital),
        owner_contributions=Decimal(contributions),
        owner_drawings=Decimal(drawings),
        equity_result=Decimal("88.13"),
        native_profit=Decimal("87.56"),
        supplemental_profit_delta=Decimal("0.58"),
        book_profit=Decimal("88.14"),
        difference=Decimal("-0.01"),
        provisional=True,
    )


@pytest.mark.parametrize("unknown", ["opening", "closing", "contributions", "drawings"])
def test_equity_and_difference_require_all_book_inputs(unknown: str) -> None:
    rows = [
        _row(
            "capital", None if unknown == "opening" else "0.00",
            None if unknown == "closing" else "87.56",
        ),
        _row("owner_contributions", period=None if unknown == "contributions" else "0.00"),
        _row("owner_drawings", period=None if unknown == "drawings" else "0.00"),
    ]

    check = _compute_equity(
        _worksheet(None), "EUR", rows, _totals(rows, "opening"), _totals(rows, "closing"),
    )
    assert check.equity_result is None and check.difference is None
    assert check.native_profit == check.book_profit == Decimal("87.56")


@pytest.mark.parametrize(
    ("period_result", "book_profit", "difference"),
    [
        (None, Decimal("87.56"), Decimal("0.00")),
        (Decimal("0.00"), Decimal("0.00"), Decimal("87.56")),
    ],
    ids=["native-fallback", "explicit-zero"],
)
def test_equity_uses_a_present_period_result_even_when_zero(
    period_result: Decimal | None, book_profit: Decimal, difference: Decimal,
) -> None:
    rows = [
        _row("capital", "0.00", "87.56"),
        _row("owner_contributions", period="0.00"),
        _row("owner_drawings", period="0.00"),
    ]

    check = _compute_equity(
        _worksheet(period_result), "EUR", rows, _totals(rows, "opening"), _totals(rows, "closing"),
    )
    assert check.equity_result == Decimal("87.56")
    assert check.book_profit == book_profit
    assert check.difference == difference
