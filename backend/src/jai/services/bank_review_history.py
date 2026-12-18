"""Version review work independently of financial decisions."""

from collections import defaultdict
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

from sqlalchemy import ARRAY, Uuid, any_, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from jai.models.bank_review import BankEntryReviewDocumentEntry, BankEntryReviewRevision
from jai.schemas.bank import BankEntryRead
from jai.schemas.bank_review import (
    BankReviewAction,
    BankReviewCommand,
    BankReviewConflictDetail,
    BankReviewHistory,
    BankReviewRevision,
)
from jai.services import book_guard
from jai.services.bank_evidence_text import display_text
from jai.services.bank_owner_history import (
    EntryFacts,
    classification_history,
    current_decision,
    entry_facts,
    posted_entry,
)


class BankReviewConflict(Exception):
    def __init__(self, detail: BankReviewConflictDetail) -> None:
        self.detail = detail


async def latest_reviews(
    session: AsyncSession, entry_ids: set[UUID] | None = None,
) -> dict[UUID, BankEntryReviewRevision]:
    revision = BankEntryReviewRevision
    query = select(revision).distinct(revision.company_id, revision.entry_id)
    if entry_ids is not None:
        query = query.where(revision.entry_id == any_(literal(list(entry_ids), ARRAY(Uuid))))
    rows = await session.scalars(query.order_by(
        revision.company_id, revision.entry_id, revision.version.desc(),
    ))
    return {row.entry_id: row for row in rows}


async def review_history(session: AsyncSession, entry_id: UUID, *, display: bool = True,
) -> BankReviewHistory:
    revision = BankEntryReviewRevision
    rows = await session.scalars(
        select(revision).where(revision.entry_id == entry_id).order_by(revision.version)
    )
    child = BankEntryReviewDocumentEntry
    related: dict[int, list[UUID]] = defaultdict(list)
    for version, related_id in (await session.execute(
        select(child.version, child.related_entry_id)
        .where(child.entry_id == entry_id)
        .order_by(child.related_entry_id)
    )).tuples():
        related[version].append(related_id)
    history = [
        BankReviewRevision(
            version=row.version,
            previous_version=row.previous_version,
            action=cast(BankReviewAction, row.action),
            reason=(display_text(row.reason) or "") if display else row.reason,
            actor_id=row.actor_id,
            changed_at=row.changed_at,
            classification_version=row.classification_version,
            deferred=row.deferred,
            review_date=row.review_date,
            document_follow_up=row.document_follow_up,
            reversal_entry_id=row.reversal_entry_id,
            reversal_explanation=(
                display_text(row.reversal_explanation) if display else row.reversal_explanation
            ),
            document_related_entry_ids=related[row.version],
        )
        for row in rows
    ]
    return BankReviewHistory(current=history[-1] if history else None, history=history)


async def _append(
    session: AsyncSession, company_id: UUID, entry_id: UUID, actor_id: UUID,
    classification_version: int, reason: str, action: BankReviewAction,
    state: BankReviewRevision | None, command: BankReviewCommand | None = None,
) -> None:
    deferred = state.deferred if state else False
    review_date = state.review_date if state else None
    document = state.document_follow_up if state else False
    reversal_id = state.reversal_entry_id if state else None
    reversal_reason = state.reversal_explanation if state else None
    related = state.document_related_entry_ids if state else []
    if action in ("resume", "classified"):
        deferred, review_date = False, None
    if command is not None:
        match command.action:
            case "defer":
                deferred, review_date = True, command.review_date
            case "record_reversal":
                reversal_id, reversal_reason = command.original_entry_id, reason
            case "require_document":
                document, related = True, command.related_entry_ids
            case "resolve_document":
                document = False

    version = state.version + 1 if state else 1
    session.add(BankEntryReviewRevision(
        company_id=company_id, entry_id=entry_id, version=version,
        previous_version=state.version if state else None, action=action, reason=reason,
        actor_id=actor_id, changed_at=datetime.now(UTC),
        classification_version=classification_version,
        deferred=deferred, review_date=review_date, document_follow_up=document,
        reversal_entry_id=reversal_id, reversal_explanation=reversal_reason,
    ))
    await session.flush()
    session.add_all([
        BankEntryReviewDocumentEntry(
            company_id=company_id, entry_id=entry_id, version=version, related_entry_id=related_id,
        )
        for related_id in related
    ])
    await session.flush()


def valid_reversal(entry: BankEntryRead, original: BankEntryRead) -> bool:
    return (
        entry.source_id == original.source_id and entry.amount > 0
        and original.amount == -entry.amount
        and (original.booking_date is None or entry.booking_date is None
             or original.booking_date <= entry.booking_date)
    )


async def change_review(
    session: AsyncSession, company_id: UUID, actor_id: UUID, entry_id: UUID,
    body: BankReviewCommand,
) -> BankReviewHistory:
    await book_guard.begin_write(session, company_id)
    posted = await posted_entry(session, entry_id)
    history = await review_history(session, entry_id, display=False)
    state = history.current
    version = state.version if state else 0
    if version != body.expected_version:
        raise BankReviewConflict(BankReviewConflictDetail(
            code="BANK_REVIEW_STALE", current_version=version, entry_id=entry_id,
        ))
    conflict = BankReviewConflict(BankReviewConflictDetail(
        code="BANK_REVIEW_ACTION_CONFLICT", current_version=version, entry_id=entry_id,
    ))
    if body.action == "resume" and not (state and state.deferred):
        raise conflict
    if body.action == "resolve_document" and not (state and state.document_follow_up):
        raise conflict
    if body.action == "require_document":
        if state and state.document_follow_up:
            raise conflict
        if posted.amount <= 0 or entry_id in body.related_entry_ids:
            raise conflict
        for related in body.related_entry_ids:
            await posted_entry(session, related)
    original = None
    if body.action == "record_reversal":
        original = await posted_entry(session, body.original_entry_id)
    facts = await entry_facts(session, [posted, original] if original is not None else [posted])
    if body.action == "record_reversal":
        if not valid_reversal(facts[entry_id].entry, facts[body.original_entry_id].entry):
            raise conflict
    await book_guard.guard_years(session, *facts[entry_id].effective_years())
    classification = current_decision(await classification_history(session, entry_id))
    # Preserve the audit text at write time. Read models sanitize all user-facing copies.
    await _append(
        session, company_id, entry_id, actor_id, classification.version,
        body.reason, body.action, state, body,
    )
    result = await review_history(session, entry_id)
    await session.commit()
    return result


async def resolve_classified_deferral(
    session: AsyncSession, company_id: UUID, actor_id: UUID, facts: EntryFacts,
    classification_version: int, reason: str,
) -> None:
    state = (await review_history(session, facts.entry.id, display=False)).current
    if state is not None and state.deferred:
        await book_guard.guard_years(session, *facts.effective_years())
        await _append(
            session, company_id, facts.entry.id, actor_id, classification_version,
            reason, "classified", state,
        )
