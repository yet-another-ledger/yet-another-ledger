"""Tax-only filing drafts and revisions over live or immutable accounting."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from hmac import compare_digest, digest
from uuid import UUID

from pydantic import BaseModel, TypeAdapter
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from jai.auth.secret import get_auth_secret
from jai.models.book_year import BookYear
from jai.models.filing import FilingRevisionRecord as Record
from jai.schemas.filing import (
    FilingAmountDecision,
    FilingBasis,
    FilingBookVersion,
    FilingChange,
    FilingCheck,
    FilingDecision,
    FilingErrorCode,
    FilingErrorDetail,
    FilingHistory,
    FilingInput,
    FilingIssue,
    FilingMode,
    FilingPreview,
    FilingPreviewCommand,
    FilingProjection,
    FilingRevisionDetail,
    FilingRevisionSummary,
    FilingRow,
    FilingSaveCommand,
    FilingState,
    FilingTotals,
    FilingWorkspace,
)
from jai.schemas.income_tax import AnnualIncomeTaxWorksheet, BookYearIdentity, IncomeTaxRow
from jai.services.reporting import book_balance, income_tax
from jai.services.reporting.book_balance_sources import ZERO, money
from jai.services.reporting.book_close_snapshot import read_frozen_worksheet_on_snapshot

_INPUTS = TypeAdapter(list[FilingInput])


class FilingRejected(ValueError):
    def __init__(self, http_status: int, detail: FilingErrorDetail) -> None:
        super().__init__(detail.code)
        self.http_status = http_status
        self.detail = detail


class _ConcurrentSave(Exception):
    """The expected append-only slot was filled by another save."""


class _SavedSnapshot(BaseModel):
    before_inputs: list[FilingInput]
    changes: list[FilingChange]
    projection: FilingProjection
    draft_worksheet: AnnualIncomeTaxWorksheet | None
    previous_closed_revision: FilingRevisionSummary | None = None


@dataclass(slots=True)
class _Context:
    basis: FilingBasis
    worksheet: AnnualIncomeTaxWorksheet
    latest: Record | None
    definitions: dict[str, IncomeTaxRow]
    previous_closed_revision: FilingRevisionSummary | None

    @property
    def version(self) -> int:
        return self.latest.version if self.latest is not None else 0

    @property
    def mode(self) -> FilingMode:
        return "draft" if self.basis.work_state == "open" else "revise"

    @property
    def supported_accounting(self) -> bool:
        return _supported_accounting(self.worksheet)

    @property
    def usable(self) -> bool:
        return self.basis.edition is not None and self.supported_accounting


def _supported_accounting(worksheet: AnnualIncomeTaxWorksheet) -> bool:
    return (
        worksheet.accounting_basis in {"supported", "empty"}
        and worksheet.currency == worksheet.balance_sheet.currency
    )


def _fiscal_definitions(worksheet: AnnualIncomeTaxWorksheet) -> dict[str, IncomeTaxRow]:
    return {row.id: row for row in worksheet.rows if row.section == "fiscal"}


def _summary(record: Record) -> FilingRevisionSummary:
    return FilingRevisionSummary.model_validate({
        "version": record.version,
        "previous_version": record.previous_version or 0,
        "mode": record.mode,
        "basis": record.basis,
        "previous_basis": record.previous_basis,
        "actor_id": record.actor_id,
        "saved_at": record.saved_at,
        "reason": record.reason,
    })


async def _latest_revision(session: AsyncSession, identity: BookYearIdentity) -> Record | None:
    rows = await session.scalars(
        select(Record).options(defer(Record.snapshot)).where(Record.book_year_id == identity.id)
        .order_by(Record.version.desc()).limit(1)
    )
    return rows.one_or_none()


async def _previous_closed_revision_before(
    session: AsyncSession, identity: BookYearIdentity, draft_version: int,
) -> FilingRevisionSummary | None:
    record = await session.scalar(
        select(Record).options(defer(Record.snapshot), defer(Record.after_inputs))
        .where(
            Record.book_year_id == identity.id, Record.version < draft_version,
            Record.close_version.is_not(None),
        )
        .order_by(Record.version.desc()).limit(1)
    )
    return _summary(record) if record is not None else None


async def _context(
    session: AsyncSession, identity: BookYearIdentity,
    prior_close_reader: book_balance.PriorCloseReader, *, write: bool = False,
) -> _Context:
    year_query = select(BookYear).where(BookYear.id == identity.id)
    # Coordinate the filing basis with the active-close pointer. The record's accounting
    # values and pointer are never updated by a filing save.
    year = await session.scalar(year_query.with_for_update() if write else year_query)
    close_version = None
    if year is not None and year.active_close_version is not None:
        closed, worksheet = await read_frozen_worksheet_on_snapshot(
            session, identity, year.active_close_version,
        )
        close_version = FilingBookVersion(id=closed.id, version=closed.version)
        basis_version = income_tax._digest([
            close_version.model_dump(mode="json"), closed.basis_version,
        ])
    else:
        worksheet = await book_balance.project_annual_worksheet_on_snapshot(
            session, identity, prior_close_reader,
        )
        basis_version = income_tax._digest([
            year.close_version_counter if year is not None else 0,
            worksheet.balance_sheet.basis_version,
            worksheet.allocation_version, worksheet.country_code, worksheet.availability,
            worksheet.edition.model_dump(mode="json") if worksheet.edition else None,
            [row.model_dump(mode="json") for row in worksheet.rows if row.section == "fiscal"],
        ])
    basis = FilingBasis(
        book_year=identity, work_state="open" if close_version is None else "closed",
        book_version=close_version, edition=worksheet.edition, basis_version=basis_version,
    )
    latest = await _latest_revision(session, identity)
    definitions = _fiscal_definitions(worksheet)
    previous_closed_revision = None
    if close_version is not None and latest is not None and latest.mode == "draft":
        previous_closed_revision = await _previous_closed_revision_before(
            session, identity, latest.version,
        )
    return _Context(basis, worksheet, latest, definitions, previous_closed_revision)


def _applied(
    worksheet: AnnualIncomeTaxWorksheet, book_version: FilingBookVersion | None,
    latest: FilingRevisionSummary | None,
) -> bool:
    mode = "draft" if book_version is None else "revise"
    return bool(
        worksheet.edition is not None and _supported_accounting(worksheet)
        and latest is not None and mode == latest.mode
        and worksheet.edition == latest.basis.edition and book_version == latest.basis.book_version
    )


def _editable(row: IncomeTaxRow) -> bool:
    return row.input_mode == "evidence_or_applicability"


def _record_inputs(record: Record | None) -> list[FilingInput]:
    return _INPUTS.validate_python(record.after_inputs) if record is not None else []


def _decision_map(inputs: list[FilingInput]) -> dict[str, FilingDecision]:
    return {entry.row_id: entry.decision for entry in inputs}


def _effect(amount: Decimal, row: IncomeTaxRow) -> Decimal:
    return -amount if row.sign == "deduct" and amount else amount


def _references(decision: FilingDecision | None) -> list[str]:
    if decision is None:
        return []
    references = [decision.source_reference]
    if (
        isinstance(decision, FilingAmountDecision)
        and decision.applicability_source_reference is not None
        and decision.applicability_source_reference != decision.source_reference
    ):
        references.append(decision.applicability_source_reference)
    return references


@dataclass(slots=True)
class _FiscalValue:
    row: FilingRow
    known_effect: Decimal


def _fiscal_values(
    definitions: dict[str, IncomeTaxRow], decisions: dict[str, FilingDecision], *, usable: bool,
) -> tuple[list[FilingRow], Decimal, list[str]]:
    children: defaultdict[str, list[str]] = defaultdict(list)
    for definition in definitions.values():
        children[definition.parent_total].append(definition.id)
    values: dict[str, _FiscalValue] = {}

    def calculate(row_id: str) -> _FiscalValue:
        if row_id in values:
            return values[row_id]
        definition = definitions[row_id]
        decision = decisions.get(row_id)
        row = FilingRow.model_validate({
            **definition.model_dump(),
            "status": "unknown", "amount": None, "known_amount": ZERO, "signed_effect": None,
            "can_edit": usable and _editable(definition),
            "decision": decision, "source_references": _references(decision),
        })
        known_effect = ZERO
        if isinstance(decision, FilingAmountDecision):
            row.status = "entered" if decision.amount else "confirmed_zero"
            row.amount = row.known_amount = decision.amount
            row.signed_effect = known_effect = _effect(decision.amount, definition)
        elif decision is not None and decision.kind == "not_applicable":
            row.status = "not_applicable"
        elif row_id in children:
            parts = [calculate(child_id) for child_id in children[row_id]]
            known_effect = sum((part.known_effect for part in parts), ZERO)
            row.known_amount = _effect(known_effect, definition)
            row.source_references = list(dict.fromkeys(
                reference for part in parts for reference in part.row.source_references
            ))
            if all(part.row.status != "unknown" for part in parts):
                row.status = "calculated"
                row.amount = row.known_amount
                row.signed_effect = known_effect
        value = _FiscalValue(row, known_effect)
        values[row_id] = value
        return value

    rows = [calculate(row_id).row for row_id in definitions]
    subtotal = sum((
        value.known_effect for row_id, value in values.items()
        if definitions[row_id].parent_total not in definitions
    ), ZERO)
    unknown = [row.id for row in rows if row.status == "unknown" and row.id not in children]
    return rows, subtotal, unknown


async def has_pending_draft_inputs_on_snapshot(
    session: AsyncSession, worksheet: AnnualIncomeTaxWorksheet,
) -> bool:
    """Evaluate the saved open-year filing decisions on an already-projected worksheet."""
    definitions = _fiscal_definitions(worksheet)
    if not definitions:
        return False
    latest = await _latest_revision(session, worksheet.balance_sheet.book_year)
    summary = _summary(latest) if latest is not None else None
    applied = _applied(worksheet, None, summary)
    inputs = _record_inputs(latest) if applied else []
    _, _, unknown = _fiscal_values(
        definitions, _decision_map(inputs), usable=applied,
    )
    return bool(unknown)


def _projection(context: _Context, inputs: list[FilingInput]) -> FilingProjection:
    rows, adjustments, unknown = _fiscal_values(
        context.definitions, _decision_map(inputs), usable=context.usable,
    )
    sheet = context.worksheet.balance_sheet
    equity = sheet.equity_check
    book_profit = equity.book_profit
    indicative_profit = (
        money(book_profit + adjustments) if book_profit is not None and context.usable else None
    )
    checks: list[FilingCheck] = []
    for code, difference, row_ids in (
        ("opening_balance", sheet.opening_totals.difference, [
            row.id for row in sheet.rows
            if row.opening is not None and row.opening.status == "unknown"
        ]),
        ("closing_balance", sheet.closing_totals.difference, [
            row.id for row in sheet.rows
            if row.closing is not None and row.closing.status == "unknown"
        ]),
        ("equity_reconciliation", equity.difference, [
            row_id for row_id, amount in (
                ("capital", equity.opening_equity), ("capital", equity.closing_equity),
                ("owner_contributions", equity.owner_contributions),
                ("owner_drawings", equity.owner_drawings), ("book_profit", book_profit),
            ) if amount is None
        ]),
    ):
        status = "incomplete" if difference is None else "difference" if difference else "balanced"
        checks.append(FilingCheck.model_validate({
            "code": code, "difference": difference, "row_ids": list(dict.fromkeys(row_ids)),
            "status": status,
        }))
    if rows:
        checks.append(FilingCheck(
            code="fiscal_inputs", status="incomplete" if unknown else "complete",
            difference=None, row_ids=unknown,
        ))
    return FilingProjection(
        rows=rows, checks=checks,
        totals=FilingTotals(
            book_profit=book_profit, known_adjustments=adjustments,
            indicative_fiscal_profit=indicative_profit,
            complete_fiscal_profit=indicative_profit if not unknown and rows else None,
            unknown_row_ids=unknown,
        ),
    )


async def read_workspace(
    session: AsyncSession, company_id: UUID, year: int,
    prior_close_reader: book_balance.PriorCloseReader,
) -> FilingWorkspace:
    await book_balance._begin(session, company_id)
    identity = book_balance.identify_book_year(company_id, year)
    context = await _context(session, identity, prior_close_reader)
    latest = _summary(context.latest) if context.latest is not None else None
    applied = _applied(context.worksheet, context.basis.book_version, latest)
    state: FilingState = "unavailable"
    if context.usable:
        if context.mode == "draft":
            state = "draft"
        elif applied:
            state = "revised"
        else:
            closed_history = context.previous_closed_revision is not None or (
                latest is not None and latest.mode == "revise"
            )
            state = "pending_basis_review" if closed_history else "revision_required"
    return FilingWorkspace(
        basis=context.basis, state=state, current_version=context.version,
        applied_version=context.version if applied else None,
        reference_revision=latest if not applied else None,
        previous_closed_revision=context.previous_closed_revision,
        worksheet=context.worksheet,
        projection=_projection(context, _record_inputs(context.latest) if applied else []),
    )


def _reject(
    http_status: int, code: FilingErrorCode, context: _Context | None = None, *,
    version: int = 0, issues: list[FilingIssue] | None = None,
) -> FilingRejected:
    return FilingRejected(http_status, FilingErrorDetail(
        code=code, current_version=context.version if context is not None else version,
        current_basis=context.basis if context is not None else None, issues=issues or [],
    ))


def _compare(context: _Context, body: FilingPreviewCommand) -> None:
    if context.version != body.expected_version:
        raise _reject(409, "version_conflict", context)
    if context.basis.basis_version != body.expected_basis:
        raise _reject(409, "basis_conflict", context)
    if context.mode != body.mode:
        raise _reject(409, "mode_conflict", context)


def _prepare(
    context: _Context, body: FilingPreviewCommand, previous: FilingRevisionSummary | None,
    before_inputs: list[FilingInput],
) -> tuple[list[FilingInput], list[FilingChange]]:
    before = _decision_map(before_inputs)
    # A new edition may give the same identifier a different meaning. Old decisions are
    # visible in the before snapshot and require explicit input to be used on that edition.
    same_edition = previous is not None and previous.basis.edition == context.basis.edition
    after = before.copy() if same_edition else {}
    issues: list[FilingIssue] = []
    seen: set[str] = set()
    for edit in body.edits:
        row_id, decision = edit.row_id, edit.decision
        definition = context.definitions.get(row_id)
        if row_id in seen:
            issues.append(FilingIssue(code="duplicate_row", row_id=row_id))
        elif definition is None or not _editable(definition):
            issues.append(FilingIssue(code="invalid_row", row_id=row_id))
        elif (
            decision is not None and decision.kind == "not_applicable"
            and definition.applicability == "always"
        ):
            issues.append(FilingIssue(code="invalid_applicability", row_id=row_id))
        elif (
            isinstance(decision, FilingAmountDecision) and decision.amount < ZERO
            and definition.sign in {"add", "deduct"}
        ):
            issues.append(FilingIssue(code="invalid_sign", row_id=row_id))
        elif decision is None:
            after.pop(row_id, None)
        elif isinstance(decision, FilingAmountDecision):
            after[row_id] = decision.model_copy(update={
                "amount": money(decision.amount) if decision.amount else ZERO,
            })
        else:
            after[row_id] = decision
        seen.add(row_id)
    changes = [
        FilingChange(row_id=row_id, before=before.get(row_id), after=after.get(row_id))
        for row_id in sorted(before.keys() | after.keys())
        if before.get(row_id) != after.get(row_id)
    ]
    previously_applied = _applied(context.worksheet, context.basis.book_version, previous)
    reviews_unapplied_basis = not previously_applied and (
        context.mode == "revise" or bool(after)
    )
    # An edition change can remove old inputs from the comparison without any draft edit.
    has_edit_changes = bool(body.edits and changes)
    if not has_edit_changes and not reviews_unapplied_basis and not issues:
        issues.append(FilingIssue(code="no_change", row_id=None))
    if issues:
        raise _reject(400, "invalid_filing", context, issues=issues)
    inputs = [
        FilingInput(row_id=row_id, decision=decision) for row_id, decision in sorted(after.items())
    ]
    return inputs, changes


def _review(
    context: _Context, actor_id: UUID, body: FilingPreviewCommand, before: list[FilingInput],
) -> FilingPreview:
    _compare(context, body)
    if context.basis.edition is None:
        raise _reject(400, "edition_unavailable", context)
    if not context.supported_accounting:
        raise _reject(400, "accounting_basis_unavailable", context)
    previous = _summary(context.latest) if context.latest is not None else None
    candidate, changes = _prepare(context, body, previous, before)
    reviewed_parts: list[object] = [
        str(actor_id), context.basis.model_dump(mode="json"),
        body.model_dump(mode="json", include=set(FilingPreviewCommand.model_fields)),
    ]
    if context.previous_closed_revision is not None:
        reviewed_parts.append(context.previous_closed_revision.version)
    payload = income_tax._digest(reviewed_parts)
    token = digest(
        get_auth_secret().encode(), b"jai:m21:filing-preview:v1:" + payload.encode(), "sha256",
    ).hex()
    return FilingPreview(
        basis=context.basis, mode=body.mode, expected_version=body.expected_version,
        previous_basis=previous.basis if previous is not None else None,
        previous_closed_revision=context.previous_closed_revision, changes=changes,
        candidate_inputs=candidate, projection=_projection(context, candidate), preview_token=token,
    )


async def preview(
    session: AsyncSession, company_id: UUID, actor_id: UUID, year: int,
    prior_close_reader: book_balance.PriorCloseReader, body: FilingPreviewCommand,
) -> FilingPreview:
    await book_balance._begin(session, company_id)
    identity = book_balance.identify_book_year(company_id, year)
    context = await _context(session, identity, prior_close_reader)
    return _review(context, actor_id, body, _record_inputs(context.latest))


async def _insert(
    session: AsyncSession, context: _Context, actor_id: UUID, reason: str,
    before: list[FilingInput], reviewed: FilingPreview,
) -> FilingRevisionDetail:
    identity = context.basis.book_year
    # An empty open year may never have opened the accounting screen. Establish its
    # deterministic identity only, with no change to currency or accounting decisions.
    if context.mode == "draft":
        await book_balance.ensure_book_year(session, identity)
    snapshot = _SavedSnapshot(
        before_inputs=before, changes=reviewed.changes, projection=reviewed.projection,
        draft_worksheet=context.worksheet if context.mode == "draft" else None,
        previous_closed_revision=reviewed.previous_closed_revision,
    )
    # The successor slot is derived from the reviewed version. The PK and predecessor FK
    # guarantee one accepted successor, even if the year had no prior filing row to lock.
    previous_basis = reviewed.previous_basis
    statement = insert(Record).values(
        company_id=identity.company_id, book_year_id=identity.id,
        version=reviewed.expected_version + 1,
        previous_version=reviewed.expected_version or None, mode=reviewed.mode,
        close_version=reviewed.basis.book_version.version if reviewed.basis.book_version else None,
        basis=reviewed.basis.model_dump(mode="json"),
        previous_basis=previous_basis.model_dump(mode="json") if previous_basis else None,
        after_inputs=_INPUTS.dump_python(reviewed.candidate_inputs, mode="json"),
        snapshot=snapshot.model_dump(mode="json"), actor_id=actor_id,
        saved_at=datetime.now(UTC), reason=reason,
    ).on_conflict_do_nothing(constraint="pk_income_tax_filing_revision").returning(Record)
    record = (await session.scalars(statement)).one_or_none()
    if record is None:
        raise _ConcurrentSave
    result = FilingRevisionDetail(
        **_summary(record).model_dump(), previous_closed_revision=snapshot.previous_closed_revision,
        before_inputs=before,
        after_inputs=reviewed.candidate_inputs,
        changes=reviewed.changes, worksheet=context.worksheet, projection=reviewed.projection,
    )
    await session.commit()
    return result


async def save(
    session: AsyncSession, company_id: UUID, actor_id: UUID, year: int,
    prior_close_reader: book_balance.PriorCloseReader, body: FilingSaveCommand,
) -> FilingRevisionDetail:
    identity = book_balance.identify_book_year(company_id, year)
    for _ in range(3):
        try:
            await book_balance._begin(session, company_id, write=True)
            context = await _context(session, identity, prior_close_reader, write=True)
            before = _record_inputs(context.latest)
            reviewed = _review(context, actor_id, body, before)
            if not compare_digest(body.preview_token, reviewed.preview_token):
                raise _reject(409, "preview_conflict", context)
            return await _insert(session, context, actor_id, body.reason, before, reviewed)
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) not in {"40001", "40P01"}:
                raise
        except _ConcurrentSave:
            pass
        await session.rollback()
    await book_balance._begin(session, company_id)
    context = await _context(session, identity, prior_close_reader)
    _compare(context, body)
    raise _reject(409, "basis_conflict", context)


async def read_history(session: AsyncSession, company_id: UUID, year: int) -> FilingHistory:
    await book_balance._begin(session, company_id)
    identity = book_balance.identify_book_year(company_id, year)
    records = await session.scalars(
        select(Record).options(defer(Record.snapshot), defer(Record.after_inputs))
        .where(Record.book_year_id == identity.id).order_by(Record.version.desc())
    )
    versions = [_summary(record) for record in records]
    return FilingHistory(
        book_year=identity, current_version=versions[0].version if versions else 0,
        versions=versions,
    )


async def read_revision(
    session: AsyncSession, company_id: UUID, year: int, version: int,
) -> FilingRevisionDetail:
    await book_balance._begin(session, company_id)
    identity = book_balance.identify_book_year(company_id, year)
    record = await session.scalar(select(Record).where(
        Record.book_year_id == identity.id, Record.version == version,
    ))
    if record is None:
        current = await session.scalar(select(Record.version).where(
            Record.book_year_id == identity.id,
        ).order_by(Record.version.desc()).limit(1))
        raise _reject(404, "revision_not_found", version=current or 0)
    snapshot = _SavedSnapshot.model_validate(record.snapshot)
    summary = _summary(record)
    previous_closed_revision = snapshot.previous_closed_revision
    if record.close_version is None:
        assert snapshot.draft_worksheet is not None
        worksheet = snapshot.draft_worksheet
    else:
        _, worksheet = await read_frozen_worksheet_on_snapshot(
            session, identity, record.close_version,
        )
        if (
            "previous_closed_revision" not in snapshot.model_fields_set
            and summary.previous_basis is not None and summary.previous_basis.work_state == "open"
        ):
            # Recover the as-filed reference for older snapshots from the immutable chain.
            previous_closed_revision = await _previous_closed_revision_before(
                session, identity, summary.previous_version,
            )
    return FilingRevisionDetail(
        **summary.model_dump(), previous_closed_revision=previous_closed_revision,
        before_inputs=snapshot.before_inputs,
        changes=snapshot.changes,
        after_inputs=_record_inputs(record), worksheet=worksheet, projection=snapshot.projection,
    )
