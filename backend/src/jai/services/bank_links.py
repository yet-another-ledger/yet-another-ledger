"""Trace-only reconciliation of posted entries with existing business records."""

from decimal import Decimal
from typing import Literal, cast
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from jai.db import set_rls_company
from jai.models.bank_links import BankBusinessLinkRevision, BankBusinessLinkTarget
from jai.models.bank_posting import BankPostedEntry
from jai.schemas.bank_links import (
    BankBusinessLinkAllocation,
    BankBusinessLinkCommand,
    BankBusinessLinkConfirm,
    BankBusinessLinkConflictCode,
    BankBusinessLinkConflictDetail,
    BankBusinessLinkKind,
    BankBusinessLinkNotFoundCode,
    BankBusinessLinkRead,
    BankBusinessLinkRevisionRead,
    BankBusinessLinksRead,
)
from jai.schemas.bank_owner import VAT_CLASSIFICATIONS
from jai.schemas.book_year import BookCloseSubsequentEvidence
from jai.services import bank_review, book_guard
from jai.services.bank_link_allocations import (
    AllocationIndex,
    active_allocations,
    historical_settlement_ids,
    signed_link_difference,
)
from jai.services.bank_link_candidates import (
    BusinessKey,
    BusinessRecord,
    find_manual_keys,
    list_candidates,
    lock_records,
    read_match_records,
)
from jai.services.bank_owner_history import _current_classification, entry_facts
from jai.services.reporting.book_close_snapshot import (
    append_close_evidence_on_snapshot,
    read_active_closes,
)
from jai.services.storage import Storage

_ENTRY_WRITE_LOCK = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))")


class BankBusinessLinkNotFound(LookupError):
    def __init__(self, code: BankBusinessLinkNotFoundCode) -> None:
        self.code = code
        super().__init__(code)


class BankBusinessLinkConflict(Exception):
    def __init__(self, code: BankBusinessLinkConflictCode, current_version: int) -> None:
        self.detail = BankBusinessLinkConflictDetail(code=code, current_version=current_version)
        super().__init__(code)


async def _entry(session: AsyncSession, entry_id: UUID) -> BankPostedEntry:
    entry = await session.get(BankPostedEntry, entry_id)
    if entry is None:
        raise BankBusinessLinkNotFound("BANK_BUSINESS_LINK_ENTRY_NOT_FOUND")
    return entry


async def _history(session: AsyncSession, entry_id: UUID) -> list[BankBusinessLinkRevisionRead]:
    rows = await session.scalars(select(BankBusinessLinkRevision).where(
        BankBusinessLinkRevision.entry_id == entry_id,
    ).order_by(BankBusinessLinkRevision.version))
    return [BankBusinessLinkRevisionRead(
        version=row.version, action=cast(Literal["CONFIRM", "REMOVE"], row.action),
        reason=row.reason, actor_id=row.actor_id, changed_at=row.changed_at,
        link=BankBusinessLinkRead.model_validate(row.link),
    ) for row in rows]


async def _detail(
    session: AsyncSession, company_id: UUID, entry: BankPostedEntry,
    history: list[BankBusinessLinkRevisionRead], kind: BankBusinessLinkKind | None = None,
    search: str | None = None,
) -> BankBusinessLinksRead:
    current = history[-1] if history else None
    return BankBusinessLinksRead(
        entry_id=entry.id, bank_amount=entry.amount, currency="EUR",
        version=current.version if current is not None else 0,
        candidates=await list_candidates(session, company_id, entry, kind, search),
        confirmed=current.link if current is not None and current.action == "CONFIRM" else None,
        history=history,
    )


async def read_links(
    session: AsyncSession, company_id: UUID, entry_id: UUID,
    kind: BankBusinessLinkKind | None, search: str | None, *, storage: Storage | None = None,
) -> BankBusinessLinksRead:
    await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    await set_rls_company(session, company_id)
    entry = await _entry(session, entry_id)
    history = await _history(session, entry.id)
    if storage is None:
        return await _detail(session, company_id, entry, history, kind, search)
    scope = await bank_review.load_risk_scope(session, storage)
    match_scope = await bank_review.load_match_scope(session, company_id, scope)
    assessment = match_scope.matches[entry_id]
    candidates = assessment.candidates
    if kind is not None or search:
        keys = await find_manual_keys(session, company_id, kind, search) if search else {
            key for key in match_scope.index.allocations.records if key[0] == kind
        }
        candidates = match_scope.index.candidates(match_scope.facts[entry_id], keys)[:50]
    current = history[-1] if history else None
    return BankBusinessLinksRead(
        entry_id=entry.id, bank_amount=entry.amount, currency="EUR",
        version=current.version if current else 0,
        candidates=candidates, match=assessment.match,
        confirmed=current.link if current and current.action == "CONFIRM" else None,
        history=history,
    )


