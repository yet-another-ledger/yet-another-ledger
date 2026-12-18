"""Preview and atomically append reviewed ledger decisions."""

import binascii
import hmac
import zlib
from base64 import b64decode, urlsafe_b64encode
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, TypeAdapter, ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from jai.auth.secret import get_auth_secret
from jai.models.bank_batches import BankBatchCommandRecord, BankBatchItemRecord
from jai.models.bank_posting import BankPostedEntry
from jai.schemas.bank_batches import (
    BATCH_LIMIT,
    BankBatchActionPlan,
    BankBatchChange,
    BankBatchClosedYearConflictDetail,
    BankBatchCommit,
    BankBatchConflictDetail,
    BankBatchCorrectionPlan,
    BankBatchExplicitSelection,
    BankBatchHistory,
    BankBatchItem,
    BankBatchMatchPlan,
    BankBatchPlan,
    BankBatchPreview,
    BankBatchReceipt,
    BankBatchScopeSelection,
    BankBatchSelection,
    BankBatchSummary,
    BankBatchTotals,
    BankReviewedCommit,
    BankReviewedPlan,
    BatchExclusion,
)
from jai.schemas.bank_links import (
    BankBusinessLinkAllocation,
    BankBusinessLinkCommand,
    BankBusinessLinkRead,
    BankBusinessLinkTargetInput,
)
from jai.schemas.bank_review import BankReviewRow, BankReviewSearch
from jai.services import bank_links, bank_owner, bank_review, book_guard
from jai.services.bank import BankSourceNotFound
from jai.services.bank_batch_rules import (
    BatchAssessment,
    canonical,
    digest,
    individual_reasons,
    link_basis,
    scope_filters,
    scope_version,
)
from jai.services.bank_evidence_text import display_text
from jai.services.bank_link_candidates import BusinessKey, lock_records
from jai.services.bank_owner_history import (
    classification_observation,
    current_decision,
    entry_facts,
)
from jai.services.storage import Storage

_LIFETIME = timedelta(minutes=20)
_ZERO = Decimal("0.00")
_HISTORY_PAGE_SIZE = 25
type DecisionPlan = BankBatchActionPlan | BankReviewedPlan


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


def _approved_scope(
    snapshot: _Snapshot, plan: BankBatchPlan | BankBatchMatchPlan,
) -> list[_SelectedEntry]:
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


async def _original_receipt(
    session: AsyncSession, company_id: UUID, batch_id: UUID,
) -> BankBatchReceipt:
    original = await session.get(BankBatchCommandRecord, (company_id, batch_id))
    if original is None:
        raise BatchNotFound("BANK_BATCH_NOT_FOUND")
    if original.action not in {"classify_only", "confirm_matches"}:
        raise BatchConflict(BankBatchConflictDetail(
            code="BANK_BATCH_NOT_CORRECTABLE", resolution="refresh_preview",
        ))
    return BankBatchReceipt.model_validate(original.receipt)


async def _selection_for_plan(
    session: AsyncSession, company_id: UUID, actor_id: UUID, plan: DecisionPlan,
) -> tuple[_Snapshot | None, list[_SelectedEntry], dict[UUID, BankBatchItem]]:
    if isinstance(plan, BankBatchCorrectionPlan):
        original = await _original_receipt(session, company_id, plan.original_batch_id)
        excluded = _exclusions(plan.exclusions, {item.entry_id for item in original.items})
        originals = {
            item.entry_id: item for item in original.items if item.entry_id not in excluded
        }
        return None, [
            _SelectedEntry(id=entry_id, version="", eligible=True) for entry_id in originals
        ], originals
    if isinstance(plan, BankReviewedPlan):
        entry = _SelectedEntry(id=plan.entry_id, version=plan.entry_version, eligible=True)
        return None, [entry], {}
    snapshot = _snapshot(plan.selection_token, company_id, actor_id)
    return snapshot, _approved_scope(snapshot, plan), {}


