"""Freeze selected ledger facts, then commit exactly the reviewed classifications."""

import binascii
import hmac
import zlib
from base64 import b64decode, urlsafe_b64encode
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from jai.auth.secret import get_auth_secret
from jai.models.bank_batches import BankBatchCommandRecord, BankBatchItemRecord
from jai.models.bank_posting import BankPostedEntry
from jai.schemas.bank_batches import (
    BATCH_LIMIT,
    BankBatchChange,
    BankBatchClosedYearConflictDetail,
    BankBatchCommit,
    BankBatchConflictDetail,
    BankBatchExplicitSelection,
    BankBatchItem,
    BankBatchPlan,
    BankBatchPreview,
    BankBatchReceipt,
    BankBatchScopeSelection,
    BankBatchSelection,
    BankBatchTotals,
    BatchExclusion,
)
from jai.schemas.bank_links import BankBusinessLinkTargetInput
from jai.schemas.bank_review import BankReviewRow, BankReviewSearch
from jai.services import bank_owner, bank_review, book_guard
from jai.services.bank import BankSourceNotFound
from jai.services.bank_batch_rules import (
    BatchAssessment,
    canonical,
    digest,
    scope_filters,
    scope_version,
)
from jai.services.bank_evidence_text import display_text
from jai.services.bank_link_candidates import BusinessKey, lock_records
from jai.services.bank_owner_history import current_decision, entry_facts
from jai.services.storage import Storage

_LIFETIME = timedelta(minutes=20)
_ZERO = Decimal("0.00")


class BatchConflict(Exception):
    def __init__(self, detail: BankBatchConflictDetail | BankBatchClosedYearConflictDetail) -> None:
        self.detail = detail


class BatchNotFound(LookupError):
    def __init__(self, code: Literal[
        "BANK_ENTRY_NOT_FOUND", "BANK_SOURCE_NOT_FOUND", "BANK_BATCH_NOT_FOUND",
    ]) -> None:
        self.code = code


def _selection_conflict(
    code: Literal["BANK_BATCH_SELECTION_STALE", "BANK_BATCH_SELECTION_INVALID",
                  "BANK_BATCH_TOO_LARGE"],
    changes: list[BankBatchChange] | None = None,
) -> BatchConflict:
    return BatchConflict(BankBatchConflictDetail(
        code=code, changes=changes or [], resolution="refresh_selection",
    ))


class _SelectedEntry(BaseModel):
    id: UUID
    version: str
    eligible: bool
    platform: bool = False


class _Snapshot(BaseModel):
    company_id: UUID
    actor_id: UUID
    expires_at: datetime
    entries: list[_SelectedEntry]
    filters: BankReviewSearch | None = None
    excluded_scope_ids: list[UUID] = Field(default_factory=list)


def _sign(domain: bytes, payload: bytes) -> str:
    return hmac.digest(get_auth_secret().encode(), domain + b":" + payload, "sha256").hex()


def _token(snapshot: _Snapshot) -> str:
    # Compress the bounded snapshot so the largest scope still fits a preview request.
    payload = zlib.compress(snapshot.model_dump_json().encode())
    return urlsafe_b64encode(payload).decode() + "." + _sign(b"bank-batch-selection-v2", payload)


def _snapshot(token: str, company_id: UUID, actor_id: UUID) -> _Snapshot:
    try:
        packed, signature = token.split(".", 1)
        payload = b64decode(packed, altchars=b"-_", validate=True)
        if urlsafe_b64encode(payload).decode() != packed or not hmac.compare_digest(
            _sign(b"bank-batch-selection-v2", payload).encode("ascii"), signature.encode("ascii"),
        ):
            raise ValueError
        # Only decompress snapshots authenticated as server-generated.
        value = _Snapshot.model_validate_json(zlib.decompress(payload))
    except (ValueError, ValidationError, binascii.Error, zlib.error) as exc:
        raise _selection_conflict("BANK_BATCH_SELECTION_INVALID") from exc
    if value.company_id != company_id or value.actor_id != actor_id:
        raise _selection_conflict("BANK_BATCH_SELECTION_INVALID")
    if value.expires_at <= book_guard.current_time():
        raise _selection_conflict("BANK_BATCH_SELECTION_STALE", [
            BankBatchChange(entry_id=item.id, reasons=["selection_expired"])
            for item in value.entries
        ])
    return value