async def _begin_write(
    session: AsyncSession, company_id: UUID, entry_id: UUID, expected_version: int,
) -> tuple[BankPostedEntry, list[BankBusinessLinkRevisionRead]]:
    await book_guard.begin_write(session, company_id)
    entry = await _entry(session, entry_id)
    # Serialize revisions of this immutable entry without updating its bank facts.
    await session.execute(_ENTRY_WRITE_LOCK, {"key": f"bank-business-links:{entry_id}"})
    history = await _history(session, entry_id)
    current = history[-1].version if history else 0
    if current != expected_version:
        raise BankBusinessLinkConflict("BANK_BUSINESS_LINK_VERSION_CONFLICT", current)
    return entry, history


def compare_amounts(
    bank_amount: Decimal, allocations: list[BankBusinessLinkAllocation], version: int,
) -> BankBusinessLinkRead:
    comparable_values = []
    for allocation in allocations:
        amount = allocation.target.comparable_amount
        portion = allocation.allocated_amount
        if portion is not None:
            if amount is None or portion > abs(amount):
                raise BankBusinessLinkConflict("BANK_BUSINESS_LINK_INVALID_ALLOCATION", version)
            amount = portion.copy_sign(amount)
        comparable_values.append(amount)
    business_amount = None
    difference = None
    if all(amount is not None for amount in comparable_values):
        business_amount = sum(
            (amount for amount in comparable_values if amount is not None), Decimal(0),
        )
        if bank_amount * business_amount < 0:
            raise BankBusinessLinkConflict("BANK_BUSINESS_LINK_DIRECTION_MISMATCH", version)
        difference = signed_link_difference(bank_amount, business_amount)
    return BankBusinessLinkRead(
        targets=allocations, bank_amount=bank_amount, business_amount=business_amount,
        difference=difference,
    )


def _append_revision(
    session: AsyncSession, entry: BankPostedEntry, actor_id: UUID, body: BankBusinessLinkCommand,
    action: Literal["CONFIRM", "REMOVE"], link: BankBusinessLinkRead,
) -> BankBusinessLinkRevisionRead:
    event = BankBusinessLinkRevisionRead(
        version=body.expected_version + 1, action=action, reason=body.reason,
        actor_id=actor_id, changed_at=book_guard.current_time(), link=link,
    )
    session.add(BankBusinessLinkRevision(
        company_id=entry.company_id, entry_id=entry.id, version=event.version,
        previous_version=body.expected_version or None, action=event.action, reason=event.reason,
        actor_id=event.actor_id, changed_at=event.changed_at, link=link.model_dump(mode="json"),
    ))
    return event


async def _append_closed_trace(
    session: AsyncSession, entry: BankPostedEntry, event: BankBusinessLinkRevisionRead,
) -> None:
    closed = await book_guard.closed_years(session)
    if not closed:
        return
    facts = (await entry_facts(session, [entry]))[entry.id]
    closes = await read_active_closes(session, closed)
    anchored = {
        year for year, close in closes.items()
        if any(fact.entry_id == entry.id for fact in close.snapshot.at_close_evidence.bank_entries)
    }
    book_guard.require_open(closed, facts.effective_years() - anchored)
    for year in sorted(anchored):
        close = closes[year]
        await append_close_evidence_on_snapshot(
            session, close.identity, close.version, BookCloseSubsequentEvidence(
                id=uuid4(), kind="trace_link", actor_id=event.actor_id,
                added_at=event.changed_at, reference=str(entry.id), reason=event.reason,
                entry_id=entry.id, link_revision=event.version,
            ),
        )


