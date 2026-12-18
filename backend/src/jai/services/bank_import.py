"""Statement intake and candidate review without posting bank facts."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from typing import Literal
from uuid import UUID, uuid4

from pydantic import TypeAdapter
from sqlalchemy import Select, and_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from jai.db import get_session_maker, set_rls_company
from jai.models.bank import BankSource
from jai.models.bank_import import (
    BankCsvMappingRevision,
    BankImport,
    BankImportFile,
    BankImportRevision,
    BankImportStatementRevision,
    BankPdfPageAttempt,
)
from jai.models.bank_posting import BankImportConfirmation
from jai.schemas.bank_import import (
    BankCandidateRead,
    BankCsvConfirmationRead,
    BankCsvConfirmationRequest,
    BankCsvDelimiter,
    BankCsvErrorDetail,
    BankCsvInspectionRead,
    BankCsvMapping,
    BankCsvMappingConflictDetail,
    BankCsvMappingRead,
    BankCsvPreviewRequest,
    BankCsvSuggestionRead,
    BankCsvSuggestionRequest,
    BankImportConflictDetail,
    BankImportFileRead,
    BankImportListRead,
    BankImportPreviewRead,
    BankImportRevisionRequest,
    BankImportStatus,
    BankImportSummaryRead,
    BankImportUploadRead,
    BankMissingReviewField,
    BankPdfPageAttemptRead,
    BankPdfPageFailure,
    BankPdfPageRead,
    BankPdfPreviewRead,
    BankReviewCompleteness,
    BankReviewDiagnostic,
    BankStatementFormat,
    BankStatementGroupRead,
    BankStatementGroupRevision,
)
from jai.schemas.setting import SETTING_KEY_AI
from jai.services import ai, bank_camt, bank_csv, bank_pdf, book_guard
from jai.services.settings import lock_global_setting
from jai.services.storage import Storage

logger = logging.getLogger(__name__)
_NAMESPACE = "bank-statements"
_DIGEST_LOCK = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))")
_UPLOAD_TYPES: dict[str, tuple[BankStatementFormat, str, frozenset[str]]] = {
    ".xml": ("CAMT", "application/xml", frozenset({"application/xml", "text/xml", "text/plain"})),
    ".csv": (
        "CSV",
        "text/csv",
        frozenset({"text/csv", "text/plain", "application/csv", "application/vnd.ms-excel"}),
    ),
    ".pdf": ("PDF", "application/pdf", frozenset({"application/pdf"})),
}
_DIAGNOSTICS = TypeAdapter(list[BankReviewDiagnostic])
_IMPORT_STATUS: TypeAdapter[BankImportStatus] = TypeAdapter(BankImportStatus)
_COMPLETENESS: TypeAdapter[BankReviewCompleteness] = TypeAdapter(BankReviewCompleteness)
_PDF_ATTEMPT_LEASE = timedelta(minutes=3)
_PDF_MANUAL_RETRY_POLL_SECONDS = 0.25
_PDF_RETRYABLE = {"PENDING", "FAILED", "SUGGESTED"}
_PDF_CONTEXT_FIELDS = {
    "account_identifier", "currency", "coverage_start", "coverage_end",
    "opening_balance", "closing_balance",
}
_PDF_REVIEWED_CONTEXT = "reviewed_context_fields"
_PDF_UPLOAD_SCANS = "upload_scanned_pages"
_PDF_SOURCE_MISMATCH = "BANK_PDF_REPORTED_SOURCE_MISMATCH"

type _Record = tuple[BankImport, BankImportFile, BankImportRevision, BankImportConfirmation | None]
type _UploadError = Literal[
    "BANK_IMPORT_EMPTY_FILE", "BANK_IMPORT_FILE_TOO_LARGE", "BANK_IMPORT_FORMAT"
]
type _Operation = Literal["UPLOAD", "EXTRACTION", "OWNER_REVISION", "DISCARD"]


class BankImportNotFound(LookupError):
    pass


class _PdfAttemptSuperseded(Exception):
    pass


class BankImportUploadRejected(ValueError):
    def __init__(self, code: _UploadError, status_code: int) -> None:
        self.code = code
        self.status_code = status_code


class BankImportConflict(ValueError):
    def __init__(self, detail: BankImportConflictDetail) -> None:
        self.detail = detail


class BankImportCoverageOrder(ValueError):
    pass


class BankCamtSourceMismatch(ValueError):
    pass


class BankCsvSourceMismatch(ValueError):
    pass


class BankCsvConflict(ValueError):
    def __init__(self, detail: BankCsvMappingConflictDetail) -> None:
        self.detail = detail


class BankCsvReviewError(ValueError):
    def __init__(self, detail: BankCsvErrorDetail) -> None:
        self.detail = detail


class BankPdfPageError(ValueError):
    def __init__(
        self,
        code: Literal[
            "BANK_PDF_PAGE_NOT_FOUND", "BANK_PDF_PAGE_NOT_RETRYABLE", "BANK_PDF_PAGE_NOT_SUGGESTED",
            "BANK_PDF_SOURCE_MISMATCH",
        ],
        status_code: int,
    ) -> None:
        self.code = code
        self.status_code = status_code


@dataclass(frozen=True)
class BankStatementUpload:
    content: bytes
    filename: str
    content_type: str


def _validate_upload(
    upload: BankStatementUpload, max_bytes: int
) -> tuple[str, BankStatementFormat, str]:
    if len(upload.content) > max_bytes:
        raise BankImportUploadRejected("BANK_IMPORT_FILE_TOO_LARGE", 413)
    if not upload.content or not upload.content.strip():
        raise BankImportUploadRejected("BANK_IMPORT_EMPTY_FILE", 400)

    filename = re.sub(
        r"[\x00-\x1f\x7f-\x9f]", "", upload.filename.replace("\\", "/").split("/")[-1]
    )
    extension = PurePosixPath(filename).suffix.lower()
    mime = upload.content_type.split(";", 1)[0].strip().lower()
    if extension not in _UPLOAD_TYPES:
        raise BankImportUploadRejected("BANK_IMPORT_FORMAT", 415)
    format_name, canonical_type, compatible = _UPLOAD_TYPES[extension]
    if mime not in compatible and mime not in {"", "application/octet-stream"}:
        raise BankImportUploadRejected("BANK_IMPORT_FORMAT", 415)

    # Minimal transport checks. Format versions, encodings, XML structure and
    # transaction extraction are determined by the later format-specific parsers.
    content = upload.content.removeprefix(b"\xef\xbb\xbf").lstrip()
    match format_name:
        case "PDF":
            valid = upload.content.startswith(b"%PDF-")
        case "CAMT":
            if content.startswith((b"\xff\xfe", b"\xfe\xff")):
                content = content[:256].decode("utf-16", errors="ignore").lstrip().encode()
            valid = content.startswith(b"<") and not content.lower().startswith(
                (b"<!doctype html", b"<html", b"<svg")
            )
        case "CSV":
            valid = b"\x00" not in content and not content.startswith(
                (b"<", b"%PDF-", b"PK\x03\x04", b"\x89PNG")
            )
    if not valid:
        raise BankImportUploadRejected("BANK_IMPORT_FORMAT", 415)
    return filename, format_name, canonical_type


async def _require_sources(session: AsyncSession, source_ids: set[UUID]) -> dict[UUID, str]:
    if not source_ids:
        return {}
    visible = await session.execute(
        select(BankSource.id, BankSource.iban).where(BankSource.id.in_(source_ids))
    )
    sources = {source_id: iban for source_id, iban in visible.tuples()}
    if sources.keys() != source_ids:
        raise BankImportNotFound("Bank source not found.")
    return sources


def _records() -> Select[
    tuple[BankImport, BankImportFile, BankImportRevision, BankImportConfirmation]
]:
    earlier = aliased(BankImportRevision)
    latest_version = (
        select(earlier.version)
        .where(earlier.company_id == BankImport.company_id, earlier.import_id == BankImport.id)
        .order_by(earlier.version.desc())
        .limit(1)
        .correlate(BankImport)
        .scalar_subquery()
    )
    return (
        select(BankImport, BankImportFile, BankImportRevision, BankImportConfirmation)
        .join(
            BankImportFile,
            and_(
                BankImportFile.company_id == BankImport.company_id,
                BankImportFile.import_id == BankImport.id,
            ),
        )
        .join(
            BankImportRevision,
            and_(
                BankImportRevision.company_id == BankImport.company_id,
                BankImportRevision.import_id == BankImport.id,
                BankImportRevision.version == latest_version,
            ),
        )
        .outerjoin(
            BankImportConfirmation,
            and_(
                BankImportConfirmation.company_id == BankImport.company_id,
                BankImportConfirmation.import_id == BankImport.id,
            ),
        )
    )


async def _record(session: AsyncSession, import_id: UUID) -> _Record:
    result = await session.execute(_records().where(BankImport.id == import_id))
    record = result.tuples().one_or_none()
    if record is None:
        raise BankImportNotFound("Bank import not found.")
    return record


async def _lock_parent(session: AsyncSession, import_id: UUID) -> None:
    # All writers lock the same immutable parent before selecting the current
    # append-only version, so they never publish two successors of one review.
    locked = await session.scalar(
        select(BankImport.id).where(BankImport.id == import_id).with_for_update()
    )
    if locked is None:
        raise BankImportNotFound("Bank import not found.")


async def _lock_review(session: AsyncSession, import_id: UUID, expected_version: int) -> _Record:
    await _lock_parent(session, import_id)
    record = await _record(session, import_id)
    _require_current_review(record, expected_version)
    return record


def _require_current_review(record: _Record, expected_version: int) -> None:
    revision = record[2]
    status = _record_status(record)
    code: Literal["BANK_IMPORT_VERSION_CONFLICT", "BANK_IMPORT_NOT_EDITABLE"]
    if revision.version != expected_version:
        code = "BANK_IMPORT_VERSION_CONFLICT"
    elif status in {"DISCARDED", "CONFIRMED"}:
        code = "BANK_IMPORT_NOT_EDITABLE"
    else:
        return
    raise BankImportConflict(
        BankImportConflictDetail(
            code=code,
            current_review_version=revision.version,
            status=status,
        )
    )


def _record_status(record: _Record) -> BankImportStatus:
    if record[3] is not None:
        return "CONFIRMED"
    return _IMPORT_STATUS.validate_python(record[2].status)


def _summary(record: _Record) -> BankImportSummaryRead:
    item, file, review, _ = record
    return BankImportSummaryRead(
        id=item.id,
        file=BankImportFileRead.model_validate(
            {
                "id": file.id,
                "filename": file.filename,
                "format": file.format,
                "content_type": file.content_type,
                "size_bytes": file.size_bytes,
                "sha256": item.sha256,
            }
        ),
        source_id=item.source_id,
        status=_record_status(record),
        review_version=review.version,
        completeness=_COMPLETENESS.validate_python(review.completeness),
        created_at=item.created_at,
    )


def _has_blocker(diagnostics: list[BankReviewDiagnostic]) -> bool:
    return any(issue.severity == "BLOCKING" for issue in diagnostics)


def _group_completeness(statement: BankStatementGroupRead) -> BankReviewCompleteness:
    # This is readiness of the available evidence for review. The booking-date
    # evidence, overlaps and balance-chain reconciliation belong to confirmation.
    if statement.completeness == "PENDING":
        return "PENDING"
    extraction_complete = statement.extraction_complete
    if extraction_complete is None:
        extraction_complete = statement.completeness == "COMPLETE"
    return (
        "COMPLETE"
        if (
            extraction_complete
            and statement.source_id is not None
            and statement.currency == "EUR"
            and statement.coverage_start is not None
            and statement.coverage_end is not None
            and statement.coverage_start <= statement.coverage_end
            and statement.opening_balance is not None
            and statement.closing_balance is not None
            and not _has_blocker(statement.diagnostics)
            and all(row.amount is not None for row in statement.candidates)
        )
        else "INCOMPLETE"
    )


def _review_evidence(
    diagnostics: list[BankReviewDiagnostic],
    statements: list[BankStatementGroupRead],
    *,
    extracting: bool = False,
) -> tuple[list[BankReviewDiagnostic], list[BankStatementGroupRead]]:
    groups = {statement.id: statement for statement in statements}
    candidates = {
        (statement.id, candidate.id): candidate
        for statement in statements
        for candidate in statement.candidates
    }

    def active(
        issues: list[BankReviewDiagnostic], group_id: UUID | None = None
    ) -> list[BankReviewDiagnostic]:
        remaining = []
        for issue in issues:
            target = issue.missing_field
            if (
                issue.severity == "BLOCKING"
                and target is not None
                and (group_id is None or group_id == target.statement_id)
            ):
                if target.candidate_id is not None:
                    row = candidates.get((target.statement_id, target.candidate_id))
                    has_value = row is not None and getattr(row, target.field) is not None
                else:
                    group = groups.get(target.statement_id)
                    has_value = group is not None and getattr(group, target.field) is not None
                if has_value:
                    if extracting:
                        raise ValueError("Extraction reported a missing field that has a value.")
                    continue
            remaining.append(issue)
        return remaining

    # The source diagnostics remain in each immutable snapshot. A blocking
    # missing-value diagnostic is active whenever its exact target is missing.
    reviewed = []
    for statement in statements:
        issues = active(statement.diagnostics, statement.id)
        if statement.camt is not None and statement.source_id is None:
            issues.append(bank_camt.source_required(statement))
        current = bank_camt.review_balances(statement.model_copy(update={"diagnostics": issues}))
        current = bank_csv.review_group(current)
        reviewed.append(current.model_copy(update={"completeness": _group_completeness(current)}))
    return active(diagnostics), reviewed


async def _stored_statements(
    session: AsyncSession, record: _Record, *, original_pdf: bool = False
) -> list[BankStatementGroupRead]:
    _, _, review, _ = record
    # The first statement snapshot retains the printed fields before any edits.
    version = (
        select(BankImportStatementRevision.version)
        .where(BankImportStatementRevision.import_id == review.import_id)
        .order_by(BankImportStatementRevision.version)
        .limit(1)
        .correlate(None)
        .scalar_subquery()
        if original_pdf
        else review.version
    )
    rows = await session.scalars(
        select(BankImportStatementRevision)
        .where(
            BankImportStatementRevision.import_id == review.import_id,
            BankImportStatementRevision.version == version,
        )
        .order_by(BankImportStatementRevision.position)
    )
    return [
        BankStatementGroupRead.model_validate(
            {
                **row.observations,
                "id": row.statement_id,
                "source_id": row.source_id,
            }
        )
        for row in rows
    ]


def _with_input_guidance(group: BankStatementGroupRead) -> BankStatementGroupRead:
    issues = list(group.diagnostics)
    targets = {
        (issue.missing_field.field, issue.missing_field.candidate_id)
        for issue in issues
        if issue.missing_field is not None and issue.missing_field.statement_id == group.id
    }
    csv_dates = {
        issue.location.row: index
        for index, issue in enumerate(issues)
        if issue.code == "BANK_CSV_BOOKING_DATE_REQUIRED" and issue.location is not None
    }
    booking_targets = {
        (location.kind, location.row, location.xml_path): row.id
        for row in group.candidates
        for location in (
            row.source_location,
            *(
                observation.source_location
                for observation in row.date_observations
                if observation.meaning == "BOOKING" and observation.source_location is not None
            ),
        )
    }
    for index, issue in enumerate(issues):
        if issue.code not in {
            "BANK_CAMT_BOOKING_OUTSIDE_COVERAGE", "BANK_CSV_BOOKING_OUTSIDE_COVERAGE",
        } or issue.location is None:
            continue
        location = issue.location
        candidate_id = booking_targets.get((location.kind, location.row, location.xml_path))
        if candidate_id is not None:
            issues[index] = issue.model_copy(update={"review_target": BankMissingReviewField(
                statement_id=group.id, field="booking_date", candidate_id=candidate_id,
            )})

    def missing(
        field: Literal[
            "source_id", "coverage_start", "coverage_end", "opening_balance", "closing_balance",
            "amount", "booking_date",
        ],
        row: BankCandidateRead | None = None,
    ) -> None:
        candidate_id = row.id if row else None
        if getattr(row or group, field) is not None or (field, candidate_id) in targets:
            return
        location = row.source_location if row else group.source_location
        target = BankMissingReviewField(
            statement_id=group.id, field=field, candidate_id=candidate_id,
        )
        if field == "booking_date" and location is not None:
            if (index := csv_dates.get(location.row)) is not None:
                issues[index] = issues[index].model_copy(update={"missing_field": target})
                return
        issues.append(BankReviewDiagnostic(
            code="BANK_IMPORT_MISSING_INPUT",
            severity="BLOCKING",
            message=f"Verify the missing statement field {field}.",
            location=location,
            missing_field=target,
        ))

    for field in (
        "source_id", "coverage_start", "coverage_end", "opening_balance", "closing_balance",
    ):
        missing(field)
    for row in group.candidates:
        missing("amount", row)
        if group.csv is not None or group.camt is not None:
            missing("booking_date", row)
    return group.model_copy(update={"diagnostics": issues})


def _preview(
    record: _Record,
    diagnostics: list[BankReviewDiagnostic],
    statements: list[BankStatementGroupRead],
) -> BankImportPreviewRead:
    pdf = _stored_pdf(record[2])
    return BankImportPreviewRead(
        **_summary(record).model_dump(),
        diagnostics=diagnostics,
        statements=(
            statements if pdf is not None and pdf.summary_only else [
                _with_input_guidance(group) for group in statements
            ]
        ),
        pdf=pdf,
    )


def _stored_pdf(review: BankImportRevision) -> BankPdfPreviewRead | None:
    return BankPdfPreviewRead.model_validate(review.pdf_preview) if review.pdf_preview else None


def _pdf_reviewed_context(review: BankImportRevision) -> set[str]:
    payload = (review.pdf_preview or {}).get(_PDF_REVIEWED_CONTEXT)
    if not isinstance(payload, list):
        return set()
    return {field for field in payload if isinstance(field, str)}


def _pdf_upload_scans(review: BankImportRevision) -> frozenset[int]:
    payload = (review.pdf_preview or {}).get(_PDF_UPLOAD_SCANS)
    if not isinstance(payload, list):
        return frozenset()
    return frozenset(page for page in payload if type(page) is int)


async def _append_review(
    session: AsyncSession,
    item: BankImport,
    version: int,
    operation: _Operation,
    status: BankImportStatus,
    completeness: BankReviewCompleteness,
    diagnostics: list[BankReviewDiagnostic],
    statements: list[BankStatementGroupRead],
    *,
    actor_id: UUID | None = None,
    reason: str | None = None,
    pdf: BankPdfPreviewRead | None = None,
    pdf_reviewed_context: set[str] | None = None,
    pdf_upload_scans: frozenset[int] = frozenset(),
) -> BankImportRevision:
    pdf_data = pdf.model_dump(mode="json") if pdf is not None else None
    if pdf_data is not None and pdf_reviewed_context:
        # Persist explicit edits (including a cleared field) beside the PDF
        # snapshot. The public preview only exposes its declared fields.
        pdf_data[_PDF_REVIEWED_CONTEXT] = sorted(pdf_reviewed_context)
    if pdf_data is not None and pdf_upload_scans:
        pdf_data[_PDF_UPLOAD_SCANS] = sorted(pdf_upload_scans)
    review = BankImportRevision(
        company_id=item.company_id,
        import_id=item.id,
        version=version,
        statement_count=len(statements),
        operation=operation,
        status=status,
        completeness=completeness,
        diagnostics=[diagnostic.model_dump(mode="json") for diagnostic in diagnostics],
        pdf_preview=pdf_data,
        actor_id=actor_id,
        reason=reason,
    )
    session.add(review)
    await session.flush()
    session.add_all(
        BankImportStatementRevision(
            company_id=item.company_id,
            import_id=item.id,
            version=version,
            statement_id=statement.id,
            source_id=statement.source_id,
            position=position,
            observations=statement.model_dump(mode="json", exclude={"id", "source_id"}),
        )
        for position, statement in enumerate(statements)
    )
    return review


async def _compensate_upload(
    session: AsyncSession,
    company_id: UUID,
    lock_key: str,
    storage: Storage,
    storage_key: str | None,
) -> None:
    try:
        await session.rollback()
    except BaseException:
        logger.warning("Could not roll back bank statement intake session", exc_info=True)

    if storage_key is None:
        return
    try:
        # COMMIT may have succeeded, and a retry can claim this key once the
        # original transaction releases the lock. Check under the same lock.
        async with session.begin():
            await session.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
            await set_rls_company(session, company_id)
            await session.execute(_DIGEST_LOCK, {"key": lock_key})
            registered = await session.scalar(
                select(BankImportFile.id).where(BankImportFile.storage_key == storage_key)
            )
            if registered is None:
                storage.delete(storage_key)
    except BaseException:
        logger.warning("Could not complete bank statement intake compensation", exc_info=True)


async def _publish_camt_upload(
    session: AsyncSession, record: _Record, content: bytes
) -> BankImportSummaryRead:
    parsed = await asyncio.to_thread(bank_camt.extract, content)
    ibans = {
        group.id: group.camt.account_iban
        for group in parsed.statements
        if group.camt is not None and group.camt.account_iban is not None
    }
    source_by_iban: dict[str, UUID] = {}
    if ibans:
        sources = await session.execute(
            select(BankSource.iban, BankSource.id).where(BankSource.iban.in_(set(ibans.values())))
        )
        source_by_iban = {iban: source_id for iban, source_id in sources.tuples()}
    statements = [
        statement.model_copy(update={"source_id": source_by_iban.get(ibans.get(statement.id, ""))})
        for statement in parsed.statements
    ]
    selected = record[0].source_id
    if (
        selected is not None
        and statements
        and all(item.source_id != selected for item in statements)
    ):
        parsed.diagnostics.append(
            BankReviewDiagnostic(
                code="BANK_CAMT_SOURCE_SELECTION_MISMATCH",
                severity="WARNING",
                message="The upload source does not match a reported account IBAN in this file.",
            )
        )
    preview = await _write_review(session, record, "EXTRACTION", parsed.diagnostics, statements)
    return BankImportSummaryRead.model_validate(
        preview.model_dump(include=set(BankImportSummaryRead.model_fields))
    )


async def _publish_pdf_upload(
    session: AsyncSession, record: _Record, content: bytes
) -> BankImportPreviewRead:
    parsed = await asyncio.to_thread(bank_pdf.extract, content)
    parsed = await bank_pdf.inspect_scans(content, parsed)
    pdf = parsed.preview
    if _has_pending_pdf(pdf) and not (
        await ai._get_ai_config(session, bypass_cache=True)
    ).bank_pdf_fallback_enabled:
        pdf = bank_pdf.progress(
            [
                page.model_copy(update={"status": "FAILED", "failure": "FALLBACK_DISABLED"})
                if page.status == "PENDING"
                else page
                for page in pdf.pages
            ],
            has_rows=any(statement.candidates for statement in parsed.statements),
        )
    statements = []
    for statement in parsed.statements:
        if iban := bank_pdf.reported_iban(statement.account_identifier):
            source_id = await session.scalar(
                select(BankSource.id).where(BankSource.iban == iban)
            )
            if record[0].source_id is not None and record[0].source_id != source_id:
                parsed.diagnostics.append(
                    BankReviewDiagnostic(
                        code="BANK_PDF_SOURCE_SELECTION_MISMATCH",
                        severity="WARNING",
                        message="The upload source does not match the account reported in the PDF.",
                    )
                )
        else:
            source_id = record[0].source_id
        statements.append(statement.model_copy(update={"source_id": source_id}))
    return await _write_review(
        session, record, "EXTRACTION", parsed.diagnostics, statements, pdf=pdf,
        pdf_upload_scans=parsed.scanned_pages,
    )


def _has_pending_pdf(pdf: BankPdfPreviewRead | None) -> bool:
    return pdf is not None and any(page.status == "PENDING" for page in pdf.pages)


async def upload_statement(
    session: AsyncSession,
    company_id: UUID,
    actor_id: UUID,
    source_id: UUID | None,
    upload: BankStatementUpload,
    max_bytes: int,
    storage: Storage,
) -> tuple[BankImportUploadRead, bool]:
    filename, format_name, content_type = _validate_upload(upload, max_bytes)
    digest = hashlib.sha256(upload.content).hexdigest()
    lock_key = f"{_NAMESPACE}:{company_id}:{digest}"
    storage_key = None
    try:
        await book_guard.begin_write(session, company_id)
        if source_id is not None:
            await _require_sources(session, {source_id})
        await session.execute(_DIGEST_LOCK, {"key": lock_key})
        item = await session.scalar(
            insert(BankImport)
            .values(
                id=uuid4(),
                company_id=company_id,
                source_id=source_id,
                sha256=digest,
                created_by=actor_id,
            )
            .on_conflict_do_nothing(constraint="uq_bank_import_digest")
            .returning(BankImport)
        )
        if item is None:
            # A fresh SELECT sees the winning import, file and initial review together.
            result = await session.execute(_records().where(BankImport.sha256 == digest))
            record: _Record = result.tuples().one()
            summary = _summary(record)
            pdf = _stored_pdf(record[2])
            if record[1].format in {"CAMT", "PDF"} and record[2].status == "PENDING_EXTRACTION":
                # Upgrade originals that were uploaded before format extraction shipped.
                await _lock_parent(session, record[0].id)
                record = await _record(session, record[0].id)
                if record[2].status == "PENDING_EXTRACTION":
                    if record[1].format == "CAMT":
                        summary = await _publish_camt_upload(session, record, upload.content)
                    else:
                        preview = await _publish_pdf_upload(session, record, upload.content)
                        summary = BankImportSummaryRead.model_validate(preview.model_dump())
                        pdf = preview.pdf
                else:
                    summary = _summary(record)
                    pdf = _stored_pdf(record[2])
            await session.commit()
            return BankImportUploadRead(item=summary, duplicate=True), (
                summary.status == "NEEDS_REVIEW" and _has_pending_pdf(pdf)
            )

        # No committed import exists for this digest. The lock lets a retry
        # reclaim the same LocalStorage key if verification was unavailable.
        relative_key = f"{company_id}/{digest}"
        storage_key = f"{_NAMESPACE}/{relative_key}"
        try:
            retained = storage.open(storage_key)
        except FileNotFoundError:
            retained = None
        if retained != upload.content:
            storage_key = storage.save(_NAMESPACE, relative_key, upload.content, content_type)
        file = BankImportFile(
            company_id=company_id,
            import_id=item.id,
            id=uuid4(),
            filename=filename,
            format=format_name,
            content_type=content_type,
            size_bytes=len(upload.content),
            storage_key=storage_key,
        )
        session.add(file)
        review = await _append_review(
            session, item, 1, "UPLOAD", "PENDING_EXTRACTION", "PENDING", [], [], actor_id=actor_id
        )
        record = (item, file, review, None)
        pdf = None
        if format_name == "CAMT":
            summary = await _publish_camt_upload(session, record, upload.content)
        elif format_name == "PDF":
            preview = await _publish_pdf_upload(session, record, upload.content)
            summary = BankImportSummaryRead.model_validate(preview.model_dump())
            pdf = preview.pdf
        else:
            summary = _summary(record)
        await session.commit()
        return BankImportUploadRead(item=summary, duplicate=False), _has_pending_pdf(pdf)
    except BaseException:
        await _compensate_upload(session, company_id, lock_key, storage, storage_key)
        raise


async def list_imports(session: AsyncSession, company_id: UUID) -> BankImportListRead:
    await set_rls_company(session, company_id)
    result = await session.execute(_records().order_by(BankImport.created_at.desc(), BankImport.id))
    return BankImportListRead(items=[_summary(record) for record in result.tuples()])


async def read_pending_reviews(session: AsyncSession) -> list[BankImportPreviewRead]:
    """Read existing intake reviews inside the caller's company snapshot."""
    records = await session.execute(_records().where(
        BankImportConfirmation.import_id.is_(None), BankImportRevision.status != "DISCARDED",
    ).order_by(BankImport.id))
    return [await _read_preview(session, record) for record in records.tuples()]