async def _project(
    session: AsyncSession, company_id: UUID, storage: Storage, filters: BankReviewSearch | None,
) -> bank_review.WorklistProjection:
    try:
        return await bank_review.project_worklist(
            session, company_id, filters or BankReviewSearch(), storage,
        )
    except BankSourceNotFound as exc:
        raise BatchNotFound("BANK_SOURCE_NOT_FOUND") from exc


def _exclusions(ids: list[UUID], members: set[UUID]) -> set[UUID]:
    excluded = set(ids)
    if len(excluded) != len(ids) or not excluded <= members:
        raise _selection_conflict("BANK_BATCH_SELECTION_INVALID")
    return excluded


async def select_entries(
    session: AsyncSession, company_id: UUID, actor_id: UUID,
    selection: BankBatchExplicitSelection | BankBatchScopeSelection, storage: Storage,
) -> BankBatchSelection:
    await bank_review.begin_consistent_read(session, company_id)
    filters = (scope_filters(selection.filters)
               if isinstance(selection, BankBatchScopeSelection) else None)
    projection = await _project(session, company_id, storage, filters)
    excluded: set[UUID] = set()
    rows: list[BankReviewRow]
    if isinstance(selection, BankBatchScopeSelection):
        if scope_version(selection.filters, projection.rows) != selection.scope_version:
            raise _selection_conflict("BANK_BATCH_SELECTION_STALE")
        excluded = _exclusions(selection.exclusions, {row.id for row in projection.rows})
        rows = [row for row in projection.rows if row.id not in excluded]
        if len(rows) > BATCH_LIMIT:
            raise _selection_conflict("BANK_BATCH_TOO_LARGE")
    else:
        expected = {item.entry_id: item.version for item in selection.entries}
        rows = [row for row in projection.rows if row.id in expected]
        if len(rows) != len(expected):
            raise BatchNotFound("BANK_ENTRY_NOT_FOUND")
        changed = [
            BankBatchChange(entry_id=row.id, reasons=["decision_changed"])
            for row in rows if row.batch_version != expected[row.id]
        ]
        if changed:
            raise _selection_conflict("BANK_BATCH_SELECTION_STALE", changed)
    snapshot = _Snapshot(
        company_id=company_id, actor_id=actor_id,
        expires_at=book_guard.current_time() + _LIFETIME, filters=filters,
        excluded_scope_ids=sorted(excluded),
        entries=[_SelectedEntry(id=row.id, version=projection.assessments[row.id].version,
                                eligible=row.batch_classifiable,
                                platform=projection.assessments[row.id].platform) for row in rows],
    )
    return BankBatchSelection(
        token=_token(snapshot),
        entry_ids=[row.id for row in rows if filters is None or row.batch_classifiable],
        matching_count=len(rows), expires_at=snapshot.expires_at,
    )


def _approved_scope(snapshot: _Snapshot, plan: BankBatchPlan) -> list[_SelectedEntry]:
    excluded = _exclusions(plan.exclusions, {entry.id for entry in snapshot.entries})
    return [entry for entry in snapshot.entries if entry.id not in excluded]


def _changed(
    selected: list[_SelectedEntry], projection: bank_review.WorklistProjection,
) -> list[BankBatchChange]:
    changes = []
    versions = {row.id: row.batch_version for row in projection.rows}
    for item in selected:
        if versions.get(item.id) != item.version:
            current = projection.assessments.get(item.id)
            reasons = current.reasons if current else []
            fallback: BatchExclusion = (
                "decision_changed" if item.id in versions else "scope_changed"
            )
            changes.append(BankBatchChange(entry_id=item.id, reasons=reasons or [fallback]))
    return changes


def _scope_changes(
    snapshot: _Snapshot, selected: list[_SelectedEntry], projection: bank_review.WorklistProjection,
) -> list[BankBatchChange]:
    if snapshot.filters is None:
        return _changed(selected, projection)
    changes = _changed(snapshot.entries, projection)
    frozen_ids = {item.id for item in snapshot.entries}
    frozen_ids.update(snapshot.excluded_scope_ids)
    for row in projection.rows:
        if len(changes) >= BATCH_LIMIT:
            break
        if row.id not in frozen_ids:
            changes.append(BankBatchChange(entry_id=row.id, reasons=["scope_changed"]))
    return changes


def _preview_conflict(changes: list[BankBatchChange] | None = None) -> BatchConflict:
    return BatchConflict(BankBatchConflictDetail(
        code="BANK_BATCH_PREVIEW_STALE", changes=changes or [], resolution="refresh_preview",
    ))