def validate_confirmation(
    entry_id: UUID, amount: Decimal, body: BankBusinessLinkConfirm,
    records: dict[BusinessKey, BusinessRecord], capacity: AllocationIndex,
) -> BankBusinessLinkRead:
    version = body.expected_version
    if any((target.kind, target.id) not in records for target in body.targets):
        raise BankBusinessLinkNotFound("BANK_BUSINESS_LINK_TARGET_NOT_FOUND")
    selected_records = [records[target.kind, target.id] for target in body.targets]
    invoice_ids = {target.id for target in body.targets if target.kind == "INVOICE"}
    if any(record.target.kind in {"PAYMENT", "REFUND"} and record.invoice_id in invoice_ids
           for record in selected_records):
        raise BankBusinessLinkConflict("BANK_BUSINESS_LINK_OVERLAPPING_TARGETS", version)
    allocations = [BankBusinessLinkAllocation(
        target=record.target, allocated_amount=target.allocated_amount,
    ) for target, record in zip(body.targets, selected_records, strict=True)]
    link = compare_amounts(amount, allocations, version)
    for part, record in zip(allocations, selected_records, strict=True):
        if part.target.amount * amount <= 0:
            raise BankBusinessLinkConflict("BANK_BUSINESS_LINK_DIRECTION_MISMATCH", version)
        if any(capacity.overlaps(record, prior.target.kind)
               for _, prior in capacity.usage(record)):
            raise BankBusinessLinkConflict("BANK_BUSINESS_LINK_OVERLAPPING_TARGETS", version)
        available = capacity.available(record)
        requested = part.allocated_amount
        if requested is None and part.target.comparable_amount is not None:
            requested = abs(part.target.comparable_amount)
        if (requested is not None and available is not None and requested > available
            or available is None and bool(capacity.usage(record))):
            raise BankBusinessLinkConflict("BANK_BUSINESS_LINK_CAPACITY_EXCEEDED", version)
        capacity.add(entry_id, part, record)
    return link


async def record_confirmation(
    session: AsyncSession, entry: BankPostedEntry, actor_id: UUID,
    body: BankBusinessLinkCommand, link: BankBusinessLinkRead,
) -> BankBusinessLinkRevisionRead:
    classification = _current_classification({entry.id})
    if await session.scalar(select(classification.classification)) in VAT_CLASSIFICATIONS:
        raise BankBusinessLinkConflict("BANK_BUSINESS_LINK_VAT_CONFLICT", body.expected_version)
    if any(part.target.kind == "PURCHASE" for part in link.targets):
        from jai.services.reporting.private_funding import guard_frozen_coverage

        await guard_frozen_coverage(session, bank_entry=entry.id)
    event = _append_revision(session, entry, actor_id, body, "CONFIRM", link)
    await session.flush()
    session.add_all([BankBusinessLinkTarget(
        company_id=entry.company_id, entry_id=entry.id, version=event.version, position=position,
        kind=target.kind, invoice_id=target.id if target.kind == "INVOICE" else None,
        payment_id=target.id if target.kind in {"PAYMENT", "REFUND"} else None,
        purchase_id=target.id if target.kind == "PURCHASE" else None,
    ) for position, target in enumerate((part.target for part in link.targets), start=1)])
    return event


async def record_removal(
    session: AsyncSession, entry: BankPostedEntry, actor_id: UUID,
    body: BankBusinessLinkCommand, link: BankBusinessLinkRead,
) -> BankBusinessLinkRevisionRead:
    if any(part.target.kind == "PURCHASE" for part in link.targets):
        from jai.services.reporting.private_funding import guard_frozen_coverage

        await guard_frozen_coverage(session, bank_entry=entry.id)
    return _append_revision(session, entry, actor_id, body, "REMOVE", link)


async def confirm_links(
    session: AsyncSession, company_id: UUID, actor_id: UUID, entry_id: UUID,
    body: BankBusinessLinkConfirm,
) -> BankBusinessLinksRead:
    version = body.expected_version
    entry, history = await _begin_write(session, company_id, entry_id, version)
    if history and history[-1].action == "CONFIRM":
        raise BankBusinessLinkConflict("BANK_BUSINESS_LINK_ALREADY_CONFIRMED", version)
    records = await lock_records(session, company_id, body.targets)
    if len(records) != len(body.targets):
        raise BankBusinessLinkNotFound("BANK_BUSINESS_LINK_TARGET_NOT_FOUND")
    live_records = await read_match_records(session, company_id)
    active = await active_allocations(session)
    historical = await historical_settlement_ids(session, live_records, active)
    capacity = AllocationIndex(live_records, active, historical)
    link = validate_confirmation(entry.id, entry.amount, body, records, capacity)
    event = await record_confirmation(session, entry, actor_id, body, link)
    await _append_closed_trace(session, entry, event)
    result = await _detail(session, company_id, entry, [*history, event])
    await session.commit()
    return result


async def remove_links(
    session: AsyncSession, company_id: UUID, actor_id: UUID, entry_id: UUID,
    body: BankBusinessLinkCommand,
) -> BankBusinessLinksRead:
    entry, history = await _begin_write(session, company_id, entry_id, body.expected_version)
    if not history or history[-1].action != "CONFIRM":
        raise BankBusinessLinkConflict("BANK_BUSINESS_LINK_NOT_CONFIRMED", body.expected_version)
    event = await record_removal(session, entry, actor_id, body, history[-1].link)
    await session.flush()
    await _append_closed_trace(session, entry, event)
    result = await _detail(session, company_id, entry, [*history, event])
    await session.commit()
    return result