async def get_preview(
    session: AsyncSession,
    company_id: UUID,
    import_id: UUID,
    storage: Storage,
) -> tuple[BankImportPreviewRead, bool]:
    await set_rls_company(session, company_id)
    record = await _record(session, import_id)
    if record[1].format == "PDF" and record[2].status == "PENDING_EXTRACTION":
        await book_guard.begin_write(session, company_id)
        await _lock_parent(session, import_id)
        record = await _record(session, import_id)
        if record[2].status == "PENDING_EXTRACTION":
            preview = await _publish_pdf_upload(session, record, _open_file(record[1], storage))
            await session.commit()
            return preview, _has_pending_pdf(preview.pdf)
    return await _read_preview(session, record), False


async def _read_preview(session: AsyncSession, record: _Record) -> BankImportPreviewRead:
    # Statement snapshots are immutable, so the version from the first query
    # remains a consistent preview even if a new review commits before this read.
    diagnostics, statements = _review_evidence(
        _DIAGNOSTICS.validate_python(record[2].diagnostics),
        await _stored_statements(session, record),
    )
    preview = _preview(record, diagnostics, statements)
    if preview.pdf is not None and preview.status not in {"DISCARDED", "CONFIRMED"}:
        preview.pdf.pages = await _pdf_pages_during_retry(session, record, preview.pdf)
    if preview.status in {"READY", "NEEDS_REVIEW"} and any(group.csv for group in statements):
        status, completeness = _review_state(diagnostics, statements)
        return preview.model_copy(update={"status": status, "completeness": completeness})
    return preview