def _item(assessment: BatchAssessment, plan: BankBatchPlan) -> BankBatchItem:
    facts, current = assessment.facts, assessment.current
    reasons: list[BatchExclusion] = assessment.reasons.copy()
    if assessment.platform and plan.classification != "PLATFORM_SETTLEMENT":
        reasons.append("platform_indicator")
    before = current.classification if current else "UNCLASSIFIED"
    version = current.version if current else 0
    return BankBatchItem(
        entry_id=facts.entry.id, source_id=facts.entry.source_id, amount=facts.entry.amount,
        booking_date=facts.entry.booking_date, description=display_text(facts.entry.description),
        before=before, after=before if reasons else plan.classification,
        before_classification_version=version, after_classification_version=version + (not reasons),
        link_version=0, review_version=0, preserved_link=assessment.link, reasons=reasons,
    )


def _build_preview(
    plan: BankBatchPlan, selected: list[_SelectedEntry], projection: bank_review.WorklistProjection,
) -> BankBatchPreview:
    items = []
    balances: dict[UUID, BankBatchTotals] = {}
    included = 0
    for entry in selected:
        item = _item(projection.assessments[entry.id], plan)
        match_scope = projection.match_scope
        current_link = match_scope.links.get(entry.id)
        current_review = match_scope.reviews.get(entry.id)
        item.link_version = current_link.version if current_link else 0
        item.review_version = current_review.version if current_review else 0
        items.append(item)
        if item.reasons:
            continue
        included += 1
        total = balances.setdefault(item.source_id, BankBatchTotals(
            source_id=item.source_id, incoming=_ZERO, outgoing=_ZERO,
        ))
        if item.amount > 0:
            total.incoming += item.amount
        else:
            total.outgoing += item.amount
    signed_plan = [plan.model_dump(mode="json"), [item.model_dump(mode="json") for item in items]]
    return BankBatchPreview(
        items=items, totals=[balances[key] for key in sorted(balances)],
        included=included, skipped=len(items) - included,
        digest=_sign(b"bank-batch-preview-v1", canonical(signed_plan)) if included else None,
    )


async def preview(
    session: AsyncSession, company_id: UUID, actor_id: UUID, plan: BankBatchPlan, storage: Storage,
) -> BankBatchPreview:
    snapshot = _snapshot(plan.selection_token, company_id, actor_id)
    selected = _approved_scope(snapshot, plan)
    await bank_review.begin_consistent_read(session, company_id)
    projection = await _project(session, company_id, storage, snapshot.filters)
    if changes := _scope_changes(snapshot, selected, projection):
        raise _selection_conflict("BANK_BATCH_SELECTION_STALE", changes)
    return _build_preview(plan, selected, projection)


async def _lock_entries(
    session: AsyncSession, entries: list[_SelectedEntry],
) -> list[BankPostedEntry]:
    ids = {item.id for item in entries}
    posted = list(await session.scalars(
        select(BankPostedEntry).where(BankPostedEntry.id.in_(ids)),
    ))
    if len(posted) != len(ids):
        raise BatchNotFound("BANK_ENTRY_NOT_FOUND")
    if posted:
        await bank_owner.lock_sources(session, *posted)
        await session.execute(
            select(BankPostedEntry.id).where(BankPostedEntry.id.in_(ids))
            .order_by(BankPostedEntry.id).with_for_update(read=True),
        )
    return posted


async def _lock_targets(
    session: AsyncSession, company_id: UUID, selected: list[_SelectedEntry],
    projection: bank_review.WorklistProjection,
) -> None:
    scope = projection.match_scope
    keys: set[BusinessKey] = set()
    for entry in selected:
        for option in scope.matches[entry.id].candidates:
            keys.add((option.kind, option.id))
        link = scope.links.get(entry.id)
        if link is not None and link.action == "CONFIRM":
            keys.update((part.target.kind, part.target.id) for part in link.link.targets)
    allocations = scope.index.allocations
    parents = {
        record.invoice_id for key in keys
        if (record := allocations.records.get(key)) is not None and record.invoice_id is not None
    }
    keys.update(("INVOICE", parent) for parent in parents)
    await lock_records(session, company_id, [
        BankBusinessLinkTargetInput(kind=kind, id=entry_id)
        for kind, entry_id in keys
    ])


