"""Reconcile signed VAT amounts on a single read snapshot."""

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Literal, cast
from uuid import UUID, uuid5

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from jai.db import set_rls_company
from jai.models._enums import SettingLevel
from jai.models.company import Company
from jai.schemas.income_tax import BookAmount, BookBalanceSheet
from jai.schemas.report import VatReturnReport
from jai.schemas.setting import SETTING_KEY_VAT_RATE_TIERS, VatRateTiers
from jai.schemas.vat_balance import (
    IssueCode,
    Quarter,
    VatAdjustment,
    VatBalanceCell,
    VatBalanceConflictDetail,
    VatBalanceIssue,
    VatBalanceItem,
    VatBalancePreview,
    VatBalancePreviewCommand,
    VatBalanceQuarter,
    VatBalanceSavedBasis,
    VatBalanceSettlement,
    VatBalanceView,
    VatCell,
    VatOpeningItem,
    VatOpeningItemInput,
    VatPeriod,
    VatQuarterAmount,
    VatQuarterInput,
)
from jai.services.bank import read_sources
from jai.services.bank_evidence_text import display_text
from jai.services.bank_owner_history import entry_facts, read_vat_classified_entries
from jai.services.reporting import book_balance, book_close
from jai.services.reporting.book_balance_sources import ZERO, money, reference_key
from jai.services.reporting.book_close_snapshot import read_active_closes
from jai.services.reporting.btw import compute_vat_return
from jai.services.reporting.private_funding_sources import digest
from jai.services.settings import get_setting

type PeriodKey = tuple[int, Quarter]
type View = Literal["cutoff", "current"]
CELLS: tuple[VatCell, VatCell] = ("vat_payable", "vat_receivable")
QUARTERS: tuple[Quarter, ...] = (1, 2, 3, 4)
# IncomeTaxEntryAmount supports up to 15 integer digits and two fractional digits.
MAX_ENTRY_AMOUNT = Decimal("999999999999999.99")


class StaleVatBalance(Exception):
    def __init__(self, detail: VatBalanceConflictDetail) -> None:
        self.detail = detail


def _key(period: VatPeriod) -> PeriodKey:
    return period.tax_year, period.quarter


def _start(period: PeriodKey) -> date:
    return date(period[0], (period[1] - 1) * 3 + 1, 1)


def _rows(sheet: BookBalanceSheet) -> dict[str, tuple[BookAmount, BookAmount]]:
    return {
        row.id: (row.opening, row.closing) for row in sheet.rows
        if row.opening is not None and row.closing is not None
    }


def _pair(amounts: list[Decimal]) -> tuple[Decimal, Decimal]:
    return (
        sum((amount for amount in amounts if amount > 0), ZERO),
        -sum((amount for amount in amounts if amount < 0), ZERO) or ZERO,
    )


@dataclass
class _Projection:
    sheet: BookBalanceSheet
    today: date
    settlements: list[VatBalanceSettlement]
    reports: list[VatReturnReport]
    command: VatBalancePreviewCommand
    opening_items: list[VatOpeningItem]
    close_version: int | None = None
    carried: dict[PeriodKey, VatOpeningItem] = field(default_factory=dict)
    filing_adjustments: list[VatAdjustment] = field(default_factory=list)
    issues: list[VatBalanceIssue] = field(default_factory=list)

    @property
    def year(self) -> int:
        return self.sheet.book_year.year

    def issue(
        self, code: IssueCode, *, blocking: bool = True, period: VatPeriod | None = None,
        entry_id: UUID | None = None, adjustment_reference: str | None = None,
        cell: VatCell | None = None, views: tuple[View, ...] = ("cutoff", "current"),
    ) -> None:
        self.issues.append(VatBalanceIssue(
            code=code, blocking=blocking, period=period, entry_id=entry_id,
            adjustment_reference=adjustment_reference, cell=cell, views=list(views),
        ))