async def open_original(
    session: AsyncSession, company_id: UUID, import_id: UUID, storage: Storage
) -> tuple[str, bytes]:
    await set_rls_company(session, company_id)
    file = await session.scalar(select(BankImportFile).where(BankImportFile.import_id == import_id))
    if file is None:
        raise BankImportNotFound("Bank import not found.")
    return file.filename, _open_file(file, storage)


def original_matches(content: bytes, size_bytes: int, sha256: str) -> bool:
    return len(content) == size_bytes and hashlib.sha256(content).hexdigest() == sha256


def _open_file(file: BankImportFile, storage: Storage) -> bytes:
    try:
        return storage.open(file.storage_key)
    except FileNotFoundError as exc:
        raise BankImportNotFound("Bank statement original not found.") from exc


async def _write_review(
    session: AsyncSession,
    record: _Record,
    operation: Literal["EXTRACTION", "OWNER_REVISION", "DISCARD"],
    diagnostics: list[BankReviewDiagnostic],
    statements: list[BankStatementGroupRead],
    *,
    actor_id: UUID | None = None,
    reason: str | None = None,
    pdf: BankPdfPreviewRead | None = None,
    pdf_context_edits: set[str] | None = None,
    pdf_upload_scans: frozenset[int] = frozenset(),
) -> BankImportPreviewRead:
    item, file, current, _ = record
    reviewed_fields = _pdf_reviewed_context(current) | (pdf_context_edits or set())
    if pdf is not None:
        # When any writer advances the generation, other in-flight retries
        # become stale. Persist the hidden state so their old suggestions
        # cannot reappear when the new generation has no live attempt yet.
        pdf = bank_pdf.progress(
            await _pdf_pages_during_retry(session, record, pdf, advancing=True),
            has_rows=any(statement.candidates for statement in statements),
        )
        statements = [
            bank_pdf.review_pages(pdf, statement, reviewed_fields=reviewed_fields)
            for statement in statements
        ]
    active_diagnostics, reviewed_statements = _review_evidence(
        diagnostics, statements, extracting=operation == "EXTRACTION"
    )

    if operation == "DISCARD":
        status: BankImportStatus = "DISCARDED"
        completeness: BankReviewCompleteness = _COMPLETENESS.validate_python(current.completeness)
    else:
        status, completeness = _review_state(active_diagnostics, reviewed_statements)

    revision = await _append_review(
        session,
        item,
        current.version + 1,
        operation,
        status,
        completeness,
        diagnostics,
        statements,
        actor_id=actor_id,
        reason=reason,
        pdf=pdf,
        pdf_reviewed_context=reviewed_fields,
        pdf_upload_scans=_pdf_upload_scans(current) | pdf_upload_scans,
    )
    return _preview((item, file, revision, None), active_diagnostics, reviewed_statements)


