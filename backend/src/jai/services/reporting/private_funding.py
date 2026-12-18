"""Shared derived owner funding and audited exception decisions."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import cast
from uuid import UUID

from sqlalchemy import and_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from jai.db import set_rls_company
from jai.models.bank_owner import BankOwnerMovement
from jai.models.bank_posting import BankPostedEntry
from jai.models.book_year import BookCloseVersionRecord, BookSupplementDecisionRecord, BookYear
from jai.models.company import Company
from jai.models.expense import Expense
from jai.models.private_funding import FundingCoverageRecord, FundingResolutionRecord
from jai.schemas.bank_owner import BankOwnerMovementRead
from jai.schemas.private_funding import (
    BookOwnerFundingTotals,
    FrozenFundingOverlap,
    FundingAction,
    FundingAlreadyRecorded,
    FundingCommand,
    FundingConflictCode,
    FundingDecisionConflictDetail,
    FundingItem,
    FundingOverlap,
    FundingOverlapCode,
    FundingResolution,
    FundingSource,
    FundingSubtotal,
    FundingTargetKind,
    LaterFundingConflict,
    PrivateFundingPreview,
)
from jai.services import book_guard
from jai.services.bank_evidence_text import display_text
from jai.services.bank_owner_history import movement_list
from jai.services.reporting.book_balance_sources import ZERO
from jai.services.reporting.book_close_snapshot import read_active_closes
from jai.services.reporting.private_funding_sources import (
    Evidence,
    OwnerSupplementCellReader,
    bank_evidence,
    digest,
    movement_evidence,
    private_expenses,
    read_m21_owner_cell,
    shared_reference,
    supplement_evidence,
)

type TargetKey = tuple[FundingTargetKind, UUID]
type PairKey = tuple[UUID, FundingTargetKind, UUID]


class FundingRejected(Exception):
    def __init__(self, detail: FundingDecisionConflictDetail) -> None:
        self.detail = detail
        super().__init__(detail.code)


class FundingMissing(Exception):
    pass


@dataclass(slots=True)
class Projection:
    preview: PrivateFundingPreview
    latest: dict[PairKey, tuple[FundingResolutionRecord, Decimal | None]]
    targets: dict[TargetKey, Evidence]


def _overlap(
    source: FundingSource, target: Evidence, shared: bool, single_supplement: bool,
) -> FundingOverlap | None:
    evidence = target.target
    same_amount_and_date = (
        source.amount is not None
        and source.amount == evidence.amount and source.date == evidence.date
    )
    purchase_link = source.expense_id in target.covered_purchase_ids
    options: list[FundingAction] = ["separate_events"]
    code: FundingOverlapCode
    if evidence.kind == "BANK_PAYMENT":
        if purchase_link:
            code = (
                "REIMBURSEMENT_LINK" if target.classification == "PRIVATE_REIMBURSEMENT"
                else "BANK_PAYMENT_LINK"
            )
            options = []
        elif target.classification == "PRIVATE_REIMBURSEMENT" and (shared or same_amount_and_date):
            code = "POSSIBLE_REIMBURSEMENT"
        else:
            return None
    elif evidence.kind == "SUPPLEMENT" and not single_supplement:
        if not shared and evidence.year != source.date.year:
            return None
        code = "AGGREGATE_SUPPLEMENT"
    elif shared or purchase_link:
        code = "SHARED_EVIDENCE"
    elif same_amount_and_date:
        code = "AMOUNT_AND_DATE"
    else:
        return None

    if (evidence.kind != "BANK_PAYMENT" and code != "AGGREGATE_SUPPLEMENT"
            and target.recognizes_amount and source.base_currency == target.currency
            and source.amount is not None and source.amount > ZERO):
        options.insert(0, "already_recorded")
    return FundingOverlap(
        target=evidence, code=code, allowed_actions=options, maximum_coverage=None,
        state="unresolved", decision=None,
    )


def _reference_matches(sources: list[FundingSource], target: Evidence) -> set[UUID]:
    return {source.expense_id for source in sources if shared_reference(source, target)}


def _single_supplement(
    target: Evidence, matches: set[UUID], sources: dict[UUID, FundingSource],
) -> bool:
    if target.target.kind != "SUPPLEMENT" or len(matches) != 1:
        return False
    amount = sources[next(iter(matches))].amount
    return amount is not None and target.target.amount <= amount


async def _latest(
    session: AsyncSession,
) -> dict[PairKey, tuple[FundingResolutionRecord, Decimal | None]]:
    revision, coverage = FundingResolutionRecord, FundingCoverageRecord
    keys = [revision.expense_id, revision.target_kind, revision.target_id]
    rows = (await session.execute(
        select(revision, coverage.amount).outerjoin(coverage, and_(
            coverage.company_id == revision.company_id, coverage.expense_id == revision.expense_id,
            coverage.target_kind == revision.target_kind, coverage.target_id == revision.target_id,
            coverage.version == revision.version,
        )).distinct(*keys).order_by(*keys, revision.version.desc())
    )).tuples()
    return {(row.expense_id, cast(FundingTargetKind, row.target_kind), row.target_id): (row, amount)
            for row, amount in rows}


def _with_decision(
    source: FundingSource, overlap: FundingOverlap,
    previous: tuple[FundingResolutionRecord, Decimal | None] | None,
) -> Decimal:
    if previous is None:
        return ZERO
    row, amount = previous
    action = cast(FundingAction, row.action)
    overlap.decision = FundingResolution(
        action=action, version=row.version, actor_id=row.actor_id,
        changed_at=row.changed_at, covered_amount=amount, reason=display_text(row.reason) or "",
    )
    if (
        row.source_snapshot["version"] != source.version
        or row.target_snapshot["version"] != overlap.target.version
        or row.target_snapshot.get("overlap_code") != overlap.code
        or action not in overlap.allowed_actions
        or (action == "already_recorded" and not amount)
    ):
        overlap.state = "stale"
        return ZERO
    overlap.state = "resolved"
    return amount or ZERO


def _decision_order(
    pair: tuple[FundingItem, FundingOverlap],
) -> tuple[datetime, int, UUID, FundingTargetKind, UUID]:
    item, overlap = pair
    assert overlap.decision is not None
    return (
        overlap.decision.changed_at, overlap.decision.version, item.source.expense_id,
        overlap.target.kind, overlap.target.id,
    )


def _items(
    sources: list[FundingSource], targets: list[Evidence],
    latest: dict[PairKey, tuple[FundingResolutionRecord, Decimal | None]], closed: set[int],
    frozen_items: tuple[FundingItem, ...] = (),
) -> list[FundingItem]:
    items = {source.expense_id: FundingItem(
        source=source, overlaps=[], net_amount=source.amount, covered_amount=ZERO,
    ) for source in sources}
    sources_by_id = {source.expense_id: source for source in sources}
    claims: dict[TargetKey, Decimal] = defaultdict(lambda: ZERO)
    frozen_expenses = {item.source.expense_id for item in frozen_items}
    for item in frozen_items:
        for pair in item.overlaps:
            if pair.state == "resolved" and pair.decision is not None:
                claims[pair.target.kind, pair.target.id] += pair.decision.covered_amount or ZERO
    accepted: list[tuple[FundingItem, FundingOverlap]] = []
    for candidate in targets:
        target = candidate.target
        matches = _reference_matches(sources, candidate)
        single = _single_supplement(candidate, matches, sources_by_id)
        for item in items.values():
            source = item.source
            if source.expense_id in frozen_expenses:
                continue
            shared = source.expense_id in matches
            if overlap := _overlap(source, candidate, shared, single):
                amount = _with_decision(
                    source, overlap, latest.get((source.expense_id, target.kind, target.id)),
                )
                item.overlaps.append(overlap)
                if amount:
                    accepted.append((item, overlap))
                if (closed & candidate.years) or source.date.year in closed:
                    overlap.allowed_actions = []

    # Removing a competing source can make an old pair comparable again.
    # Respect the newest confirmed capacity first and surface displaced
    # decisions for review, including claims originating in another year.
    for item, overlap in sorted(accepted, key=_decision_order, reverse=True):
        target = overlap.target
        key = target.kind, target.id
        assert overlap.decision is not None and overlap.decision.covered_amount is not None
        amount = overlap.decision.covered_amount
        assert item.source.amount is not None
        if (
            claims[key] + amount > target.amount
            or item.covered_amount + amount > item.source.amount
        ):
            overlap.state = "stale"
            continue
        claims[key] += amount
        item.covered_amount += amount

    for item in items.values():
        source = item.source
        item.net_amount = None if source.amount is None else source.amount - item.covered_amount
        for overlap in item.overlaps:
            if "already_recorded" not in overlap.allowed_actions:
                continue
            assert item.net_amount is not None
            target = overlap.target
            own = (overlap.decision.covered_amount or ZERO
                   if overlap.decision and overlap.state == "resolved" else ZERO)
            overlap.maximum_coverage = min(
                item.net_amount + own, target.amount - claims[target.kind, target.id] + own,
            )
            if overlap.maximum_coverage <= ZERO:
                overlap.allowed_actions.remove("already_recorded")
    return list(items.values())


def _subtotal(items: list[FundingItem]) -> FundingSubtotal:
    return FundingSubtotal(
        gross=sum((item.source.amount or ZERO for item in items), ZERO),
        covered=sum((item.covered_amount for item in items), ZERO),
        net=sum((item.net_amount or ZERO for item in items), ZERO),
        unresolved_sources=sum(
            item.net_amount is None or any(pair.state != "resolved" for pair in item.overlaps)
            for item in items
        ),
    )


def _movement_total(year: int, origin: str, items: list[BankOwnerMovementRead]) -> Decimal:
    return sum((
        item.amount for item in items if item.direction == "CONTRIBUTION"
        and item.movement_date.year == year and item.origin == origin
    ), ZERO)


def _frozen_overlaps(
    sources: list[FundingSource], frozen_items: tuple[FundingItem, ...], targets: list[Evidence],
) -> list[FrozenFundingOverlap]:
    sources_by_id = {source.expense_id: source for source in sources}
    result = []
    for candidate in targets:
        target = candidate.target
        matches = _reference_matches(sources, candidate)
        single = _single_supplement(candidate, matches, sources_by_id)
        for item in frozen_items:
            source = item.source
            overlap = _overlap(source, candidate, source.expense_id in matches, single)
            if overlap is None or any(
                pair.target.kind == target.kind and pair.target.id == target.id
                and pair.target.version == target.version and pair.code == overlap.code
                and pair.state == "resolved"
                for pair in item.overlaps
            ):
                continue
            result.append(FrozenFundingOverlap(
                expense_id=source.expense_id, expense_reference=source.reference,
                source_year=source.date.year, target=target, code=overlap.code,
            ))
    return result


async def project_on_snapshot(
    session: AsyncSession, company_id: UUID, year: int, *,
    read_owner_cell: OwnerSupplementCellReader = read_m21_owner_cell,
    recognition_through: date | None = None,
    book_currency: str | None = None,
    owner_movements: list[BankOwnerMovementRead] | None = None,
    supplement_override: tuple[BookYear, BookSupplementDecisionRecord | None] | None = None,
) -> Projection:
    """Share the same aggregation between the review, decision and annual integration."""
    years = {row.year: row for row in await session.scalars(select(BookYear))}
    closed = {row.year for row in years.values() if row.active_close_version is not None}
    company = await session.get(Company, company_id)
    assert company is not None
    book = years.get(year)
    if book_currency is None and (book is None or book.currency is None):
        book_currency, _ = await read_owner_cell(session, company_id, year)
    currency_overrides = {year: book_currency} if book_currency is not None else {}
    live_sources = await private_expenses(
        session, years, company.base_currency, currency_overrides=currency_overrides,
    )
    active_closes = await read_active_closes(session, closed)
    frozen_items = tuple(
        item for _, close in sorted(active_closes.items())
        if (funding := close.snapshot.worksheet.balance_sheet.private_funding) is not None
        for item in funding.items
    )
    by_id = {source.expense_id: source for source in live_sources}
    by_id.update((item.source.expense_id, item.source) for item in frozen_items)
    sources = sorted(by_id.values(), key=lambda source: (source.date, source.expense_id))
    movements = (
        (await movement_list(session, None)).items if sources or owner_movements is None else []
    )
    totals_from = movements if owner_movements is None else owner_movements
    bank = await bank_evidence(session, movements, years) if sources else {}
    targets = await movement_evidence(session, movements, bank, years) if sources else []
    if sources:
        targets.extend(await supplement_evidence(
            session, sources, company_id, read_owner_cell, supplement_override,
        ))
    targets.sort(key=lambda evidence: (evidence.target.kind, evidence.target.id))
    frozen_overlaps = _frozen_overlaps(
        sources,
        tuple(
            item for item in frozen_items
            if year not in closed or item.source.date.year == year
        ),
        [
            candidate for candidate in targets
            if year in closed or (
                candidate.target.year == year and (
                    recognition_through is None or candidate.target.date is None
                    or candidate.target.date <= recognition_through
                )
            )
        ],
    ) if frozen_items else []
    targets.extend(evidence for evidence in bank.values() if (
        evidence.classification == "PRIVATE_REIMBURSEMENT"
        or (evidence.covered_purchase_ids and evidence.classification != "OWNER_CONTRIBUTION")
    ))
    targets.sort(key=lambda evidence: (evidence.target.kind, evidence.target.id))
    latest = await _latest(session) if sources else {}
    items = [
        item for item in _items(sources, targets, latest, closed, frozen_items)
        if item.source.date.year == year
        and (recognition_through is None or item.source.date <= recognition_through)
    ]
    currency = book_currency or (book.currency if book else None) or company.base_currency
    bank_total = _movement_total(year, "BANK", totals_from)
    manual_total = _movement_total(year, "MANUAL", totals_from)
    preview = PrivateFundingPreview(
        year=year, closed=year in closed, base_currency=currency,
        basis=digest(
            company_id, year, year in closed, currency, bank_total, manual_total,
            [item.model_dump_json() for item in items],
            [overlap.model_dump_json() for overlap in frozen_overlaps],
        ),
        bank_contributions=bank_total, manual_contributions=manual_total, items=items,
        purchases=_subtotal([item for item in items if item.source.trip_id is None]),
        mileage=_subtotal([item for item in items if item.source.trip_id is not None]),
        frozen_overlaps=frozen_overlaps,
    )
    return Projection(preview, latest, {(x.target.kind, x.target.id): x for x in targets})


def book_funding_basis(preview: PrivateFundingPreview) -> str:
    return digest(
        preview.base_currency, preview.bank_contributions, preview.manual_contributions,
        [
            [
                item.source.expense_id, item.source.version, item.net_amount, item.covered_amount,
                [
                    (
                        pair.target.kind, pair.target.id, pair.target.version, pair.code,
                        pair.state, pair.decision.version if pair.decision else None,
                    )
                    for pair in item.overlaps
                ],
            ]
            for item in preview.items
        ],
        [
            (overlap.expense_id, overlap.source_year, overlap.target.kind,
             overlap.target.id, overlap.target.version, overlap.code)
            for overlap in preview.frozen_overlaps
        ],
    )


def book_funding_facts(preview: PrivateFundingPreview) -> tuple[object, ...]:
    """Compare frozen accounting evidence independently of write-token invalidation."""
    return (
        BookOwnerFundingTotals.model_validate(preview.model_dump()),
        {
            item.source.expense_id: (
                item.source.model_dump(exclude={"version"}),
                item.net_amount, item.covered_amount,
                {
                    (pair.target.kind, pair.target.id): (
                        pair.target.model_dump(exclude={"version"}),
                        pair.code, pair.state,
                        pair.decision.model_dump(exclude={"version", "changed_at", "actor_id"})
                        if pair.decision else None,
                    )
                    for pair in item.overlaps
                },
            )
            for item in preview.items
        },
    )


async def _later_funding_conflicts(
    session: AsyncSession, frozen: PrivateFundingPreview,
) -> list[LaterFundingConflict]:
    if not frozen.items:
        return []
    bank = await bank_evidence(session, [], {})
    notices = []
    for item in frozen.items:
        captured = {(pair.target.id, pair.code) for pair in item.overlaps}
        for entry_id, evidence in bank.items():
            overlap = _overlap(
                item.source, evidence, shared_reference(item.source, evidence), False,
            )
            if overlap is not None and (entry_id, overlap.code) not in captured:
                notices.append(LaterFundingConflict(
                    expense_id=item.source.expense_id, bank_entry_id=entry_id,
                    booking_on=evidence.target.date, expense_reference=item.source.reference,
                    code=overlap.code,
                ))
    return notices


async def read(session: AsyncSession, company_id: UUID, year: int) -> PrivateFundingPreview:
    await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    await set_rls_company(session, company_id)
    close = (await read_active_closes(session, [year])).get(year)
    if close is not None:
        sheet = close.snapshot.worksheet.balance_sheet
        if (frozen := sheet.private_funding) is not None:
            later_conflicts = await _later_funding_conflicts(session, frozen)
            projection = await project_on_snapshot(
                session, company_id, year, book_currency=frozen.base_currency,
            )
            later_conflicts.extend(
                LaterFundingConflict(
                    expense_id=overlap.expense_id, expense_reference=overlap.expense_reference,
                    source_year=overlap.source_year, target=overlap.target,
                    bank_entry_id=overlap.target.bank_entry_id, booking_on=overlap.target.date,
                    code=overlap.code,
                ) for overlap in projection.preview.frozen_overlaps
            )
            return frozen.model_copy(update={"later_conflicts": later_conflicts})
        # The old version contains no derived breakdown. Surface the policy
        # boundary and link to that version instead of reconstructing history.
        return PrivateFundingPreview(
            year=year, closed=True, legacy_snapshot=True, base_currency=sheet.currency,
            basis=digest(close.identity.id, close.version), bank_contributions=ZERO,
            manual_contributions=ZERO, purchases=_subtotal([]), mileage=_subtotal([]), items=[],
        )
    return (await project_on_snapshot(session, company_id, year)).preview


async def guard_frozen_coverage(
    session: AsyncSession, *targets: TargetKey, bank_entry: UUID | None = None,
) -> None:
    """Material writes cannot invalidate an active close's accepted coverage."""
    criteria = [{"kind": kind, "id": str(target_id)} for kind, target_id in targets]
    if bank_entry is not None:
        criteria.append({"bank_entry_id": str(bank_entry)})
    record = BookCloseVersionRecord
    covered = record.payload["worksheet"]["balance_sheet"]["private_funding"]["items"]
    matches = [
        covered.contains([{"overlaps": [{
            "target": target, "state": "resolved", "decision": {"action": "already_recorded"},
        }]}])
        for target in criteria
    ]
    affected = list(await session.scalars(
        select(BookYear.year).join(record, and_(
            record.company_id == BookYear.company_id,
            record.book_year_id == BookYear.id,
            record.version == BookYear.active_close_version,
        )).where(or_(*matches)),
    ))
    if affected:
        await book_guard.guard_years(session, *affected)