def _individual_link(
    plan: BankReviewedPlan, assessment: BatchAssessment,
    projection: bank_review.WorklistProjection,
) -> tuple[BankBusinessLinkRead | None, BatchExclusion | None]:
    capacity = projection.match_scope.index.allocations
    records = capacity.records
    # A privately paid purchase belongs to the dedicated owner/reimbursement review.
    if any((record := records.get((part.kind, part.id))) is not None and record.private_purchase
           for part in plan.targets):
        return None, "private_purchase"
    try:
        posted = assessment.facts.entry
        link = bank_links.validate_confirmation(posted.id, posted.amount, plan, records, capacity)
        return link, None
    except bank_links.BankBusinessLinkNotFound:
        return None, "target_unavailable"
    except bank_links.BankBusinessLinkConflict:
        return None, "allocation_conflict"


def _item(
    entry: _SelectedEntry, plan: DecisionPlan, projection: bank_review.WorklistProjection,
    originals: dict[UUID, BankBatchItem],
) -> BankBatchItem:
    assessment = projection.assessments[entry.id]
    facts, current = assessment.facts, assessment.current
    scope = projection.match_scope
    latest_link = scope.links.get(entry.id)
    latest_review = scope.reviews.get(entry.id)
    link_version = latest_link.version if latest_link else 0
    review_version = latest_review.version if latest_review else 0
    before = current.classification if current else "UNCLASSIFIED"
    version = current.version if current else 0
    added = removed = None
    preserved = assessment.link

    if isinstance(plan, BankBatchCorrectionPlan):
        original = originals[entry.id]
        after = original.before
        reasons: list[BatchExclusion] = []
        if "closed_year" in assessment.reasons:
            reasons.append("closed_year")
        expected_link = original.added_link or original.preserved_link
        if (
            version != original.after_classification_version
            or before != original.after
            or review_version != original.review_version
            or link_version != (original.after_link_version or original.link_version)
            or preserved != expected_link
        ):
            reasons.append("decision_changed")
        if not reasons and original.added_link is not None:
            removed = original.added_link
            preserved = None
    elif isinstance(plan, BankReviewedPlan):
        after = plan.classification
        reasons = individual_reasons(assessment)
        if preserved is not None:
            reasons.append("link_conflict")
        if plan.expected_version != link_version:
            reasons.append("decision_changed")
        if not reasons:
            added, problem = _individual_link(plan, assessment, projection)
            if problem is not None:
                reasons.append(problem)
    else:
        reasons = assessment.reasons.copy()
        after = plan.classification if isinstance(plan, BankBatchPlan) else "BUSINESS_PAYMENT"
        if assessment.platform and after != "PLATFORM_SETTLEMENT":
            reasons.append("platform_indicator")
        if isinstance(plan, BankBatchMatchPlan):
            match = scope.matches[entry.id].match
            suggestion = match.suggested
            if preserved is not None:
                reasons.append("link_conflict")
            if (
                match.status != "high_confidence" or suggestion is None
                or suggestion.kind not in {"PAYMENT", "PURCHASE"}
                or suggestion.comparable_amount != facts.entry.amount
            ):
                reasons.append("match_required")
            elif not reasons:
                target = scope.index.allocations.records[suggestion.kind, suggestion.id].target
                added = bank_links.compare_amounts(
                    facts.entry.amount,
                    [BankBusinessLinkAllocation(target=target, allocated_amount=None)],
                    link_version,
                )

    return BankBatchItem(
        entry_id=facts.entry.id, source_id=facts.entry.source_id, amount=facts.entry.amount,
        booking_date=facts.entry.booking_date, description=display_text(facts.entry.description),
        before=before, after=before if reasons else after,
        before_classification_version=version, after_classification_version=version + (not reasons),
        link_version=link_version, review_version=review_version, preserved_link=preserved,
        added_link=added, removed_link=removed,
        after_link_version=link_version + 1 if added or removed else None,
        reasons=list(dict.fromkeys(reasons)),
    )