def _review_state(
    diagnostics: list[BankReviewDiagnostic], statements: list[BankStatementGroupRead]
) -> tuple[BankImportStatus, BankReviewCompleteness]:
    if (
        statements
        and not _has_blocker(diagnostics)
        and all(statement.completeness == "COMPLETE" for statement in statements)
    ):
        return "READY", "COMPLETE"
    return "NEEDS_REVIEW", "INCOMPLETE"


def _active_pdf_attempts(record: _Record) -> Select[tuple[BankPdfPageAttempt]]:
    return select(BankPdfPageAttempt).where(
        BankPdfPageAttempt.import_id == record[0].id,
        BankPdfPageAttempt.review_version == record[2].version,
        BankPdfPageAttempt.finished_at.is_(None),
    )


def _pdf_attempt_read(attempt: BankPdfPageAttempt) -> BankPdfPageAttemptRead:
    return BankPdfPageAttemptRead.model_validate(
        attempt,
        from_attributes=True,
    )


async def _pdf_pages_during_retry(
    session: AsyncSession, record: _Record, pdf: BankPdfPreviewRead, *, advancing: bool = False
) -> list[BankPdfPageRead]:
    active = await session.scalars(_active_pdf_attempts(record))
    by_page = {}
    for attempt in active:
        by_page[attempt.page_number] = None if advancing else _pdf_attempt_read(attempt)
        if advancing:
            attempt.finished_at = datetime.now(UTC)
            attempt.outcome = "STALE"
    return [
        page.model_copy(update={
            "status": "PENDING",
            "failure": None,
            "suggestions": [],
            "attempt": by_page[page.page_number],
        })
        if page.page_number in by_page
        else page
        for page in pdf.pages
    ]