async def _target_exists(session: AsyncSession, command: FundingCommand) -> bool:
    if command.target_kind == "MANUAL":
        return await session.scalar(
            select(BankOwnerMovement.id).where(BankOwnerMovement.id == command.target_id)
        ) is not None
    if command.target_kind == "SUPPLEMENT":
        return await session.scalar(
            select(BookYear.id).where(BookYear.id == command.target_id)
        ) is not None
    return await session.get(BankPostedEntry, command.target_id) is not None


async def save(
    session: AsyncSession, company_id: UUID, actor_id: UUID, year: int, command: FundingCommand,
) -> PrivateFundingPreview:
    await book_guard.begin_write(session, company_id)
    await book_guard.guard_years(session, year)
    data = await project_on_snapshot(session, company_id, year)
    target_key = command.target_kind, command.target_id
    target = data.targets.get(target_key)
    item = next((
        item for item in data.preview.items if item.source.expense_id == command.expense_id
    ), None)
    if target is None or item is None:
        if (item is None and await session.get(Expense, command.expense_id) is None) or (
            target is None and not await _target_exists(session, command)
        ):
            raise FundingMissing
        raise FundingRejected(FundingDecisionConflictDetail(
            code="FUNDING_STALE", expense_id=command.expense_id, target_id=command.target_id,
        ))
    await book_guard.guard_years(session, *target.years)
    overlap = next((
        pair for pair in item.overlaps if (pair.target.kind, pair.target.id) == target_key
    ), None)
    code: FundingConflictCode
    if command.expected_basis != data.preview.basis or overlap is None:
        code = "FUNDING_STALE"
    elif isinstance(command, FundingAlreadyRecorded) and (
        overlap.maximum_coverage is not None and command.covered_amount > overlap.maximum_coverage
    ):
        code = "FUNDING_CAPACITY"
    elif command.action not in overlap.allowed_actions:
        code = "FUNDING_ACTION_UNAVAILABLE"
    else:
        await _record(session, company_id, actor_id, year, command, item, overlap, data)
        result = await project_on_snapshot(session, company_id, year)
        await session.commit()
        return result.preview
    raise FundingRejected(FundingDecisionConflictDetail(
        code=code, expense_id=command.expense_id, target_id=command.target_id,
    ))


async def _record(
    session: AsyncSession, company_id: UUID, actor_id: UUID, year: int, command: FundingCommand,
    item: FundingItem, overlap: FundingOverlap, projection: Projection,
) -> None:
    identity = dict(
        company_id=company_id, expense_id=command.expense_id,
        target_kind=command.target_kind, target_id=command.target_id,
    )
    prior = projection.latest.get((command.expense_id, command.target_kind, command.target_id))
    previous_version = prior[0].version if prior is not None else None
    version = (previous_version or 0) + 1
    session.add(FundingResolutionRecord(
        **identity, year=year, version=version, previous_version=previous_version,
        action=command.action, reason=command.reason, actor_id=actor_id,
        changed_at=book_guard.current_time(), basis=command.expected_basis,
        source_snapshot=item.source.model_dump(mode="json"),
        target_snapshot={**overlap.target.model_dump(mode="json"), "overlap_code": overlap.code},
    ))
    await session.flush()
    if isinstance(command, FundingAlreadyRecorded):
        session.add(FundingCoverageRecord(
            **identity, version=version, amount=command.covered_amount,
        ))
        await session.flush()