def _exclude_shared_matches(
    items: list[BankBatchItem], projection: bank_review.WorklistProjection,
) -> None:
    settlements: dict[BusinessKey, list[BankBatchItem]] = {}
    records = projection.match_scope.index.allocations.records
    for item in items:
        if item.added_link is None:
            continue
        target = item.added_link.targets[0].target
        parent = records[target.kind, target.id].invoice_id
        key: BusinessKey = ("INVOICE", parent) if parent else (target.kind, target.id)
        settlements.setdefault(key, []).append(item)
    for competing in settlements.values():
        if len(competing) > 1:
            for item in competing:
                item.reasons.append("competing_entries")
                item.after = item.before
                item.after_classification_version = item.before_classification_version
                item.added_link = None
                item.after_link_version = None


class _PreviewItemBasis(BaseModel):
    entry_id: UUID
    fingerprint: str
    approved: bool


_PREVIEW_BASIS = TypeAdapter(list[_PreviewItemBasis])


def _decision_digest(
    plan: DecisionPlan, items: list[BankBatchItem], extra_basis: dict[UUID, object],
) -> str:
    approved = [
        _PreviewItemBasis(
            entry_id=item.entry_id,
            fingerprint=digest([item.model_dump(mode="json"), extra_basis.get(item.entry_id)]),
            approved=not item.reasons,
        )
        for item in items
    ]
    packed = urlsafe_b64encode(zlib.compress(_PREVIEW_BASIS.dump_json(approved))).decode()
    signature = _sign(b"bank-batch-preview-v2", canonical([plan.model_dump(mode="json"), packed]))
    return f"{signature}.{packed}"


def _read_preview_basis(
    plan: DecisionPlan, preview_digest: str | None,
) -> dict[UUID, _PreviewItemBasis]:
    if not preview_digest or "." not in preview_digest:
        return {}
    signature, packed = preview_digest.split(".", 1)
    expected = _sign(b"bank-batch-preview-v2", canonical([plan.model_dump(mode="json"), packed]))
    if not hmac.compare_digest(signature, expected):
        return {}
    # Only signed server payloads reach decompression and validation.
    return {item.entry_id: item for item in _PREVIEW_BASIS.validate_json(
        zlib.decompress(b64decode(packed, altchars=b"-_", validate=True)),
    )}


def _preview_changes(
    plan: DecisionPlan, expected_digest: str, preview: BankBatchPreview,
) -> tuple[list[BankBatchChange], set[UUID] | None]:
    expected = _read_preview_basis(plan, expected_digest)
    current = _read_preview_basis(plan, preview.digest)
    if not expected:
        return [], None
    if not current:
        # Everything was excluded on revalidation. Those previously included
        # are the only rows for which a successful write was approved.
        changes = [BankBatchChange(entry_id=item.entry_id, reasons=item.reasons)
                   for item in preview.items if expected[item.entry_id].approved]
    else:
        changes = [BankBatchChange(entry_id=item.entry_id,
                                   reasons=item.reasons or ["decision_changed"])
                   for item in preview.items if current[item.entry_id] != expected[item.entry_id]]
    return changes, {basis.entry_id for basis in expected.values() if basis.approved}


def _correction_basis(
    assessment: BatchAssessment, projection: bank_review.WorklistProjection,
) -> list[object]:
    facts = assessment.facts
    link = assessment.link
    keys = {(part.target.kind, part.target.id) for part in link.targets} if link else set()
    return [
        sorted(facts.effective_years()), sorted(facts.booking_days),
        facts.opening.version if facts.opening else None,
        [classification_observation(item).model_dump(mode="json")
         for item in facts.evidence.observations],
        link_basis(keys, projection.match_scope.index.allocations),
    ]