def _pdf_page(record: _Record, page_number: int) -> tuple[BankPdfPreviewRead, BankPdfPageRead]:
    pdf = _stored_pdf(record[2])
    if pdf is None or page_number > pdf.total_pages:
        raise BankPdfPageError("BANK_PDF_PAGE_NOT_FOUND", 404)
    return pdf, pdf.pages[page_number - 1]


def _replace_pdf_page(pdf: BankPdfPreviewRead, page: BankPdfPageRead) -> BankPdfPreviewRead:
    pages = list(pdf.pages)
    pages[page.page_number - 1] = page
    return pdf.model_copy(update={"pages": pages})


async def _refresh_pdf_context(
    session: AsyncSession,
    review: BankImportRevision,
    before: BankPdfPreviewRead,
    after: BankPdfPreviewRead,
    statement: BankStatementGroupRead,
) -> BankStatementGroupRead:
    previous = bank_pdf.reported_statement(before.pages, [])
    reported = bank_pdf.reported_statement(after.pages, [])
    reviewed = _pdf_reviewed_context(review)
    additions = {
        field: value
        for field in _PDF_CONTEXT_FIELDS - reviewed
        if (value := getattr(reported, field)) is not None
        and getattr(previous, field) is None
        and (
            getattr(statement, field) is None
            or field == "currency" and bank_pdf.reported_currency(statement.currency) is None
        )
    }
    diagnostics = [
        item for item in statement.diagnostics if not item.code.startswith("BANK_PDF_REPORTED_")
    ]
    if iban := bank_pdf.reported_iban(reported.account_identifier):
        source_id = await session.scalar(select(BankSource.id).where(BankSource.iban == iban))
        if (
            statement.source_id is None
            and "source_id" not in reviewed
            and bank_pdf.reported_iban(previous.account_identifier) is None
        ):
            additions["source_id"] = source_id
        elif statement.source_id is not None and statement.source_id != source_id:
            diagnostics.append(bank_pdf.issue(
                _PDF_SOURCE_MISMATCH,
                "The reviewed source differs from the IBAN reported in the PDF.",
            ))
    return statement.model_copy(update={**additions, "diagnostics": diagnostics})


async def _publish_pdf_page(
    session: AsyncSession,
    record: _Record,
    pdf: BankPdfPreviewRead,
    page: BankPdfPageRead,
    actor_id: UUID,
) -> BankImportPreviewRead:
    statements = await _stored_statements(session, record)
    updated = _replace_pdf_page(pdf, page)
    previous = pdf.pages[page.page_number - 1]
    if page.observations != previous.observations:
        originals = {
            statement.id: statement.candidates
            for statement in await _stored_statements(session, record, original_pdf=True)
        }
        for index, statement in enumerate(statements):
            pages, candidates = bank_pdf.guard_annual_continuations(
                updated.pages, statement.candidates, original_candidates=originals[statement.id],
            )
            updated = updated.model_copy(update={"pages": pages})
            statements[index] = await _refresh_pdf_context(
                session, record[2], pdf, updated,
                statement.model_copy(update={"candidates": candidates}),
            )
    preview = await _write_review(
        session,
        record,
        "EXTRACTION",
        _DIAGNOSTICS.validate_python(record[2].diagnostics),
        statements,
        actor_id=actor_id,
        pdf=updated,
    )
    await session.commit()
    return preview


async def _active_printed_pdf_rows(
    session: AsyncSession, record: _Record, statements: Sequence[BankStatementGroupRead],
) -> list[BankCandidateRead]:
    current = {row.id for statement in statements for row in statement.candidates}
    return [
        row
        for statement in await _stored_statements(session, record, original_pdf=True)
        for row in statement.candidates
        if row.id in current
    ]


async def retry_pdf_page(
    session: AsyncSession,
    company_id: UUID,
    actor_id: UUID,
    import_id: UUID,
    page_number: int,
    expected_version: int,
    storage: Storage,
) -> BankImportPreviewRead:
    await book_guard.begin_write(session, company_id)
    record = await _lock_review(session, import_id, expected_version)
    return await _retry_pdf_page(session, record, actor_id, page_number, storage, trigger="RETRY")