def _quarters(projection: _Projection) -> list[VatBalanceQuarter]:
    decisions: dict[Quarter, VatQuarterInput] = {}
    for supplied in projection.command.quarters:
        if supplied.quarter in decisions:
            projection.issue("duplicate_quarter", period=VatPeriod(
                tax_year=projection.year, quarter=supplied.quarter,
            ))
        else:
            decisions[supplied.quarter] = supplied
    quarters = []
    for quarter, report in zip(QUARTERS, projection.reports, strict=True):
        period = VatPeriod(tax_year=projection.year, quarter=quarter)
        views: tuple[View, ...] = ("cutoff", "current")
        if _start(_key(period)) > projection.today:
            views = ("cutoff",)
        decision = decisions.get(quarter)
        calculated = report.totals.net_payable_or_refundable.vat
        difference = None
        filing_difference = None
        if decision is None:
            projection.issue("unknown_quarter", period=period, views=views)
        else:
            amount = decision.amount if isinstance(decision, VatQuarterAmount) else ZERO
            difference = amount - calculated
            if difference:
                projection.issue(
                    "calculation_difference", blocking=not decision.difference_evidence,
                    period=period, views=views,
                )
            if isinstance(decision, VatQuarterAmount):
                if decision.filed_amount is not None:
                    filing_difference = decision.filed_amount - amount
                elif decision.kind == "filed":
                    filing_difference = ZERO
                if filing_difference:
                    projection.issue(
                        "filing_difference", blocking=not decision.difference_evidence,
                        period=period, views=views,
                    )
                    if decision.filed_on is None or decision.filed_on < _start(_key(period)):
                        projection.issue("filing_date_required", period=period, views=("current",))
        private_use = report.boxes.box_1d
        if report.warnings or report.correction_warnings:
            projection.issue("calculator_warning", blocking=False, period=period, views=views)
        if not private_use.is_complete:
            projection.issue(
                "incomplete_1d", blocking=not (decision and decision.difference_evidence),
                period=period, views=views,
            )
        quarters.append(VatBalanceQuarter(
            quarter=quarter, calculated=calculated,
            private_use=private_use.vat, private_use_complete=private_use.is_complete,
            private_use_missing_inputs=private_use.missing_inputs,
            calculation_basis=digest(report.model_dump_json()), calculation_difference=difference,
            filing_difference=filing_difference, decision=decision, warnings=report.warnings,
        ))
    return quarters


def _adjustment_periods(adjustment: VatAdjustment) -> list[VatPeriod]:
    return [adjustment.period, adjustment.offset_period] if adjustment.offset_period else [
        adjustment.period,
    ]


def _resolve_opening_items(
    command: VatBalancePreviewCommand | None,
    saved: VatBalanceSavedBasis | None,
    carried: dict[PeriodKey, VatOpeningItem],
) -> list[VatOpeningItem]:
    items: list[VatOpeningItem] = []
    supplied_items = command.opening_items if command else saved.opening_items if saved else []
    for item in supplied_items:
        frozen = carried.get(_key(item.period))
        use_frozen = not isinstance(item, VatOpeningItemInput) or item.use_prior_close_consumed
        consumed = frozen if frozen is not None and use_frozen else item
        items.append(VatOpeningItem(
            period=item.period, evidence=item.evidence,
            amount=frozen.amount if frozen is not None and command is None else item.amount,
            consumed_bank_ids=consumed.consumed_bank_ids,
            consumed_adjustment_references=consumed.consumed_adjustment_references,
        ))
    supplied = {_key(item.period) for item in items}
    items.extend(
        item for period, item in carried.items()
        if not supplied or (period not in supplied and item.amount == ZERO)
    )
    return items


def _opening(
    projection: _Projection,
    adjustments: list[VatAdjustment],
    rows: dict[str, tuple[BookAmount, BookAmount]],
) -> dict[PeriodKey, VatOpeningItem]:
    opening = {}
    seen: set[PeriodKey] = set()
    previous_cutoff = projection.sheet.opening_on - timedelta(days=1)
    for supplied in projection.command.opening_items:
        if supplied.use_prior_close_consumed and _key(supplied.period) not in projection.carried:
            projection.issue("invalid_carry_source", period=supplied.period)
    for item in projection.opening_items:
        period = _key(item.period)
        if period in seen:
            projection.issue("duplicate_opening", period=item.period)
            continue
        seen.add(period)
        if item.period.tax_year >= projection.year:
            projection.issue("invalid_carry", period=item.period)
            continue
        opening[period] = item
        expected_bank = {
            row.entry_id for row in projection.settlements
            if row.period == item.period and row.booking_on is not None
            and row.booking_on <= previous_cutoff
        }
        expected_adjustments = {
            reference_key(adj.evidence.reference) for adj in adjustments
            if item.period in _adjustment_periods(adj) and adj.effective_on <= previous_cutoff
        }
        bank_ids = set(item.consumed_bank_ids)
        consumed_adjustments = set(map(reference_key, item.consumed_adjustment_references))
        carried = projection.carried.get(period)
        if carried:
            expected_bank = set(carried.consumed_bank_ids)
            expected_adjustments = set(map(reference_key, carried.consumed_adjustment_references))
            if item.amount != carried.amount:
                projection.issue("invalid_carry", period=item.period)
        if (bank_ids != expected_bank or len(bank_ids) != len(item.consumed_bank_ids)
                or consumed_adjustments != expected_adjustments
                or len(consumed_adjustments) != len(item.consumed_adjustment_references)):
            projection.issue("consumed_mismatch", period=item.period)
    for period, item in projection.carried.items():
        if period not in opening:
            projection.issue("invalid_carry", period=item.period)
    if projection.carried:
        for period, item in opening.items():
            if period not in projection.carried:
                projection.issue("invalid_carry", period=item.period)
    totals = _pair([item.amount for item in opening.values()])
    for cell, total in zip(CELLS, totals, strict=True):
        book_opening = rows[cell][0]
        amount = ZERO if book_opening.status == "not_applicable" else book_opening.amount
        if amount is None:
            projection.issue("unknown_opening", cell=cell)
        elif amount != total:
            projection.issue("opening_mismatch", cell=cell)
    return opening