async def _guard_commit_years(
    session: AsyncSession, plan: BankBatchPlan, selected: list[_SelectedEntry],
    posted: list[BankPostedEntry], projection: bank_review.WorklistProjection,
    changes: list[BankBatchChange],
) -> None:
    closed = await book_guard.closed_years(session)
    if not closed:
        return
    approved_ids = {
        entry.id for entry in selected if entry.eligible
        and (not entry.platform or plan.classification == "PLATFORM_SETTLEMENT")
    }
    # A decision or evidence change can remove an approved row from the filtered projection.
    hidden = [
        row for row in posted if row.id in approved_ids and row.id not in projection.assessments
    ]
    hidden_facts = await entry_facts(session, hidden) if hidden else {}
    affected_years: set[int] = set()
    by_id = {change.entry_id: change for change in changes}
    for entry in selected:
        if entry.id not in approved_ids:
            continue
        assessment = projection.assessments.get(entry.id)
        facts = assessment.facts if assessment is not None else hidden_facts[entry.id]
        if years := closed.keys() & facts.effective_years():
            affected_years.update(years)
            change = by_id.setdefault(entry.id, BankBatchChange(entry_id=entry.id, reasons=[]))
            if "closed_year" not in change.reasons:
                change.reasons.append("closed_year")
    if detail := book_guard.conflict(closed, affected_years):
        raise BatchConflict(BankBatchClosedYearConflictDetail(
            code=detail.code, affected_years=detail.affected_years,
            resolution=detail.resolution, changes=list(by_id.values()),
        ))


async def commit(
    session: AsyncSession, company_id: UUID, actor_id: UUID,
    body: BankBatchCommit, storage: Storage,
) -> BankBatchReceipt:
    write = await bank_owner.begin_classification_write(session, company_id, actor_id)
    payload_digest = digest(body.model_dump(mode="json"))
    existing = await session.get(BankBatchCommandRecord, (company_id, body.command_id))
    if existing is not None:
        if existing.payload_digest != payload_digest:
            raise BatchConflict(BankBatchConflictDetail(
                code="BANK_BATCH_COMMAND_REUSED", resolution="use_new_command",
            ))
        return BankBatchReceipt.model_validate(existing.receipt)

    snapshot = _snapshot(body.plan.selection_token, company_id, actor_id)
    selected = _approved_scope(snapshot, body.plan)
    posted = await _lock_entries(session, selected)
    projection = await _project(session, company_id, storage, snapshot.filters)
    if selected:
        await _lock_targets(session, company_id, selected, projection)
        projection = await _project(session, company_id, storage, snapshot.filters)
    changes = _scope_changes(snapshot, selected, projection)
    await _guard_commit_years(session, body.plan, selected, posted, projection, changes)
    if changes:
        raise _preview_conflict(changes)
    plan = _build_preview(body.plan, selected, projection)
    if plan.digest is None or not hmac.compare_digest(body.digest, plan.digest):
        raise _preview_conflict()
    approved = [item for item in plan.items if not item.reasons]
    for item in sorted(approved, key=lambda value: value.entry_id):
        assessment = projection.assessments[item.entry_id]
        current = assessment.current or current_decision([])
        await write.validate_unpaired_classification(
            assessment.facts, current, body.plan.classification,
        )
        await write.record_classification(
            assessment.facts, current.version, body.plan.classification, body.plan.reason,
        )
    await session.flush()

    decisions = projection.match_scope.decisions
    remaining = sum(entry.amount != 0 and (
        (decision := decisions.get(entry.id)) is None or decision.classification == "UNCLASSIFIED"
    ) for entry in projection.risk_scope.entries.values())
    receipt = BankBatchReceipt(
        id=body.command_id, action=body.plan.action, reason=body.plan.reason, actor_id=actor_id,
        changed_at=write.changed_at, items=approved,
        remaining_unclassified=remaining - len(approved),
    )
    session.add(BankBatchCommandRecord(
        company_id=company_id, command_id=receipt.id, actor_id=actor_id, action=receipt.action,
        reason=receipt.reason, payload_digest=payload_digest, recorded_at=receipt.changed_at,
        receipt=receipt.model_dump(mode="json"),
    ))
    await session.flush()
    session.add_all(BankBatchItemRecord(
        company_id=company_id, command_id=receipt.id, entry_id=item.entry_id,
        classification_version=item.after_classification_version,
        basis_digest=projection.assessments[item.entry_id].version,
    ) for item in approved)
    await session.commit()
    return receipt


async def read_receipt(
    session: AsyncSession, company_id: UUID, batch_id: UUID,
) -> BankBatchReceipt:
    await bank_review.begin_consistent_read(session, company_id)
    result = await session.get(BankBatchCommandRecord, (company_id, batch_id))
    if result is None:
        raise BatchNotFound("BANK_BATCH_NOT_FOUND")
    return BankBatchReceipt.model_validate(result.receipt)