async def _retry_pdf_page(
    session: AsyncSession,
    record: _Record,
    actor_id: UUID,
    page_number: int,
    storage: Storage,
    *,
    trigger: Literal["AUTOMATIC", "RETRY"],
) -> BankImportPreviewRead:
    item, _, review, _ = record
    company_id, import_id, expected_version = item.company_id, item.id, review.version
    pdf, page = _pdf_page(record, page_number)
    if page.status not in _PDF_RETRYABLE or (trigger == "AUTOMATIC" and page.status != "PENDING"):
        raise BankPdfPageError("BANK_PDF_PAGE_NOT_RETRYABLE", 400)
    now = datetime.now(UTC)
    active = await session.scalar(
        _active_pdf_attempts(record).where(BankPdfPageAttempt.page_number == page_number)
    )
    if active is not None and active.started_at >= now - _PDF_ATTEMPT_LEASE:
        preview = await _read_preview(session, record)
        await session.commit()
        return preview
    fallback_was_enabled = (
        await ai._get_ai_config(session, bypass_cache=True)
    ).bank_pdf_fallback_enabled
    if trigger == "AUTOMATIC" and active is None and not fallback_was_enabled:
        return await _publish_pdf_page(
            session,
            record,
            pdf,
            page.model_copy(
                update={
                    "status": "FAILED",
                    "failure": "FALLBACK_DISABLED",
                    "suggestions": [],
                    "attempt": None,
                }
            ),
            actor_id,
        )
    if active is not None:
        active.finished_at = now
        active.outcome = "ABANDONED"
        await session.flush()
    original_rows = await _active_printed_pdf_rows(
        session, record, await _stored_statements(session, record),
    )
    printed = [row for row in original_rows if row.source_location.page == page_number]
    scanned_at_upload = page_number in _pdf_upload_scans(record[2])
    attempt_id = uuid4()
    session.add(
        BankPdfPageAttempt(
            id=attempt_id,
            company_id=company_id,
            import_id=import_id,
            review_version=expected_version,
            page_number=page_number,
            trigger=trigger,
            actor_id=actor_id,
            started_at=now,
        )
    )
    # Commit the same reservation used for both local and provider work. Old
    # suggestions are already hidden when this transaction releases the lock.
    await session.commit()

    async def require_dispatch_review() -> None:
        await set_rls_company(session, company_id)
        current = await _record(session, import_id)
        _require_current_review(current, expected_version)
        if await session.scalar(
            _active_pdf_attempts(current).where(BankPdfPageAttempt.id == attempt_id)
        ) is None:
            raise _PdfAttemptSuperseded

    # The reservation is already committed and its review lock is released.
    # Order all page sends against settings writes with a fresh committed read
    # under their advisory key. Keep the lock through transport, including any
    # protocol retry. Check the review without a write lock after that wait and
    # after local page preparation, immediately before entering transport.
    suggestions: list[BankCandidateRead] = []
    failure: BankPdfPageFailure | None = None
    stopped: BaseException | None = None
    remaining_lease = now + _PDF_ATTEMPT_LEASE - datetime.now(UTC)
    try:
        async with asyncio.timeout(remaining_lease.total_seconds()):
            content = _open_file(record[1], storage)
            if trigger == "RETRY" or not scanned_at_upload:
                page = await bank_pdf.inspect_scan(
                    content, page, has_printed_rows=bool(printed), single_page=pdf.total_pages == 1,
                )
                pages, remaining = bank_pdf.guard_annual_continuations(
                    _replace_pdf_page(pdf, page).pages, original_rows,
                )
                page = pages[page_number - 1]
                printed = [row for row in remaining if row.source_location.page == page_number]
            if page.status not in {"SUMMARY_ONLY", "EMPTY"}:
                await lock_global_setting(session, SETTING_KEY_AI, shared=True)
                cfg = await ai._get_ai_config(session, bypass_cache=True)
                await require_dispatch_review()
                suggestions, failure = await ai.suggest_bank_pdf_page(
                    cfg, content, page_number, before_dispatch=require_dispatch_review
                )
    except TimeoutError:
        failure = "TIMEOUT"
    except (BankImportConflict, _PdfAttemptSuperseded):
        # No request began. Recheck the generation and lease under the parent lock.
        pass
    except (Exception, asyncio.CancelledError) as exc:
        stopped = exc
    finally:
        await session.rollback()

    # The provider held no review/file lock. Record even a stale completion,
    # but never add it to a newer review.
    await book_guard.begin_write(session, company_id)
    await _lock_parent(session, import_id)
    record = await _record(session, import_id)
    attempt = await session.get(BankPdfPageAttempt, attempt_id)
    assert attempt is not None
    try:
        _require_current_review(record, expected_version)
    except BankImportConflict:
        if attempt.finished_at is None:
            attempt.finished_at = datetime.now(UTC)
            attempt.outcome = "STALE"
        await session.commit()
        if stopped is not None:
            raise stopped from None
        raise
    if attempt.finished_at is not None:
        # The caller's lease expired while another attempt took possession.
        preview = await _read_preview(session, record)
        await session.commit()
        if stopped is not None:
            raise stopped
        return preview
    if stopped is not None:
        attempt.finished_at = datetime.now(UTC)
        attempt.outcome = "ABANDONED"
        pending = page.model_copy(update={
            "status": "PENDING", "failure": None, "suggestions": [], "attempt": None,
        })
        await _publish_pdf_page(session, record, pdf, pending, actor_id)
        raise stopped
    if page.status in {"SUMMARY_ONLY", "EMPTY"}:
        attempt.finished_at = datetime.now(UTC)
        attempt.outcome = page.status
        finished = page.model_copy(update={
            "failure": None, "suggestions": [], "attempt": _pdf_attempt_read(attempt),
        })
        return await _publish_pdf_page(session, record, pdf, finished, actor_id)
    if (
        not fallback_was_enabled and failure == "FALLBACK_DISABLED" and page.failure == failure
        and page == pdf.pages[page_number - 1]
    ):
        # An unchanged local re-read while already opted out still has an
        # audited attempt. It does not need another statement snapshot.
        attempt.finished_at = datetime.now(UTC)
        attempt.outcome = failure
        preview = await _read_preview(session, record)
        await session.commit()
        return preview
    if not failure:
        evidence = _replace_pdf_page(pdf, page)
        transcribed_all = bool(suggestions) and len(suggestions) == len(printed)
        valid_order = bank_pdf.allows_suggested_rows(evidence, page, printed, suggestions)
        if not valid_order:
            # The provider can transcribe the selectable rows as well. First
            # test the full list as additions so equal rows aren't lost.
            suggestions = bank_pdf.additional_rows(printed, suggestions)
            valid_order = bank_pdf.allows_suggested_rows(evidence, page, printed, suggestions)
        if valid_order:
            if not suggestions and not (
                transcribed_all
                and bank_pdf.supports_coverage_confirmation(
                    evidence,
                    [
                        row
                        for statement in await _stored_statements(session, record)
                        for row in statement.candidates
                    ],
                )
            ):
                failure = "INVALID_SUGGESTION"
        else:
            suggestions = []
            failure = "INVALID_SUGGESTION"
    attempt.finished_at = datetime.now(UTC)
    attempt.outcome = failure or "SUGGESTED"
    page = page.model_copy(
        update={
            "status": "FAILED" if failure else "SUGGESTED",
            "failure": failure,
            "suggestions": suggestions,
            "attempt": _pdf_attempt_read(attempt),
        }
    )
    return await _publish_pdf_page(session, record, pdf, page, actor_id)


async def process_pending_pdf(
    company_id: UUID, actor_id: UUID, import_id: UUID, storage: Storage
) -> None:
    """Run after the immutable upload commits. A pending page can also be retried."""
    async with get_session_maker()() as session:
        owner_superseded: set[int] = set()
        try:
            while True:
                await book_guard.begin_write(session, company_id)
                await _lock_parent(session, import_id)
                record = await _record(session, import_id)
                review = record[2]
                pdf = _stored_pdf(review)
                if pdf is None or _record_status(record) in {"CONFIRMED", "DISCARDED"}:
                    return
                page = next((
                    page for page in pdf.pages
                    if page.status == "PENDING" and page.page_number not in owner_superseded
                ), None)
                if page is None:
                    return
                active = list(await session.scalars(_active_pdf_attempts(record).where(
                    BankPdfPageAttempt.started_at >= datetime.now(UTC) - _PDF_ATTEMPT_LEASE
                )))
                # The durable reservation is claimed under this same parent lock.
                # Its automatic owner will pick up the remaining pages.
                if any(attempt.trigger == "AUTOMATIC" for attempt in active):
                    return
                if active:
                    await session.rollback()
                    await asyncio.sleep(_PDF_MANUAL_RETRY_POLL_SECONDS)
                    continue
                attempted_version = review.version
                try:
                    await _retry_pdf_page(
                        session, record, actor_id, page.page_number, storage, trigger="AUTOMATIC",
                    )
                except BankImportConflict:
                    # A competing explicit page retry can advance the snapshot.
                    # The pending page is eligible again unless an owner edit
                    # superseded the in-flight automatic work.
                    await book_guard.begin_write(session, company_id)
                    owner_edit = await session.scalar(
                        select(BankImportRevision.version).where(
                            BankImportRevision.import_id == import_id,
                            BankImportRevision.version > attempted_version,
                            BankImportRevision.operation == "OWNER_REVISION",
                        ).limit(1)
                    )
                    if owner_edit is not None:
                        owner_superseded.add(page.page_number)
                    await session.rollback()
        except BankImportNotFound:
            return