def _read_adjustments(
    projection: _Projection, through: date, view: View, *,
    additional: tuple[VatAdjustment, ...] = (),
) -> list[VatAdjustment]:
    adjustments: list[VatAdjustment] = []
    seen: set[str] = set()
    inputs = [*projection.command.adjustments, *projection.filing_adjustments, *additional]
    applicable = (adj for adj in inputs if adj.effective_on <= through)
    for adjustment in sorted(applicable, key=lambda adj: adj.effective_on):
        ref = adjustment.evidence.reference
        key = reference_key(ref)
        periods = _adjustment_periods(adjustment)
        if key in seen:
            projection.issue("duplicate_adjustment", adjustment_reference=ref, views=(view,))
        elif (not adjustment.amount or len(set(map(_key, periods))) != len(periods)
              or any(_start(_key(period)) > adjustment.effective_on for period in periods)):
            projection.issue("invalid_adjustment", adjustment_reference=ref, views=(view,))
        else:
            adjustments.append(adjustment)
        seen.add(key)
    return adjustments


def _successor_effects(
    projection: _Projection, later: list[VatAdjustment], periods: set[PeriodKey],
    submitted: list[VatAdjustment],
) -> tuple[tuple[VatAdjustment, ...], bool]:
    existing = {
        reference_key(adj.evidence.reference): adj
        for adj in [*projection.command.adjustments, *projection.filing_adjustments]
    }
    submitted_refs = {reference_key(adj.evidence.reference) for adj in submitted}
    effects = []
    conflicts = False
    for adj in later:
        ref = reference_key(adj.evidence.reference)
        if (previous := existing.get(ref)) is not None:
            facts = {"period", "offset_period", "effective_on", "amount"}
            identical = previous.model_dump(include=facts) == adj.model_dump(include=facts)
            if not identical or ref in submitted_refs:
                projection.issue(
                    "duplicate_adjustment", adjustment_reference=adj.evidence.reference,
                    views=("current",),
                )
                conflicts |= ref in submitted_refs
            continue
        existing[ref] = adj
        # A later offset can pair this obligation with a period that belongs only
        # to the successor view. Keep the signed leg for the original period.
        offset_period = adj.offset_period
        if offset_period is not None:
            if _key(adj.period) not in periods:
                adj = adj.model_copy(update={
                    "period": offset_period, "offset_period": None, "amount": -adj.amount,
                })
            elif _key(offset_period) not in periods:
                adj = adj.model_copy(update={"offset_period": None})
        effects.append(adj)
    return tuple(effects), conflicts


@dataclass
class _Item:
    amount: Decimal
    opening: VatOpeningItem | None = None
    running: Decimal = field(init=False)
    banks: list[UUID] = field(default_factory=list)
    adjustments: list[str] = field(default_factory=list)
    conflict: bool = False

    def __post_init__(self) -> None:
        self.running = self.amount


@dataclass(frozen=True)
class _Effect:
    on: date
    legs: tuple[tuple[PeriodKey, Decimal], ...]
    entry_id: UUID | None = None
    adjustment_reference: str | None = None
    filing_variance: bool = False