def _build_preview(
    plan: DecisionPlan, selected: list[_SelectedEntry], projection: bank_review.WorklistProjection,
    originals: dict[UUID, BankBatchItem],
) -> BankBatchPreview:
    extra_basis: dict[UUID, object] = {}
    if isinstance(plan, BankBatchCorrectionPlan):
        extra_basis = {
            entry.id: _correction_basis(projection.assessments[entry.id], projection)
            for entry in selected
        }
    elif isinstance(plan, BankReviewedPlan):
        extra_basis[plan.entry_id] = link_basis(
            {(target.kind, target.id) for target in plan.targets},
            projection.match_scope.index.allocations,
        )
    items = [_item(entry, plan, projection, originals) for entry in selected]
    if isinstance(plan, BankBatchMatchPlan):
        _exclude_shared_matches(items, projection)
    balances: dict[UUID, BankBatchTotals] = {}
    included = 0
    for item in items:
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

    preview_digest = None
    if included:
        if isinstance(plan, BankBatchPlan):
            # Keep the Step 5 digest shape for open classify-only previews.
            legacy_fields = {"added_link", "removed_link", "after_link_version"}
            signed_plan = [plan.model_dump(mode="json"), [
                item.model_dump(mode="json", exclude=legacy_fields) for item in items
            ]]
            preview_digest = _sign(b"bank-batch-preview-v1", canonical(signed_plan))
        else:
            preview_digest = _decision_digest(plan, items, extra_basis)
    return BankBatchPreview(
        items=items, totals=[balances[key] for key in sorted(balances)],
        included=included, skipped=len(items) - included, digest=preview_digest,
    )



def _plan_changes(
    plan: DecisionPlan, snapshot: _Snapshot | None, selected: list[_SelectedEntry],
    projection: bank_review.WorklistProjection,
) -> list[BankBatchChange]:
    if any(entry.id not in projection.risk_scope.entries for entry in selected):
        raise BatchNotFound("BANK_ENTRY_NOT_FOUND")
    if snapshot is not None:
        return _scope_changes(snapshot, selected, projection)
    if isinstance(plan, BankReviewedPlan):
        return _changed(selected, projection)
    return []


