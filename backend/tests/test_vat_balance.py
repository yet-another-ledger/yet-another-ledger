"""Pure checks for signed VAT arithmetic and the boundaries of applied settlements."""

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest

from jai.schemas.income_tax import BookBalanceSheet, BookYearIdentity
from jai.schemas.vat_balance import (
    VatBalancePreviewCommand,
    VatBalanceSettlement,
    VatEvidence,
    VatOpeningItem,
    VatPeriod,
)
from jai.services.reporting.vat_balance import (
    _apply,
    _Effect,
    _effects,
    _Item,
    _key,
    _pair,
    _Projection,
    _resolve_opening_items,
)


@pytest.mark.parametrize("sign", [1, -1])
def test_carried_residual_excludes_pre_boundary_settlement_and_keeps_sign(sign: int) -> None:
    period = VatPeriod(tax_year=2026, quarter=4)
    previous_id, current_id = uuid4(), uuid4()
    source_id = uuid4()
    settlements = [
        VatBalanceSettlement(
            entry_id=id_, classification="VAT_PAYMENT" if sign > 0 else "VAT_REFUND",
            revision=1, source_id=source_id, source_currency="EUR", booking_on=day, period=period,
            amount=Decimal(-amount * sign), reference="Synthetic",
        )
        for id_, day, amount in (
            (previous_id, date(2026, 12, 31), 100),
            (current_id, date(2027, 1, 1), 26),
        )
    ]
    sheet = BookBalanceSheet.model_construct(
        book_year=BookYearIdentity(id=uuid4(), company_id=uuid4(), year=2027),
        opening_on=date(2027, 1, 1), currency="EUR",
    )
    projection = _Projection(
        sheet, date(2027, 2, 1), settlements, [], VatBalancePreviewCommand(
            expected_book_basis="book", expected_vat_basis="vat",
        ), [],
    )
    key = (2026, 4)
    items = {key: _Item(Decimal(26 * sign))}
    effects = _effects(projection, date(2027, 1, 1), "current", {}, [])
    assert [effect.entry_id for effect in effects] == [current_id]
    _apply(projection, items, effects[0], "current")
    assert items[key].running == 0 and items[key].banks == [current_id]


def test_atomic_offset_cannot_cross_zero_in_either_period() -> None:
    projection = _Projection(
        BookBalanceSheet.model_construct(), date(2026, 12, 31), [], [],
        VatBalancePreviewCommand(expected_book_basis="book", expected_vat_basis="vat"), [],
    )
    items = {(2026, 2): _Item(Decimal("-80.00")), (2026, 4): _Item(Decimal("126.40"))}
    assert _pair([item.running for item in items.values()]) == (Decimal("126.40"), Decimal(80))
    _apply(projection, items, _Effect(
        date(2026, 12, 31), (((2026, 4), Decimal(-81)), ((2026, 2), Decimal(81))),
        adjustment_reference="Offset",
    ), "cutoff")
    assert {issue.code for issue in projection.issues} == {"overpayment"}
    assert all(item.conflict and item.running == item.amount for item in items.values())


def test_automatic_opening_supports_all_400_prior_quarters() -> None:
    evidence = VatEvidence(reference="SYNTH", explanation="Frozen evidence")
    carried = {}
    for year in range(2000, 2100):
        for quarter in (1, 2, 3, 4):
            period = VatPeriod.model_validate({"tax_year": year, "quarter": quarter})
            carried[_key(period)] = VatOpeningItem(
                period=period, amount=Decimal("1"), evidence=evidence,
                consumed_bank_ids=[uuid4()],
            )
    command = VatBalancePreviewCommand.model_validate({
        "expected_book_basis": "book",
        "expected_vat_basis": "vat",
        "opening_items": [
            {
                "period": item.period,
                "amount": item.amount,
                "evidence": item.evidence,
                "use_prior_close_consumed": True,
            }
            for item in carried.values()
        ],
    })
    assert len(command.opening_items) == 400
    assert _resolve_opening_items(command, None, carried) == list(carried.values())