def _effects(
    projection: _Projection, through: date, view: View, opening: dict[PeriodKey, VatOpeningItem],
    adjustments: list[VatAdjustment],
) -> list[_Effect]:
    effects: list[_Effect] = []
    prior_day = projection.sheet.opening_on - timedelta(days=1)
    for row in projection.settlements:
        on, period = row.booking_on, row.period
        if on is not None and on > through:
            continue
        if period is None:
            if on is None or on.year == projection.year:
                projection.issue("missing_period", entry_id=row.entry_id, views=(view,))
            continue
        if on is None:
            projection.issue("missing_booking", period=period, entry_id=row.entry_id, views=(view,))
            continue
        carried = opening.get(_key(period))
        if (on <= prior_day and period.tax_year < projection.year
                or carried and row.entry_id in carried.consumed_bank_ids):
            continue
        if row.source_currency != projection.sheet.currency:
            projection.issue(
                "currency_mismatch", period=period, entry_id=row.entry_id, views=(view,),
            )
            continue
        if ((row.classification == "VAT_PAYMENT" and row.amount >= 0)
                or (row.classification == "VAT_REFUND" and row.amount <= 0)):
            projection.issue(
                "direction_conflict", period=period, entry_id=row.entry_id, views=(view,),
            )
            continue
        effects.append(_Effect(on, ((_key(period), row.amount),), entry_id=row.entry_id))
    for adj in adjustments:
        if adj.effective_on > through:
            continue
        periods = _adjustment_periods(adj)
        if adj.effective_on > prior_day and any(
            (carried := opening.get(_key(period))) is not None
            and reference_key(adj.evidence.reference) in map(
                reference_key, carried.consumed_adjustment_references,
            )
            for period in periods
        ):
            projection.issue(
                "duplicate_adjustment", adjustment_reference=adj.evidence.reference,
                views=(view,),
            )
            continue
        consumed = tuple(
            _key(period) in opening and adj.effective_on <= prior_day for period in periods
        )
        if all(consumed):
            continue
        if any(consumed):
            projection.issue(
                "invalid_adjustment", adjustment_reference=adj.evidence.reference, views=(view,),
            )
            continue
        amounts = (adj.amount, -adj.amount) if adj.offset_period else (adj.amount,)
        effects.append(_Effect(
            adj.effective_on, tuple(zip(map(_key, periods), amounts, strict=True)),
            adjustment_reference=adj.evidence.reference,
            filing_variance=adj in projection.filing_adjustments,
        ))
    return sorted(effects, key=lambda value: (
        value.on, not value.filing_variance, str(value.entry_id or ""),
        value.adjustment_reference or "",
    ))


def _apply(
    projection: _Projection, items: dict[PeriodKey, _Item], effect: _Effect, view: View,
) -> None:
    failures = []
    for period, amount in effect.legs:
        item = items.get(period)
        code: IssueCode | None = None
        if item is None or effect.on < _start(period):
            code = "unmatched_period"
        elif not effect.filing_variance:
            if not item.running or (item.running > 0) == (amount > 0):
                code = (
                    "overpayment" if not item.running and item.amount
                    and (item.amount > 0) != (amount > 0) else "direction_conflict"
                )
            elif abs(amount) > abs(item.running):
                code = "overpayment"
        if code:
            failures.append((period, code))
    if failures:
        for period, code in failures:
            projection.issue(
                code, period=VatPeriod(tax_year=period[0], quarter=period[1]),
                entry_id=effect.entry_id, adjustment_reference=effect.adjustment_reference,
                views=(view,),
            )
        for period, _ in effect.legs:
            if period in items:
                items[period].conflict = True
        return
    for period, amount in effect.legs:
        item = items[period]
        item.running += amount
        if effect.entry_id is not None:
            item.banks.append(effect.entry_id)
        if effect.adjustment_reference is not None:
            item.adjustments.append(effect.adjustment_reference)


def _view(
    projection: _Projection, view: View, through: date, opening: dict[PeriodKey, VatOpeningItem],
    quarters: list[VatBalanceQuarter], adjustments: list[VatAdjustment], source_basis: str,
) -> VatBalanceView:
    prior_cutoff = projection.sheet.opening_on - timedelta(days=1)
    if through < prior_cutoff:
        projection.issue("before_opening_cutoff", views=(view,))
        return VatBalanceView(
            through=through, basis=digest(source_basis, through, "before_opening_cutoff"),
            payable=None, receivable=None, kind="incomplete", items=[],
        )

    items = {period: _Item(item.amount, item) for period, item in opening.items()}
    for quarter in quarters:
        decision = quarter.decision
        period = (projection.year, quarter.quarter)
        if isinstance(decision, VatQuarterAmount) and _start(period) <= through:
            items[period] = _Item(decision.amount)
    effects = _effects(projection, through, view, opening, adjustments)
    for effect in effects:
        _apply(projection, items, effect, view)
    results = [
        VatBalanceItem(
            period=VatPeriod(tax_year=period[0], quarter=period[1]),
            amount=item.amount, residual=None if item.conflict else item.running,
            opening_item=item.opening, previous_cutoff=prior_cutoff if item.opening else None,
            source_close_id=(
                projection.sheet.opening_basis.close_version_id if item.opening else None
            ),
            applied_bank_ids=item.banks, applied_adjustment_references=item.adjustments,
        )
        for period, item in sorted(items.items())
    ]
    incomplete = any(issue.blocking and view in issue.views for issue in projection.issues)
    payable, receivable = _pair([item.running for item in items.values() if not item.conflict])
    return VatBalanceView(
        through=through, basis=digest(
            source_basis, through, [item.model_dump_json() for item in results],
            [q.model_dump_json() for q in quarters], effects,
            [adj.model_dump_json() for adj in adjustments],
        ), payable=None if incomplete else money(payable),
        receivable=None if incomplete else money(receivable),
        kind="incomplete" if incomplete else "reconciled", items=results,
    )