async def preview(
    session: AsyncSession, company_id: UUID, actor_id: UUID, plan: DecisionPlan, storage: Storage,
) -> BankBatchPreview:
    await bank_review.begin_consistent_read(session, company_id)
    snapshot, selected, originals = await _selection_for_plan(session, company_id, actor_id, plan)
    filters = snapshot.filters if snapshot else None
    projection = await _project(session, company_id, storage, filters)
    if changes := _plan_changes(plan, snapshot, selected, projection):
        raise _selection_conflict("BANK_BATCH_SELECTION_STALE", changes)
    return _build_preview(plan, selected, projection, originals)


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
    projection: bank_review.WorklistProjection, plan: DecisionPlan,
) -> None:
    scope = projection.match_scope
    keys: set[BusinessKey] = set()
    for entry in selected:
        for option in scope.matches[entry.id].candidates:
            keys.add((option.kind, option.id))
        link = scope.links.get(entry.id)
        if link is not None and link.action == "CONFIRM":
            keys.update((part.target.kind, part.target.id) for part in link.link.targets)
    if isinstance(plan, BankReviewedPlan):
        keys.update((target.kind, target.id) for target in plan.targets)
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
    session: AsyncSession, plan: DecisionPlan, selected: list[_SelectedEntry],
    posted: list[BankPostedEntry], projection: bank_review.WorklistProjection,
    changes: list[BankBatchChange], approved_ids: set[UUID] | None = None,
) -> None:
    closed = await book_guard.closed_years(session)
    if not closed:
        return
    if approved_ids is None:
        approved_ids = {
            entry.id for entry in selected if entry.eligible
            and (not entry.platform or (
                isinstance(plan, BankBatchPlan) and plan.classification == "PLATFORM_SETTLEMENT"
            ))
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
    body: BankBatchCommit | BankReviewedCommit, storage: Storage,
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

    snapshot, selected, originals = await _selection_for_plan(
        session, company_id, actor_id, body.plan,
    )
    posted = await _lock_entries(session, selected)
    posted_by_id = {entry.id: entry for entry in posted}
    filters = snapshot.filters if snapshot else None
    projection = await _project(session, company_id, storage, filters)
    if selected:
        await _lock_targets(session, company_id, selected, projection, body.plan)
        projection = await _project(session, company_id, storage, filters)
    changes = _plan_changes(body.plan, snapshot, selected, projection)
    if changes:
        previous = _read_preview_basis(body.plan, body.digest)
        permitted = {basis.entry_id for basis in previous.values() if basis.approved}
        await _guard_commit_years(
            session, body.plan, selected, posted, projection, changes,
            permitted if previous else None,
        )
        raise _preview_conflict(changes)
    preview = _build_preview(body.plan, selected, projection, originals)
    if preview.digest is None or not hmac.compare_digest(body.digest, preview.digest):
        changes, previous_ids = _preview_changes(body.plan, body.digest, preview)
        await _guard_commit_years(
            session, body.plan, selected, posted, projection, changes, previous_ids,
        )
        raise _preview_conflict(changes)
    approved = [item for item in preview.items if not item.reasons]
    for item in sorted(approved, key=lambda value: value.entry_id):
        assessment = projection.assessments[item.entry_id]
        current = assessment.current or current_decision([])
        await write.validate_unpaired_classification(assessment.facts, current, item.after)
        await write.record_classification(
            assessment.facts, current.version, item.after, body.plan.reason,
        )
        entry = posted_by_id[item.entry_id]
        command = BankBusinessLinkCommand(
            expected_version=item.link_version, reason=body.plan.reason,
        )
        if item.added_link is not None:
            await bank_links.record_confirmation(session, entry, actor_id, command, item.added_link)
        elif item.removed_link is not None:
            await bank_links.record_removal(session, entry, actor_id, command, item.removed_link)
    await session.flush()

    decisions = projection.match_scope.decisions
    remaining = sum(entry.amount != 0 and (
        (decision := decisions.get(entry.id)) is None or decision.classification == "UNCLASSIFIED"
    ) for entry in projection.risk_scope.entries.values())
    receipt = BankBatchReceipt(
        id=body.command_id, action=body.plan.action, reason=body.plan.reason, actor_id=actor_id,
        changed_at=write.changed_at, items=approved,
        original_batch_id=(body.plan.original_batch_id
                           if isinstance(body.plan, BankBatchCorrectionPlan) else None),
        remaining_unclassified=remaining + sum(
            int(item.after == "UNCLASSIFIED") - int(item.before == "UNCLASSIFIED")
            for item in approved if item.amount != 0
        ),
    )
    session.add(BankBatchCommandRecord(
        company_id=company_id, command_id=receipt.id, actor_id=actor_id, action=receipt.action,
        reason=receipt.reason, payload_digest=payload_digest, recorded_at=receipt.changed_at,
        receipt=receipt.model_dump(mode="json"), original_batch_id=receipt.original_batch_id,
    ))
    await session.flush()
    session.add_all(BankBatchItemRecord(
        company_id=company_id, command_id=receipt.id, entry_id=item.entry_id,
        classification_version=item.after_classification_version,
        link_revision_version=item.after_link_version,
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


async def list_receipts(
    session: AsyncSession, company_id: UUID, page: int,
) -> BankBatchHistory:
    await bank_review.begin_consistent_read(session, company_id)
    command = BankBatchCommandRecord
    predicate = command.action.in_(("classify_only", "confirm_matches", "correct"))
    total = await session.scalar(select(func.count()).select_from(command).where(predicate))
    rows = (await session.execute(
        select(command.command_id, command.action, command.recorded_at).where(predicate)
        .order_by(command.recorded_at.desc(), command.command_id.desc())
        .offset((page - 1) * _HISTORY_PAGE_SIZE).limit(_HISTORY_PAGE_SIZE),
    )).tuples()
    return BankBatchHistory(
        total=total or 0,
        items=[BankBatchSummary.model_validate({
            "id": batch_id, "action": action, "changed_at": changed_at,
        }) for batch_id, action, changed_at in rows],
    )
