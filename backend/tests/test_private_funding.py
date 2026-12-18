"""Funding amounts and shared capacity without PostgreSQL."""

from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID

from jai.models.private_funding import FundingResolutionRecord
from jai.schemas.income_tax import BookAmount
from jai.schemas.private_funding import FundingSource, FundingTarget, PrivateFundingPreview
from jai.services.reporting.book_balance_sources import project_owner_contributions
from jai.services.reporting.private_funding import PairKey, _items, _subtotal
from jai.services.reporting.private_funding_sources import Evidence

VERSION = "a" * 64
DAY = date(2026, 6, 15)


def _source(key: int, amount: str) -> FundingSource:
    return FundingSource(
        expense_id=UUID(int=key), date=DAY, asset_id=None, trip_id=None,
        recurring_expense_id=None, amount=Decimal(amount), locked_base_gross=Decimal(amount),
        original_gross=Decimal(amount), currency="EUR", base_currency="EUR",
        exchange_rate=Decimal("1"), version=VERSION, reference=None,
    )


def _target(key: int, amount: str, *sources: FundingSource) -> Evidence:
    return Evidence(
        target=FundingTarget(
            kind="MANUAL", id=UUID(int=key), amount=Decimal(amount), year=2026, date=DAY,
            bank_entry_id=None, reference=None, version=VERSION,
        ),
        references={str(source.expense_id) for source in sources},
        years={2026},
    )


def _decision(
    source: FundingSource, evidence: Evidence, amount: str, day: int,
) -> tuple[PairKey, tuple[FundingResolutionRecord, Decimal | None]]:
    target = evidence.target
    return (source.expense_id, target.kind, target.id), (
        FundingResolutionRecord(
            version=1, action="already_recorded", reason="Synthetic", actor_id=UUID(int=10),
            changed_at=datetime(2026, 7, day, tzinfo=UTC),
            source_snapshot={"version": source.version},
            target_snapshot={"version": target.version, "overlap_code": "SHARED_EVIDENCE"},
        ),
        Decimal(amount),
    )


def test_dated_coverage_can_use_only_remaining_capacity_on_both_sources() -> None:
    first, second = _source(1, "100.125"), _source(2, "50.25")
    manual = _target(3, "120.125", first, second)
    other = _target(4, "80.75", first)
    claims = dict([_decision(first, manual, "75.125", 1)])
    first_item, second_item = _items([first, second], [manual, other], claims, set())
    assert first_item.covered_amount == Decimal("75.125")
    assert first_item.net_amount == Decimal("25.000")
    assert first_item.overlaps[1].maximum_coverage == Decimal("25.000")
    assert second_item.overlaps[0].maximum_coverage == Decimal("45.000")
    subtotal = _subtotal([first_item, second_item])
    assert subtotal.gross == Decimal("150.375") and subtotal.net == Decimal("75.250")


def test_read_rechecks_overallocated_coverage_and_prefers_newer_fact() -> None:
    first, second = _source(1, "100"), _source(2, "80")
    manual = _target(3, "100", first, second)
    other = _target(4, "100", first)
    claims = dict([
        _decision(first, manual, "85", 1),
        _decision(second, manual, "75", 2),
        _decision(first, other, "85", 3),
    ])
    first_item, second_item = _items([first, second], [manual, other], claims, set())
    assert first_item.overlaps[0].state == "stale"
    assert first_item.overlaps[0].maximum_coverage == Decimal("15")
    assert first_item.covered_amount == Decimal("85")
    assert first_item.net_amount == Decimal("15")
    assert second_item.covered_amount == Decimal("75")
    assert second_item.net_amount == Decimal("5")
    assert _subtotal([first_item, second_item]).unresolved_sources == 1

def test_owner_contributions_add_only_uncovered_amounts_to_existing_book_total() -> None:
    purchase = _source(1, "121")
    trip = _source(2, "25").model_copy(update={"trip_id": UUID(int=4)})
    recorded = _target(3, "121", purchase)
    before = BookAmount(
        native_amount=Decimal("121"), supplemental_amount=None, amount=Decimal("121"),
        status="calculated", explanation_key="incomeTax.balance.status.calculated",
        evidence=[], supplement=None, can_edit=True, can_mark_not_applicable=False,
    )

    def project(confirmed: bool, sources: list[FundingSource]) -> BookAmount:
        coverage = dict([_decision(purchase, recorded, "121", 1)]) if confirmed else {}
        first, second = _items(sources, [recorded], coverage, set())
        preview = PrivateFundingPreview(
            year=2026, closed=False, basis=VERSION, base_currency="EUR",
            bank_contributions=Decimal("0"), manual_contributions=Decimal("121"),
            purchases=_subtotal([first]), mileage=_subtotal([second]), items=[first, second],
        )
        return project_owner_contributions(before, preview)

    assert project(False, [purchase, trip]).amount is None
    assert project(True, [purchase, trip]).amount == Decimal("146")
    assert project(True, [purchase, trip]).evidence[1].source_id == str(trip.trip_id)
    missing = trip.model_copy(update={"amount": None})
    assert project(True, [purchase, missing]).amount is None