def _manual_reference_conflict(projection: _Projection, reference: str) -> bool:
    key = reference_key(reference)
    for row in projection.sheet.rows:
        for position in ("opening", "closing", "period"):
            if position == "closing" and row.id in CELLS:
                continue
            cell: BookAmount | None = getattr(row, position)
            if cell and cell.supplement and reference_key(cell.supplement.source_reference) == key:
                return True
    return False


def _manual_or_frozen(
    projection: _Projection, cutoff: VatBalanceView, current: VatBalanceView,
    rows: dict[str, tuple[BookAmount, BookAmount]],
    frozen_basis: VatBalanceSavedBasis | None,
    *, freeze: bool = True, apply_manual: bool = True,
) -> None:
    manual = projection.command.manual_balance if apply_manual else None
    if manual is not None and _manual_reference_conflict(projection, manual.evidence.reference):
        projection.issue("duplicate_evidence", views=("cutoff", "current"))
        cutoff.payable = cutoff.receivable = current.payable = current.receivable = None
        cutoff.kind = current.kind = "incomplete"
    elif manual is not None:
        projection.issue("manual_review", blocking=False)
        cutoff.payable, cutoff.receivable = manual.payable, manual.receivable
        cutoff.kind = "manual"
        cutoff.basis = digest(cutoff.basis, manual.payable, manual.receivable, manual.evidence)
        if (manual.current_payable is not None and manual.current_receivable is not None
                and manual.current_evidence is not None
                and not _manual_reference_conflict(projection, manual.current_evidence.reference)
                and reference_key(manual.current_evidence.reference)
                != reference_key(manual.evidence.reference)):
            current.payable, current.receivable = manual.current_payable, manual.current_receivable
            current.kind = "manual"
            current.basis = digest(
                current.basis, manual.current_payable, manual.current_receivable,
                manual.current_evidence,
            )
        else:
            current.payable = current.receivable = None
            current.kind = "incomplete"
            if any(value is not None for value in (
                manual.current_payable, manual.current_receivable, manual.current_evidence,
            )):
                projection.issue("manual_review", views=("current",))
    if not freeze or projection.close_version is None:
        return
    recorded_cells = [rows[cell][1] for cell in CELLS]
    frozen = tuple(cell.amount for cell in recorded_cells)
    frozen_for_arithmetic = tuple(
        ZERO if cell.status == "not_applicable" else cell.amount for cell in recorded_cells
    )
    proposals = (cutoff.payable, cutoff.receivable)
    if proposals != frozen_for_arithmetic or any(amount is None for amount in proposals):
        current.payable = current.receivable = None
        current.kind = "incomplete"
        for cell, proposed, recorded in zip(CELLS, proposals, frozen_for_arithmetic, strict=True):
            if proposed is not None and proposed != recorded:
                projection.issue("closed_difference", cell=cell)
    cutoff.payable, cutoff.receivable = frozen
    cutoff.kind = "frozen"
    if frozen_basis is None:
        cutoff.items = []
        cutoff.basis = digest(projection.sheet.basis_version, projection.close_version, frozen)
    else:
        cutoff.items = frozen_basis.cutoff.items
        cutoff.basis = frozen_basis.cutoff.basis


def _relevant(
    entries: list[VatBalanceSettlement], year: int, today: date,
) -> list[VatBalanceSettlement]:
    through = max(today, date(year, 12, 31))
    return [
        row for row in entries
        if (row.period is not None and row.period.tax_year <= year
            and (row.booking_on is None or row.booking_on <= through))
        or (row.booking_on is not None and row.booking_on.year == year)
        or (row.booking_on is None and row.period is None)
    ]