async def _current_csv_mapping(
    session: AsyncSession, source_id: UUID
) -> BankCsvMappingRead:
    row = await session.scalar(
        select(BankCsvMappingRevision)
        .where(BankCsvMappingRevision.source_id == source_id)
        .order_by(BankCsvMappingRevision.version.desc())
        .limit(1)
    )
    if row is None:
        return BankCsvMappingRead(source_id=source_id, version=0, mapping=None, approved_at=None)
    return BankCsvMappingRead(
        source_id=source_id,
        version=row.version,
        mapping=BankCsvMapping.model_validate(row.mapping),
        approved_at=row.approved_at,
    )


async def read_csv_mapping(
    session: AsyncSession, company_id: UUID, source_id: UUID
) -> BankCsvMappingRead:
    await set_rls_company(session, company_id)
    await _require_sources(session, {source_id})
    return await _current_csv_mapping(session, source_id)


def _open_csv_original(record: _Record, storage: Storage) -> bytes:
    file = record[1]
    if file.format != "CSV":
        raise BankCsvReviewError(BankCsvErrorDetail(code="BANK_CSV_FORMAT"))
    return _open_file(file, storage)


async def inspect_csv(
    session: AsyncSession,
    company_id: UUID,
    import_id: UUID,
    delimiter: BankCsvDelimiter | None,
    storage: Storage,
) -> BankCsvInspectionRead:
    await set_rls_company(session, company_id)
    record = await _record(session, import_id)
    content = _open_csv_original(record, storage)
    detected_delimiter, headers, examples, diagnostics = await asyncio.to_thread(
        bank_csv.inspect_header, content, delimiter, sample_rows=3
    )
    suggestion = (
        None if diagnostics else bank_csv.suggest_mapping(detected_delimiter, headers, examples)
    )
    ai_headers = [] if diagnostics else bank_csv.model_headers(headers)
    return BankCsvInspectionRead(
        review_version=record[2].version,
        delimiter=detected_delimiter,
        headers=headers,
        suggestion=suggestion,
        ai_available=bool(ai_headers) and await ai.bank_csv_provider_available(session),
        ai_headers=ai_headers,
        diagnostics=diagnostics,
    )


async def suggest_csv_mapping(
    session: AsyncSession,
    company_id: UUID,
    import_id: UUID,
    body: BankCsvSuggestionRequest,
    storage: Storage,
) -> BankCsvSuggestionRead:
    await set_rls_company(session, company_id)
    record = await _record(session, import_id)
    _require_current_review(record, body.expected_review_version)
    content = _open_csv_original(record, storage)
    delimiter, headers, _, diagnostics = await asyncio.to_thread(
        bank_csv.inspect_header, content, body.delimiter
    )
    if diagnostics:
        return BankCsvSuggestionRead(status="FAILED", mapping=None)
    ai_headers = bank_csv.model_headers(headers)
    if not ai_headers:
        return BankCsvSuggestionRead(status="UNAVAILABLE", mapping=None)
    return await ai.suggest_bank_csv_mapping(session, ai_headers, delimiter)


async def _keep_csv_manual_edits(
    record: _Record,
    current: BankStatementGroupRead | None,
    proposed: BankStatementGroupRead,
    content: bytes,
) -> BankStatementGroupRead:
    item, _, revision, _ = record
    if current is None or current.csv is None or not current.csv.mapping_confirmed:
        return proposed

    assert proposed.csv is not None
    same_mapping = proposed.csv.mapping == current.csv.mapping
    baseline = proposed
    if not same_mapping:
        # Reconstruct the raw interpretation even when a previous confirmation
        # already preserved manual revisions in its snapshot.
        previous_body = BankCsvPreviewRequest(
            expected_review_version=revision.version, mapping=current.csv.mapping,
            source_id=current.source_id,
        )
        baseline = await asyncio.to_thread(bank_csv.extract, content, item.id, previous_body, None)
    manual_fields = {
        field: getattr(current, field)
        for field in ("candidates", "opening_balance", "closing_balance")
        if getattr(current, field) != getattr(baseline, field)
    }
    if not manual_fields:
        return proposed
    if not same_mapping:
        discrepancy = bank_csv.issue(
            "BANK_CSV_REVIEW_REVISED",
            "The mapping cannot replace manually revised rows or balances.",
        )
        return proposed.model_copy(update={
            "diagnostics": [*proposed.diagnostics, discrepancy],
            "extraction_complete": False,
        })
    return proposed.model_copy(update=manual_fields)


async def _prepare_csv(
    session: AsyncSession, record: _Record, body: BankCsvPreviewRequest, storage: Storage
) -> BankStatementGroupRead:
    content = _open_csv_original(record, storage)
    current = next(iter(await _stored_statements(session, record)), None)
    if current is not None and current.csv is not None and current.csv.mapping_confirmed:
        body = body.model_copy(update={
            field: getattr(current, field)
            for field in ("source_id", "coverage_start", "coverage_end")
            if field not in body.model_fields_set
        })
    if (
        body.coverage_start is not None and body.coverage_end is not None
        and body.coverage_start > body.coverage_end
    ):
        raise BankCsvReviewError(BankCsvErrorDetail(code="BANK_IMPORT_COVERAGE_ORDER"))
    sources = await _require_sources(session, {body.source_id} if body.source_id else set())
    iban = sources.get(body.source_id) if body.source_id is not None else None
    parsed = await asyncio.to_thread(bank_csv.extract, content, record[0].id, body, iban)
    return await _keep_csv_manual_edits(record, current, parsed, content)


async def preview_csv(
    session: AsyncSession,
    company_id: UUID,
    import_id: UUID,
    body: BankCsvPreviewRequest,
    storage: Storage,
) -> BankImportPreviewRead:
    await set_rls_company(session, company_id)
    record = await _record(session, import_id)
    _require_current_review(record, body.expected_review_version)
    parsed = await _prepare_csv(session, record, body, storage)
    diagnostics, statements = _review_evidence([], [parsed])
    status, completeness = _review_state(diagnostics, statements)
    return _preview(record, diagnostics, statements).model_copy(update={
        "status": status, "completeness": completeness,
    })


async def _csv_approval(
    session: AsyncSession,
    company_id: UUID,
    actor_id: UUID,
    body: BankCsvConfirmationRequest,
    source_id: UUID | None,
) -> BankCsvMappingRead | None:
    if body.expected_mapping_version is None:
        return None
    if source_id is None:
        raise BankCsvReviewError(BankCsvErrorDetail(
            code="BANK_CSV_MAPPING_INVALID",
            diagnostics=[bank_csv.issue("BANK_CSV_SOURCE_REQUIRED", "Select a statement source.")],
        ))
    # Serialize the first and subsequent mappings on their immutable source.
    source = await session.scalar(
        select(BankSource.id).where(BankSource.id == source_id).with_for_update()
    )
    if source is None:
        raise BankImportNotFound("Bank source not found.")
    current = await _current_csv_mapping(session, source)
    if current.version != body.expected_mapping_version:
        raise BankCsvConflict(BankCsvMappingConflictDetail(current_mapping_version=current.version))
    if current.mapping == body.mapping:
        return current
    if not body.save_for_source:
        raise BankCsvReviewError(BankCsvErrorDetail(
            code="BANK_CSV_MAPPING_INVALID",
            diagnostics=[bank_csv.issue(
                "BANK_CSV_APPROVED_MAPPING_MISMATCH",
                "The submitted mapping differs from the saved version.",
            )],
        ))
    row = BankCsvMappingRevision(
        company_id=company_id,
        source_id=source,
        version=current.version + 1,
        mapping=body.mapping.model_dump(mode="json"),
        approved_by=actor_id,
    )
    session.add(row)
    await session.flush()
    return BankCsvMappingRead(
        source_id=source, version=row.version, mapping=body.mapping, approved_at=row.approved_at
    )


