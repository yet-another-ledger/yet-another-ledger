"""Read current owner capital and classification decisions from their immutable histories."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal, cast
from uuid import UUID

from sqlalchemy import Uuid, and_, any_, literal, or_, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from jai.models.bank_owner import (
    BankClassificationRevision,
    BankClassificationVat,
    BankOwnerMovementRevision,
)
from jai.models.bank_posting import BankPostedEntry
from jai.schemas.bank import BankEntryRead, BankOpeningRead
from jai.schemas.bank_owner import (
    VAT_CLASSIFICATIONS,
    BankClassification,
    BankClassificationObservation,
    BankClassificationRevisionRead,
    BankEffect,
    BankEntryClassificationRead,
    BankOriginalObservation,
    BankOwnerDirection,
    BankOwnerHistoryDate,
    BankOwnerMovementDetail,
    BankOwnerMovementList,
    BankOwnerMovementRead,
    BankOwnerMovementRevisionRead,
    BankReimbursementCandidateRead,
    BankReimbursementReference,
    BankTransferCandidateRead,
    BankVatDecision,
)
from jai.services.bank import read_sources
from jai.services.bank_evidence_text import display_text
from jai.services.bank_posting_chain import DaySpan, booking_spans
from jai.services.bank_posting_evidence import Candidate
from jai.services.bank_posting_history import entry_read, read_accounts
from jai.services.bank_posting_match import ExistingEntry
from jai.services.money import quantize_to_minor_unit

type MovementAction = Literal["CREATE", "REVISE", "VOID", "LINK", "UNLINK"]
type ClassificationAction = Literal["CLASSIFY", "LINK_MANUAL", "UNLINK_MANUAL"]
_OWNER_DIRECTIONS: dict[str, BankOwnerDirection] = {
    "OWNER_CONTRIBUTION": "CONTRIBUTION",
    "OWNER_DRAWING": "DRAWING",
}


class BankDecisionNotFound(LookupError):
    pass


@dataclass(frozen=True)
class EntryFacts:
    entry: BankEntryRead
    opening: BankOpeningRead | None
    evidence: ExistingEntry
    booking_days: list[DaySpan]

    def effective_years(self) -> set[int]:
        spans = self.booking_days or self.evidence.periods
        return {
            year
            for start, stop in spans
            for year in range(date.fromordinal(start).year, date.fromordinal(stop - 1).year + 1)
        }


def bank_effect(booking_date: date | None, opening: BankOpeningRead | None) -> BankEffect:
    if booking_date is None or opening is None:
        return "UNKNOWN"
    return "PRE_OPENING" if booking_date < opening.opening_date else "BOOKED"


def owner_direction(amount: Decimal) -> BankOwnerDirection | None:
    if not amount:
        return None
    return "CONTRIBUTION" if amount > 0 else "DRAWING"


def owner_classification(direction: BankOwnerDirection) -> BankClassification:
    return "OWNER_CONTRIBUTION" if direction == "CONTRIBUTION" else "OWNER_DRAWING"


def manual_link_dates(facts: EntryFacts) -> list[BankOwnerHistoryDate]:
    entry = facts.entry
    booking_date = entry.booking_date
    if booking_date is None:
        return []

    # Posting may have confirmed a booking date provided in a reasoned review.
    # Alternate dates additionally require the matching signed original.
    originals = [
        evidence.original for evidence in facts.evidence.observations
        if evidence.original is not None and evidence.original.amount == entry.amount
    ]
    dates = [BankOwnerHistoryDate(kind="BOOKING", date=booking_date)]
    if entry.value_date is not None and any(
        raw.value_date == entry.value_date for raw in originals
    ):
        dates.append(BankOwnerHistoryDate(kind="VALUE", date=entry.value_date))
    if entry.transaction_date is not None and any(
        raw.transaction_date == entry.transaction_date for raw in originals
    ):
        dates.append(BankOwnerHistoryDate(kind="TRANSACTION", date=entry.transaction_date))
    return dates


def classification_observation(evidence: Candidate) -> BankClassificationObservation:
    raw = evidence.original
    original = None if raw is None else BankOriginalObservation(
        location=raw.source_location,
        amount=raw.amount,
        booking_date=raw.booking_date,
        value_date=raw.value_date,
        transaction_date=raw.transaction_date,
        balance_before=raw.balance_before,
        balance_after=raw.balance_after,
        description=raw.description,
        reference=raw.reference,
    )
    return BankClassificationObservation(original=original, reviewed=evidence.observation)


def display_observation(evidence: Candidate) -> BankClassificationObservation:
    """Clean response copies while classification_observation remains a snapshot projection."""
    fact = classification_observation(evidence)
    reviewed = fact.reviewed.model_copy(update={
        "filename": display_text(fact.reviewed.filename) or str(fact.reviewed.import_id),
        "description": display_text(fact.reviewed.description),
        "reference": display_text(fact.reviewed.reference),
    })
    original = fact.original
    if original is not None:
        original = original.model_copy(update={
            "description": display_text(original.description),
            "reference": display_text(original.reference),
        })
    return BankClassificationObservation(original=original, reviewed=reviewed)


def _display_entry(entry: BankEntryRead) -> BankEntryRead:
    return entry.model_copy(update={"description": display_text(entry.description)})


def manual_revision_read(row: BankOwnerMovementRevision) -> BankOwnerMovementRevisionRead:
    return BankOwnerMovementRevisionRead(
        id=row.movement_id,
        version=row.version,
        origin="MANUAL",
        status="VOID" if row.is_void else "ACTIVE",
        movement_date=row.movement_date,
        direction=cast(BankOwnerDirection, row.direction),
        amount=quantize_to_minor_unit(row.amount),
        explanation=row.explanation,
        evidence=row.evidence,
        bank_entry_id=row.bank_entry_id,
        bank_effect=cast(BankEffect | None, row.bank_effect),
        action=cast(MovementAction, row.action),
        reason=row.reason,
        actor_id=row.actor_id,
        changed_at=row.changed_at,
    )


async def posted_entry(session: AsyncSession, entry_id: UUID) -> BankPostedEntry:
    row = await session.get(BankPostedEntry, entry_id)
    if row is None:
        raise BankDecisionNotFound
    return row


async def entry_facts(
    session: AsyncSession, entries: list[BankPostedEntry],
) -> dict[UUID, EntryFacts]:
    source_ids = {row.source_id for row in entries}
    openings = {row.id: row.opening for row in await read_sources(session, source_ids=source_ids)}
    accounts = await read_accounts(session, source_ids)
    account_days = {key: booking_spans(account.periods) for key, account in accounts.items()}
    facts = {}
    for row in entries:
        evidence = accounts[row.source_id].entries[row.id]
        facts[row.id] = EntryFacts(
            entry_read(row.source_id, row.id, evidence), openings[row.source_id], evidence,
            account_days[row.source_id][row.id],
        )
    return facts


def _current_manual() -> type[BankOwnerMovementRevision]:
    return aliased(
        BankOwnerMovementRevision,
        select(BankOwnerMovementRevision)
        .distinct(BankOwnerMovementRevision.company_id, BankOwnerMovementRevision.movement_id)
        .order_by(
            BankOwnerMovementRevision.company_id,
            BankOwnerMovementRevision.movement_id,
            BankOwnerMovementRevision.version.desc(),
        )
        .subquery(),
    )


def _current_classification(
    entry_ids: set[UUID] | None = None,
) -> type[BankClassificationRevision]:
    latest = select(BankClassificationRevision)
    if entry_ids is not None:
        latest = latest.where(
            BankClassificationRevision.entry_id == any_(literal(list(entry_ids), ARRAY(Uuid)))
        )
    return aliased(
        BankClassificationRevision,
        latest.distinct(BankClassificationRevision.company_id, BankClassificationRevision.entry_id)
        .order_by(
            BankClassificationRevision.company_id,
            BankClassificationRevision.entry_id,
            BankClassificationRevision.version.desc(),
        )
        .subquery(),
    )


async def manual_history(
    session: AsyncSession, movement_id: UUID,
) -> list[BankOwnerMovementRevision]:
    rows = list(await session.scalars(
        select(BankOwnerMovementRevision)
        .where(BankOwnerMovementRevision.movement_id == movement_id)
        .order_by(BankOwnerMovementRevision.version)
    ))
    if not rows:
        raise BankDecisionNotFound
    return rows


async def classification_history(
    session: AsyncSession, entry_id: UUID,
) -> list[BankClassificationRevisionRead]:
    revision = BankClassificationRevision
    rows = await session.execute(
        select(revision, BankClassificationVat)
        .outerjoin(BankClassificationVat)
        .where(revision.entry_id == entry_id)
        .order_by(revision.version)
    )
    return [classification_revision_read(row, vat) for row, vat in rows.tuples()]


def classification_revision_read(
    row: BankClassificationRevision, vat: BankClassificationVat | None = None,
) -> BankClassificationRevisionRead:
    reimbursement = None
    if row.reimbursement_entry_id is not None and row.reimbursement_version is not None:
        reimbursement = BankReimbursementReference(
            entry_id=row.reimbursement_entry_id, version=row.reimbursement_version,
        )
    return BankClassificationRevisionRead(
        version=row.version,
        classification=cast(BankClassification, row.classification),
        action=cast(ClassificationAction, row.action),
        reason=display_text(row.reason) if vat is not None else row.reason,
        actor_id=row.actor_id,
        changed_at=row.changed_at,
        manual_movement_id=row.manual_movement_id,
        counterpart_entry_id=row.counterpart_entry_id,
        recognized_date=row.recognized_date,
        opening_version=row.opening_version,
        reimbursement=reimbursement,
        vat=BankVatDecision(
            tax_year=vat.tax_year, quarter=vat.quarter, reference=display_text(vat.reference),
        ) if vat is not None else None,
    )


def current_decision(
    history: list[BankClassificationRevisionRead],
) -> BankClassificationRevisionRead:
    return history[-1] if history else BankClassificationRevisionRead(
        version=0,
        classification="UNCLASSIFIED",
        action=None,
        reason=None,
        actor_id=None,
        changed_at=None,
        manual_movement_id=None,
        counterpart_entry_id=None,
        recognized_date=None,
        opening_version=None,
    )


async def _linked_manual_effects(
    session: AsyncSession, records: list[BankOwnerMovementRead],
) -> dict[UUID, BankEffect]:
    entry_ids = {row.bank_entry_id for row in records if row.bank_entry_id is not None}
    if not entry_ids:
        return {}
    latest = _current_classification(entry_ids)
    entries = (await session.execute(
        select(BankPostedEntry.id, BankPostedEntry.source_id, latest.recognized_date)
        .join(
            latest,
            and_(
                BankPostedEntry.company_id == latest.company_id,
                BankPostedEntry.id == latest.entry_id,
            ),
        )
    )).tuples().all()
    source_ids = {source_id for _, source_id, _ in entries}
    openings = {
        source.id: source.opening
        for source in await read_sources(session, source_ids=source_ids)
    }
    return {
        entry_id: bank_effect(booking_date, openings[source_id])
        for entry_id, source_id, booking_date in entries
    }


async def manual_detail(
    session: AsyncSession, history: list[BankOwnerMovementRevision],
) -> BankOwnerMovementDetail:
    snapshots = [manual_revision_read(row) for row in history]
    current = BankOwnerMovementRead.model_validate(snapshots[-1].model_dump())
    effects = await _linked_manual_effects(session, [current])
    if current.bank_entry_id is not None:
        current.bank_effect = effects[current.bank_entry_id]
    return BankOwnerMovementDetail(current=current, history=snapshots)


async def read_unlinked_manual_candidates(
    session: AsyncSession,
) -> list[BankOwnerMovementRevision]:
    latest = _current_manual()
    return list(await session.scalars(
        select(latest).where(latest.is_void.is_(False), latest.bank_entry_id.is_(None))
    ))


async def manual_candidates(
    session: AsyncSession, entry: BankEntryRead, dates: list[BankOwnerHistoryDate],
) -> list[BankOwnerMovementRead]:
    direction = owner_direction(entry.amount)
    if not dates or direction is None:
        return []
    latest = _current_manual()
    rows = await session.scalars(
        select(latest).where(
            latest.is_void.is_(False),
            latest.bank_entry_id.is_(None),
            latest.movement_date.in_({item.date for item in dates}),
            latest.direction == direction,
            latest.amount == abs(entry.amount),
        )
        .order_by(latest.movement_id)
    )
    return [
        BankOwnerMovementRead.model_validate(manual_revision_read(row).model_dump()) for row in rows
    ]


async def owner_bank_entries(
    session: AsyncSession, direction: BankOwnerDirection, amount: Decimal,
) -> list[tuple[BankClassificationRevision, BankPostedEntry, date]]:
    latest = _current_classification()
    manual = _current_manual()
    rows = (await session.execute(
        select(latest, BankPostedEntry, manual.movement_date)
        .join(
            BankPostedEntry,
            and_(
                BankPostedEntry.company_id == latest.company_id,
                BankPostedEntry.id == latest.entry_id,
            ),
        )
        .outerjoin(
            manual,
            and_(
                manual.company_id == latest.company_id,
                manual.movement_id == latest.manual_movement_id,
                manual.bank_entry_id == latest.entry_id,
                manual.is_void.is_(False),
            ),
        )
        .where(
            latest.classification == owner_classification(direction),
            BankPostedEntry.amount == (amount if direction == "CONTRIBUTION" else -amount),
            or_(latest.manual_movement_id.is_(None), manual.movement_date.is_not(None)),
        )
        .order_by(BankPostedEntry.id)
    )).tuples().all()
    entries = []
    for decision, entry, manual_date in rows:
        assert decision.recognized_date is not None
        entries.append((decision, entry, manual_date or decision.recognized_date))
    return entries


async def _transfer_versions(
    session: AsyncSession, rows: list[BankPostedEntry],
) -> dict[UUID, BankClassificationRevision]:
    if not rows:
        return {}
    latest = _current_classification({row.id for row in rows})
    return {row.entry_id: row for row in await session.scalars(select(latest))}


async def active_reimbursement_returns(
    session: AsyncSession, reimbursement_id: UUID,
) -> list[tuple[BankPostedEntry, int]]:
    revision = BankClassificationRevision
    newer = aliased(revision)
    rows = await session.execute(
        select(BankPostedEntry, revision.version)
        .join(revision, and_(
            revision.company_id == BankPostedEntry.company_id,
            revision.entry_id == BankPostedEntry.id,
        ))
        .where(
            revision.reimbursement_entry_id == reimbursement_id,
            ~select(newer.version).where(
                newer.company_id == revision.company_id,
                newer.entry_id == revision.entry_id,
                newer.version > revision.version,
            ).exists(),
        )
    )
    return list(rows.tuples())


async def _reimbursement_context(
    session: AsyncSession, selected: BankEntryRead,
) -> tuple[list[BankReimbursementCandidateRead], list[BankReimbursementCandidateRead]]:
    booking = selected.booking_date
    rows: Sequence[tuple[BankPostedEntry, int]] = []
    if selected.amount > 0 and booking is not None:
        latest = _current_classification()
        rows = (await session.execute(
            select(BankPostedEntry, latest.version).join(latest, and_(
                latest.company_id == BankPostedEntry.company_id,
                latest.entry_id == BankPostedEntry.id,
            ))
            .where(latest.classification == "PRIVATE_REIMBURSEMENT", BankPostedEntry.amount < 0)
        )).tuples().all()
    elif selected.amount < 0:
        rows = await active_reimbursement_returns(session, selected.id)
    if not rows:
        return [], []
    facts = await entry_facts(session, [entry for entry, _ in rows])
    related = [
        BankReimbursementCandidateRead(entry=_display_entry(facts[entry.id].entry), version=version)
        for entry, version in rows
        if selected.amount < 0 or (
            booking is not None
            and (original_date := facts[entry.id].entry.booking_date) is not None
            and original_date <= booking
        )
    ]
    related.sort(key=lambda item: (item.entry.booking_date or date.max, item.entry.id))
    return (related, []) if selected.amount > 0 else ([], related)


async def classification_detail(
    session: AsyncSession, entry_id: UUID,
) -> BankEntryClassificationRead:
    row = await posted_entry(session, entry_id)
    history = await classification_history(session, entry_id)
    current = current_decision(history)
    transfer_rows: list[BankPostedEntry] = []
    linked_manual = None
    if current.manual_movement_id is not None:
        linked_manual = (
            await manual_detail(session, await manual_history(session, current.manual_movement_id))
        ).current
    elif current.counterpart_entry_id is not None:
        transfer_rows = [await posted_entry(session, current.counterpart_entry_id)]
    elif row.amount:
        transfer_rows = list(await session.scalars(
            select(BankPostedEntry).where(
                BankPostedEntry.source_id != row.source_id,
                BankPostedEntry.amount == -row.amount,
            )
        ))
    versions = await _transfer_versions(session, transfer_rows)
    transfer_rows = [
        candidate for candidate in transfer_rows
        if candidate.id == current.counterpart_entry_id
        or candidate.id not in versions
        or versions[candidate.id].classification == "UNCLASSIFIED"
    ]
    facts = await entry_facts(session, [row, *transfer_rows])
    selected = facts[row.id]
    transfer_candidates = sorted(
        (
            BankTransferCandidateRead(
                entry=_display_entry(facts[candidate.id].entry),
                version=versions[candidate.id].version if candidate.id in versions else 0,
            )
            for candidate in transfer_rows
        ),
        key=lambda candidate: (candidate.entry.booking_date or date.max, candidate.entry.id),
    )
    counterpart = transfer_candidates.pop() if current.counterpart_entry_id is not None else None
    link_dates = manual_link_dates(selected)
    matching_manual = []
    if linked_manual is None and current.counterpart_entry_id is None:
        matching_manual = await manual_candidates(session, selected.entry, link_dates)
    reimbursements, returns = await _reimbursement_context(session, selected.entry)
    return BankEntryClassificationRead(
        entry=_display_entry(selected.entry),
        bank_effect=bank_effect(selected.entry.booking_date, selected.opening),
        current=current,
        history=history,
        observations=[display_observation(row) for row in selected.evidence.observations],
        manual_link_dates=link_dates,
        manual_candidates=matching_manual,
        transfer_candidates=transfer_candidates,
        linked_manual_movement=linked_manual,
        transfer_counterpart=counterpart,
        reimbursement_candidates=reimbursements,
        reimbursement_returns=returns,
        reimbursement_category=(
            "PRIVATE_REIMBURSEMENT" if row.amount < 0 else "REIMBURSEMENT_RETURN"
        ) if row.amount else None,
    )


async def movement_list(
    session: AsyncSession, year: int | None, *, include_voided: bool = False,
) -> BankOwnerMovementList:
    manual = _current_manual()
    manual_query = select(manual)
    if not include_voided:
        manual_query = manual_query.where(manual.is_void.is_(False))
    active = _current_classification()
    bank_query = (
        select(active, BankPostedEntry)
        .join(
            BankPostedEntry,
            and_(
                BankPostedEntry.company_id == active.company_id,
                BankPostedEntry.id == active.entry_id,
            ),
        )
        .where(
            active.classification.in_(_OWNER_DIRECTIONS),
            active.manual_movement_id.is_(None),
        )
    )
    if year is not None:
        start, end = date(year, 1, 1), date(year, 12, 31)
        manual_query = manual_query.where(manual.movement_date.between(start, end))
        bank_query = bank_query.where(active.recognized_date.between(start, end))

    items = [
        BankOwnerMovementRead.model_validate(manual_revision_read(row).model_dump())
        for row in await session.scalars(manual_query)
    ]
    effects = await _linked_manual_effects(session, items)
    for item in items:
        if item.bank_entry_id is not None:
            item.bank_effect = effects[item.bank_entry_id]

    bank_rows = (await session.execute(bank_query)).tuples().all()
    openings = {
        source.id: source.opening
        for source in await read_sources(
            session, source_ids={entry.source_id for _, entry in bank_rows},
        )
    }
    for revision, entry in bank_rows:
        assert revision.recognized_date is not None
        items.append(BankOwnerMovementRead(
            id=entry.id,
            version=revision.version,
            origin="BANK",
            status="ACTIVE",
            movement_date=revision.recognized_date,
            direction=_OWNER_DIRECTIONS[revision.classification],
            amount=quantize_to_minor_unit(abs(entry.amount)),
            explanation=revision.reason,
            evidence=None,
            bank_entry_id=entry.id,
            bank_effect=bank_effect(revision.recognized_date, openings[entry.source_id]),
        ))
    totals = {"CONTRIBUTION": Decimal("0.00"), "DRAWING": Decimal("0.00")}
    for item in items:
        if item.status == "ACTIVE":
            totals[item.direction] += item.amount
    return BankOwnerMovementList(
        year=year,
        items=sorted(items, key=lambda item: (item.movement_date, item.id), reverse=True),
        contributions=totals["CONTRIBUTION"],
        drawings=totals["DRAWING"],
    )


async def read_vat_classified_entries(
    session: AsyncSession,
) -> list[tuple[BankClassificationRevision, BankPostedEntry, BankClassificationVat | None]]:
    """Read VAT categories from the same latest-revision projection as the ledger."""
    latest = _current_classification()
    return list((await session.execute(
        select(latest, BankPostedEntry, BankClassificationVat)
        .join(BankPostedEntry, and_(
            BankPostedEntry.company_id == latest.company_id,
            BankPostedEntry.id == latest.entry_id,
        ))
        .outerjoin(BankClassificationVat, and_(
            BankClassificationVat.company_id == latest.company_id,
            BankClassificationVat.entry_id == latest.entry_id,
            BankClassificationVat.version == latest.version,
        ))
        .where(latest.classification.in_(VAT_CLASSIFICATIONS))
        .order_by(BankPostedEntry.id)
    )).tuples())