async def _read_settlements(session: AsyncSession) -> list[VatBalanceSettlement]:
    rows = await read_vat_classified_entries(session)
    if not rows:
        return []
    facts = await entry_facts(session, [entry for _, entry, _ in rows])
    sources = {source.id: source for source in await read_sources(
        session, source_ids={entry.source_id for _, entry, _ in rows},
    )}
    return [
        VatBalanceSettlement(
            entry_id=entry.id, revision=revision.version, source_id=entry.source_id,
            classification=cast(Literal["VAT_PAYMENT", "VAT_REFUND"], revision.classification),
            booking_on=facts[entry.id].entry.booking_date,
            period=VatPeriod(
                tax_year=vat.tax_year, quarter=cast(Quarter, vat.quarter),
            ) if vat else None,
            amount=entry.amount, source_currency=sources[entry.source_id].currency,
            reference=display_text(vat.reference) if vat else None,
        )
        for revision, entry, vat in rows
    ]


def _book_differences(
    sheet: BookBalanceSheet, cutoff: VatBalanceView,
) -> tuple[Decimal | None, Decimal | None]:
    existing = sheet.closing_totals.difference
    if cutoff.kind == "frozen":
        return existing, existing
    if cutoff.payable is None or cutoff.receivable is None:
        return existing, None
    # Substitute both VAT cells from this view in the existing M21 calculation.
    proposals = {"vat_payable": cutoff.payable, "vat_receivable": cutoff.receivable}
    rows = [
        row.model_copy(update={
            "closing": row.closing.model_copy(update={"amount": proposals[row.id]}),
        }) if row.closing is not None and row.id in proposals else row
        for row in sheet.rows
    ]
    return existing, book_balance._totals(rows, "closing").difference


async def read(
    session: AsyncSession, company_id: UUID, year: int,
    command: VatBalancePreviewCommand | None = None,
    *, now: datetime | None = None,
) -> VatBalancePreview:
    await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    await set_rls_company(session, company_id)
    return await project_on_snapshot(session, company_id, year, command, now=now)


def duplicates_filing_variance(adj: VatAdjustment, filing: list[VatAdjustment]) -> bool:
    return any(
        adj.offset_period is None and adj.period == item.period
        and adj.amount == item.amount and adj.effective_on == item.effective_on
        and reference_key(adj.evidence.reference) == reference_key(item.evidence.reference)
        for item in filing
    )


def _filing_variances(
    projection: _Projection, quarters: list[VatBalanceQuarter],
) -> list[VatAdjustment]:
    filing = list(projection.filing_adjustments)
    for row in quarters:
        quarter = row.decision
        if (
            not isinstance(quarter, VatQuarterAmount)
            or quarter.filed_amount is None or quarter.filed_amount == quarter.amount
            or quarter.filed_on is None or quarter.filed_on <= projection.sheet.closing_on
            or quarter.difference_evidence is None
        ):
            continue
        period = VatPeriod(tax_year=projection.year, quarter=quarter.quarter)
        amount = money(quarter.filed_amount - quarter.amount)
        if abs(amount) > MAX_ENTRY_AMOUNT:
            projection.issue(
                "amount_out_of_range", period=period,
                adjustment_reference=quarter.difference_evidence.reference, views=("current",),
            )
        else:
            filing.append(VatAdjustment(
                period=period, effective_on=quarter.filed_on, amount=amount,
                evidence=quarter.difference_evidence,
            ))
    return filing