async def confirm_csv_mapping(
    session: AsyncSession,
    company_id: UUID,
    actor_id: UUID,
    import_id: UUID,
    body: BankCsvConfirmationRequest,
    storage: Storage,
) -> BankCsvConfirmationRead:
    try:
        await book_guard.begin_write(session, company_id)
        record = await _lock_review(session, import_id, body.expected_review_version)
        statement = await _prepare_csv(session, record, body, storage)
        issues = bank_csv.confirmation_issues(bank_csv.review_group(statement))
        if issues:
            raise BankCsvReviewError(BankCsvErrorDetail(
                code="BANK_CSV_MAPPING_INVALID", diagnostics=issues
            ))
        approval = await _csv_approval(session, company_id, actor_id, body, statement.source_id)
        assert statement.csv is not None
        confirmed = statement.csv.model_copy(update={
            "mapping_confirmed": True,
            "mapping_source_id": approval.source_id if approval is not None else None,
            "mapping_version": approval.version if approval is not None else None,
        })
        statement = statement.model_copy(update={"csv": confirmed})
        preview = await _write_review(
            session, record, "OWNER_REVISION", [], [statement], actor_id=actor_id,
            reason="Owner confirmed the CSV column mapping.",
        )
        await session.commit()
        return BankCsvConfirmationRead(preview=preview, saved_mapping=approval)
    except BaseException:
        await session.rollback()
        raise


async def save_extraction_result(
    session: AsyncSession,
    company_id: UUID,
    import_id: UUID,
    expected_version: int,
    statements: list[BankStatementGroupRead],
    diagnostics: list[BankReviewDiagnostic],
) -> BankImportPreviewRead:
    """Publish the first extraction snapshot against the version read by the extractor."""
    try:
        await book_guard.begin_write(session, company_id)
        record = await _lock_review(session, import_id, expected_version)
        current = record[2]
        if current.status != "PENDING_EXTRACTION":
            raise BankImportConflict(
                BankImportConflictDetail(
                    code="BANK_IMPORT_NOT_EDITABLE",
                    current_review_version=current.version,
                    status=_IMPORT_STATUS.validate_python(current.status),
                )
            )
        await _require_sources(
            session, {statement.source_id for statement in statements if statement.source_id}
        )
        if len({group.id for group in statements}) != len(statements) or any(
            len({row.id for row in group.candidates}) != len(group.candidates)
            for group in statements
        ):
            raise ValueError("Extracted statements and candidates must have unique IDs.")
        preview = await _write_review(session, record, "EXTRACTION", diagnostics, statements)
        await session.commit()
        return preview
    except BaseException:
        await session.rollback()
        raise


def _updated_statement(
    statement: BankStatementGroupRead, change: BankStatementGroupRevision
) -> BankStatementGroupRead:
    candidates = {row.id: row for row in statement.candidates}
    for edit in change.candidates:
        candidate = candidates.get(edit.id)
        if candidate is None:
            raise BankImportNotFound("Bank statement candidate not found.")
        candidates[edit.id] = BankCandidateRead.model_validate(
            {
                **candidate.model_dump(),
                **edit.model_dump(exclude_unset=True, exclude={"id"}),
            }
        )

    updated = BankStatementGroupRead.model_validate(
        {
            **statement.model_dump(),
            **change.model_dump(exclude_unset=True, exclude={"id", "candidates"}),
            "candidates": list(candidates.values()),
        }
    )
    if (
        updated.coverage_start is not None
        and updated.coverage_end is not None
        and updated.coverage_start > updated.coverage_end
    ):
        raise BankImportCoverageOrder
    return updated


async def revise_import(
    session: AsyncSession,
    company_id: UUID,
    actor_id: UUID,
    import_id: UUID,
    body: BankImportRevisionRequest,
) -> BankImportPreviewRead:
    await book_guard.begin_write(session, company_id)
    record = await _lock_review(session, import_id, body.expected_review_version)
    statements = {
        statement.id: statement for statement in await _stored_statements(session, record)
    }
    pdf = _stored_pdf(record[2])
    accepted = set(body.accept_pdf_pages)
    page_orders: dict[int, list[BankCandidateRead]] = {}
    if accepted:
        if pdf is None:
            raise BankPdfPageError("BANK_PDF_PAGE_NOT_SUGGESTED", 400)
        printed_rows = await _active_printed_pdf_rows(session, record, list(statements.values()))
        for page in pdf.pages:
            if page.page_number in accepted and page.status == "SUGGESTED":
                order = bank_pdf.suggested_page_rows(pdf, page, printed_rows, page.suggestions)
                if order is not None:
                    page_orders[page.page_number] = order
        if accepted - page_orders.keys() or await session.scalar(
            _active_pdf_attempts(record).where(BankPdfPageAttempt.page_number.in_(accepted)).limit(1)
        ):
            raise BankPdfPageError("BANK_PDF_PAGE_NOT_SUGGESTED", 400)
    if pdf is not None and statements:
        # PDF extraction produces one statement. The existing candidates can
        # include anchored, editable rows on the pages undergoing review.
        pdf_statement = next(iter(statements.values()))
        by_page: dict[int | None, list[BankCandidateRead]] = {}
        for row in pdf_statement.candidates:
            by_page.setdefault(row.source_location.page, []).append(row)
        pages = []
        for page in pdf.pages:
            if (order := page_orders.get(page.page_number)) is not None:
                current_rows = [*by_page.get(page.page_number, []), *page.suggestions]
                by_id = {row.id: row for row in current_rows}
                if len(current_rows) != len(order) or len(by_id) != len(order) or (
                    by_id.keys() != {row.id for row in order}
                ):
                    raise BankPdfPageError("BANK_PDF_PAGE_NOT_SUGGESTED", 400)
                by_page[page.page_number] = [by_id[row.id] for row in order]
                page = page.model_copy(update={"status": "REVIEWED", "suggestions": []})
            pages.append(page)
        rows = [
            row for number in sorted(by_page, key=lambda key: key or 0) for row in by_page[number]
        ]
        statements[pdf_statement.id] = pdf_statement.model_copy(update={"candidates": rows})
        pdf = pdf.model_copy(update={"pages": pages})
    sources = await _require_sources(
        session, {change.source_id for change in body.statements if change.source_id}
    )
    pdf_context_edits: set[str] = set()
    for change in body.statements:
        statement = statements.get(change.id)
        if statement is None:
            raise BankImportNotFound("Bank statement group not found.")
        if change.source_id is not None and statement.camt and statement.camt.account_iban:
            if sources[change.source_id] != statement.camt.account_iban:
                raise BankCamtSourceMismatch
        if (
            change.source_id is not None
            and statement.csv is not None
            and statement.account_identifier is not None
            and sources[change.source_id] != statement.account_identifier
        ):
            raise BankCsvSourceMismatch
        if pdf is not None:
            pdf_context_edits.update(
                change.model_fields_set & (_PDF_CONTEXT_FIELDS | {"source_id"})
            )
            if "source_id" in change.model_fields_set:
                iban = bank_pdf.reported_iban(statement.account_identifier)
                if (
                    change.source_id is not None
                    and iban is not None
                    and sources[change.source_id] != iban
                ):
                    raise BankPdfPageError("BANK_PDF_SOURCE_MISMATCH", 400)
                statement = statement.model_copy(update={"diagnostics": [
                    item for item in statement.diagnostics if item.code != _PDF_SOURCE_MISMATCH
                ]})
        statements[change.id] = _updated_statement(statement, change)

    preview = await _write_review(
        session,
        record,
        "OWNER_REVISION",
        _DIAGNOSTICS.validate_python(record[2].diagnostics),
        list(statements.values()),
        actor_id=actor_id,
        reason=body.reason,
        pdf=pdf,
        pdf_context_edits=pdf_context_edits,
    )
    await session.commit()
    return preview


async def discard_import(
    session: AsyncSession,
    company_id: UUID,
    actor_id: UUID,
    import_id: UUID,
    expected_version: int,
) -> BankImportPreviewRead:
    await book_guard.begin_write(session, company_id)
    record = await _lock_review(session, import_id, expected_version)
    preview = await _write_review(
        session,
        record,
        "DISCARD",
        _DIAGNOSTICS.validate_python(record[2].diagnostics),
        await _stored_statements(session, record),
        actor_id=actor_id,
        pdf=_stored_pdf(record[2]),
    )
    await session.commit()
    return preview