async def project_on_snapshot(
    session: AsyncSession, company_id: UUID, year: int,
    command: VatBalancePreviewCommand | None = None, *, now: datetime | None = None,
    sheet: BookBalanceSheet | None = None,
) -> VatBalancePreview:
    from jai.services.reporting.vat_balance_save import (
        cell_revisions,
        effective_basis,
        financial_basis,
        later_adjustments,
        latest,
        opening_from_snapshot,
        successor_adjustments,
    )

    today = (now or book_close.current_close_time()).astimezone(book_close.CLOSE_TIMEZONE).date()
    identity = book_balance.identify_book_year(company_id, year)
    close = (await read_active_closes(session, [year])).get(year)
    if close:
        sheet = close.snapshot.worksheet.balance_sheet
    elif sheet is None:
        sheet = (await book_balance.project_book_on_snapshot(
            session, identity, book_close.read_prior_close_basis,
            recognition_through=min(today, date(year, 12, 31)),
        )).worksheet.balance_sheet
    assert sheet is not None
    latest_basis = await latest(session, identity)
    frozen_basis = close.snapshot.vat_basis if close else None
    closing_version = close.version if close else None
    saved = effective_basis(latest_basis, frozen_basis, closing_version)
    carried = await opening_from_snapshot(session, sheet.opening_basis)
    company = await session.get(Company, company_id)
    assert company is not None
    tiers = await get_setting(
        session, SETTING_KEY_VAT_RATE_TIERS, level=SettingLevel.COMPANY, scope_id=company_id,
        value_type=VatRateTiers, bypass_cache=True,
    ) or VatRateTiers()
    reports = [
        await compute_vat_return(session, company, year, quarter, tiers)
        for quarter in QUARTERS
    ]
    settlements = _relevant(await _read_settlements(session), year, today)
    calculation_bases = [digest(report.model_dump_json()) for report in reports]
    book_basis = digest(sheet.basis_version, sheet.supplement_version, closing_version)
    basis_revision = latest_basis.revision.version if latest_basis else 0
    inherited, inherited_filing = await later_adjustments(session, sheet.opening_basis)
    vat_basis = digest(book_basis, calculation_bases, basis_revision, [
        # Reference-only classification revisions remain visible as evidence.
        # The financial preview follows the period, signed amount and booking fact.
        row.model_dump_json(exclude={"revision", "reference"}) for row in settlements
        if row.booking_on is None or row.booking_on <= sheet.closing_on
    ])
    inherited_cutoff = [adj.model_dump_json() for adj in [*inherited, *inherited_filing]
                        if adj.effective_on <= sheet.closing_on]
    if inherited_cutoff:
        vat_basis = digest(vat_basis, inherited_cutoff)
    current_basis = digest(vat_basis, today, [
        row.model_dump_json() for row in settlements
        if row.booking_on is None or row.booking_on <= today
    ])
    if command and (
        command.expected_book_basis != book_basis or command.expected_vat_basis != vat_basis
    ):
        raise StaleVatBalance(VatBalanceConflictDetail(
            book_basis=book_basis, vat_basis=vat_basis, rows=list(CELLS),
        ))
    effective = command or VatBalancePreviewCommand(
        expected_book_basis=book_basis, expected_vat_basis=vat_basis,
        quarters=[q.decision for q in saved.quarters if q.decision] if saved else [],
        adjustments=saved.adjustments if saved else [],
        manual_balance=saved.manual_balance if saved else None,
    )
    opening_items = _resolve_opening_items(command, saved, carried)
    projection = _Projection(
        sheet, today, settlements, reports, effective, opening_items,
        closing_version, carried, inherited_filing,
    )
    quarters = _quarters(projection)
    filing = _filing_variances(projection, quarters)
    projection.filing_adjustments = filing

    inherited_references = {
        reference_key(adj.evidence.reference) for adj in [*inherited, *inherited_filing]
    }
    filing_references = Counter(reference_key(adj.evidence.reference) for adj in filing)
    reserved_references = inherited_references | filing_references.keys()
    inherited = [adj for adj in inherited if not duplicates_filing_variance(adj, filing)]
    own_adjustments = [
        adj for adj in effective.adjustments if not duplicates_filing_variance(adj, filing)
    ]
    own_references = Counter(reference_key(adj.evidence.reference) for adj in effective.adjustments)
    reference_conflicts = [
        adj.evidence.reference for adj in effective.adjustments
        if own_references[reference_key(adj.evidence.reference)] > 1
        or (reference_key(adj.evidence.reference) in reserved_references
            and not duplicates_filing_variance(adj, filing))
    ]
    inherited_conflicts = [
        adj.evidence.reference for adj in inherited
        if reference_key(adj.evidence.reference) in filing_references
    ]
    filing_conflicts = [
        adj.evidence.reference for adj in filing
        if filing_references[reference_key(adj.evidence.reference)] > 1
    ]
    effective = effective.model_copy(update={"adjustments": [
        *own_adjustments, *inherited,
    ]})
    projection.command = effective
    conflicts = dict.fromkeys([*reference_conflicts, *inherited_conflicts, *filing_conflicts])
    if company.country_code != "NL" or sheet.currency != "EUR":
        projection.issue("unsupported_basis")
    if close and frozen_basis is None:
        projection.issue("legacy_close", blocking=False)
    rows = _rows(sheet)
    cutoff_adjustments = _read_adjustments(projection, sheet.closing_on, "cutoff")
    opening = _opening(projection, cutoff_adjustments, rows)
    current_periods = set(opening) | {
        (year, quarter.quarter) for quarter in quarters
        if isinstance(quarter.decision, VatQuarterAmount)
    }
    successor = await successor_adjustments(session, year, today, current_periods)
    submitted = [
        *command.adjustments, *(adj for adj in filing if adj.period.tax_year == year),
    ] if command else []
    successor_effects, successor_conflicts = _successor_effects(
        projection, successor, current_periods, submitted,
    )
    current_adjustments = _read_adjustments(
        projection, today, "current", additional=successor_effects,
    )
    reported_conflicts = {
        reference_key(issue.adjustment_reference) for issue in projection.issues
        if issue.code == "duplicate_adjustment" and issue.adjustment_reference is not None
    }
    for reference in conflicts:
        if reference_key(reference) not in reported_conflicts:
            projection.issue(
                "duplicate_adjustment", adjustment_reference=reference, views=("current",),
            )
    # A new January booking must never alter this split or the source basis of
    # the December view.
    cutoff = _view(
        projection, "cutoff", sheet.closing_on, opening, quarters, cutoff_adjustments, vat_basis,
    )
    current = _view(
        projection, "current", today, opening, quarters, current_adjustments, current_basis,
    )
    _manual_or_frozen(projection, cutoff, current, rows, None, freeze=False)
    for cell, amount in zip(CELLS, (cutoff.payable, cutoff.receivable), strict=True):
        if amount is not None and amount > MAX_ENTRY_AMOUNT:
            projection.issue("amount_out_of_range", cell=cell, views=("cutoff",))
    confirmed_financial_basis = financial_basis(
        sheet, cutoff, quarters, settlements, cutoff_adjustments, opening_items,
    )
    saveable = cutoff.kind in {"reconciled", "manual"} and not conflicts and not successor_conflicts
    if any(issue.blocking and (
        issue.code in {
            "duplicate_opening", "duplicate_quarter", "duplicate_adjustment", "amount_out_of_range",
            "filing_date_required", "invalid_carry_source",
        }
        or effective.manual_balance is not None and issue.code == "filing_difference"
    ) for issue in projection.issues):
        saveable = False
    if close:
        if saveable and frozen_basis and frozen_basis.financial_basis != confirmed_financial_basis:
            projection.issue("closed_difference", views=("cutoff",))
        saveable = bool(
            saveable and frozen_basis and frozen_basis.financial_basis == confirmed_financial_basis
        )
        _manual_or_frozen(projection, cutoff, current, rows, frozen_basis, apply_manual=False)
    if any(issue.code == "filing_date_required" for issue in projection.issues):
        current.payable = current.receivable = None
        current.kind = "incomplete"
    cells = []
    for cell, proposal in zip(CELLS, (cutoff.payable, cutoff.receivable), strict=True):
        opening_cell, existing = rows[cell]
        periods = [
            item.period for item in cutoff.items
            if item.residual is not None
            and (item.residual > 0 if cell == "vat_payable" else item.residual < 0)
        ] if cutoff.kind in {"reconciled", "frozen"} else []
        cells.append(VatBalanceCell(
            row=cell, opening=opening_cell, existing=existing, proposed=proposal,
            difference=(
                proposal - existing.amount if proposal is not None and existing.amount is not None
                else None
            ),
            detail_reference=str(uuid5(identity.id, f"vat-balance/{cell}")), periods=periods,
        ))
    replacement_required = not close and any(
        cell.proposed is not None and (
            cell.existing.status == "not_applicable" or
            cell.existing.amount is not None and cell.proposed != cell.existing.amount
        ) for cell in cells
    )
    book_difference, proposed_book_difference = _book_differences(sheet, cutoff)
    references = await cell_revisions(session, identity) if saved and not close else {}
    return VatBalancePreview(
        year=year, currency=sheet.currency, book_basis=book_basis, vat_basis=vat_basis,
        active_close_version=closing_version, opening_basis=sheet.opening_basis, quarters=quarters,
        settlements=settlements,
        adjustments=(
            own_adjustments if command is None else [
                adj for adj in (
                    current_adjustments if today >= sheet.closing_on else cutoff_adjustments
                ) if adj in own_adjustments
            ]
        ),
        inherited_adjustments=inherited,
        filing_adjustments=filing,
        manual_balance=projection.command.manual_balance,
        cutoff=cutoff, current=current, cells=cells, issues=projection.issues,
        book_difference=book_difference, proposed_book_difference=proposed_book_difference,
        replacement_required=replacement_required,
        replacement_confirmed=replacement_required and projection.command.confirm_replacement,
        opening_items=opening_items,
        carried_opening_periods=[item.period for item in carried.values()],
        saved_revision=saved.revision if saved else None,
        can_save=saveable,
        requires_reconfirmation=bool(not close and saved and (
            not saveable or confirmed_financial_basis != saved.financial_basis
            or any(
                references.get(cell.row) != saved.revision.cell_revisions.get(cell.row)
                or cell.proposed != cell.existing.amount
                for cell in cells
            )
        )),
        cutoff_financial_basis=confirmed_financial_basis,
    )
