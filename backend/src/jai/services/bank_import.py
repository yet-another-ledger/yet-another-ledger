"""Statement intake and candidate review without posting bank facts."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Literal
from uuid import UUID, uuid4

from pydantic import TypeAdapter
from sqlalchemy import Select, and_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from jai.db import set_rls_company
from jai.models.bank import BankSource
from jai.models.bank_import import (
    BankImport,
    BankImportFile,
    BankImportRevision,
    BankImportStatementRevision,
)
from jai.schemas.bank_import import (
    BankCandidateRead,
    BankImportConflictDetail,
    BankImportFileRead,
    BankImportListRead,
    BankImportPreviewRead,
    BankImportRevisionRequest,
    BankImportStatus,
    BankImportSummaryRead,
    BankImportUploadRead,
    BankReviewCompleteness,
    BankReviewDiagnostic,
    BankStatementFormat,
    BankStatementGroupRead,
    BankStatementGroupRevision,
)
from jai.services import bank_camt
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

type _Record = tuple[BankImport, BankImportFile, BankImportRevision]
type _UploadError = Literal[
    "BANK_IMPORT_EMPTY_FILE", "BANK_IMPORT_FILE_TOO_LARGE", "BANK_IMPORT_FORMAT"
]
type _Operation = Literal["UPLOAD", "EXTRACTION", "OWNER_REVISION", "DISCARD"]


class BankImportNotFound(LookupError):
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


def _records() -> Select[_Record]:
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
        select(BankImport, BankImportFile, BankImportRevision)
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
    revision = record[2]
    code: Literal["BANK_IMPORT_VERSION_CONFLICT", "BANK_IMPORT_NOT_EDITABLE"]
    if revision.version != expected_version:
        code = "BANK_IMPORT_VERSION_CONFLICT"
    elif revision.status in {"DISCARDED", "CONFIRMED"}:
        code = "BANK_IMPORT_NOT_EDITABLE"
    else:
        return record
    raise BankImportConflict(
        BankImportConflictDetail(
            code=code,
            current_review_version=revision.version,
            status=_IMPORT_STATUS.validate_python(revision.status),
        )
    )


def _summary(record: _Record) -> BankImportSummaryRead:
    item, file, review = record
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
        status=_IMPORT_STATUS.validate_python(review.status),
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
                    has_value = row is not None and row.amount is not None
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
        reviewed.append(current.model_copy(update={"completeness": _group_completeness(current)}))
    return active(diagnostics), reviewed


async def _stored_statements(
    session: AsyncSession, record: _Record
) -> list[BankStatementGroupRead]:
    _, _, review = record
    rows = await session.scalars(
        select(BankImportStatementRevision)
        .where(
            BankImportStatementRevision.import_id == review.import_id,
            BankImportStatementRevision.version == review.version,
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


def _preview(
    record: _Record,
    diagnostics: list[BankReviewDiagnostic],
    statements: list[BankStatementGroupRead],
) -> BankImportPreviewRead:
    return BankImportPreviewRead(
        **_summary(record).model_dump(),
        diagnostics=diagnostics,
        statements=statements,
    )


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
) -> BankImportRevision:
    review = BankImportRevision(
        company_id=item.company_id,
        import_id=item.id,
        version=version,
        statement_count=len(statements),
        operation=operation,
        status=status,
        completeness=completeness,
        diagnostics=[diagnostic.model_dump(mode="json") for diagnostic in diagnostics],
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


async def upload_statement(
    session: AsyncSession,
    company_id: UUID,
    actor_id: UUID,
    source_id: UUID | None,
    upload: BankStatementUpload,
    max_bytes: int,
    storage: Storage,
) -> BankImportUploadRead:
    filename, format_name, content_type = _validate_upload(upload, max_bytes)
    digest = hashlib.sha256(upload.content).hexdigest()
    lock_key = f"{_NAMESPACE}:{company_id}:{digest}"
    storage_key = None
    try:
        await set_rls_company(session, company_id)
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
            record = result.tuples().one()
            summary = _summary(record)
            if record[1].format == "CAMT" and record[2].status == "PENDING_EXTRACTION":
                # Upgrade originals that were uploaded before CAMT extraction shipped.
                await _lock_parent(session, record[0].id)
                record = await _record(session, record[0].id)
                if record[2].status == "PENDING_EXTRACTION":
                    summary = await _publish_camt_upload(session, record, upload.content)
                else:
                    summary = _summary(record)
            await session.commit()
            return BankImportUploadRead(item=summary, duplicate=True)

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
        record = (item, file, review)
        if format_name == "CAMT":
            summary = await _publish_camt_upload(session, record, upload.content)
        else:
            summary = _summary(record)
        await session.commit()
        return BankImportUploadRead(item=summary, duplicate=False)
    except BaseException:
        await _compensate_upload(session, company_id, lock_key, storage, storage_key)
        raise


async def list_imports(session: AsyncSession, company_id: UUID) -> BankImportListRead:
    await set_rls_company(session, company_id)
    result = await session.execute(_records().order_by(BankImport.created_at.desc(), BankImport.id))
    return BankImportListRead(items=[_summary(record) for record in result.tuples()])


async def get_preview(
    session: AsyncSession, company_id: UUID, import_id: UUID
) -> BankImportPreviewRead:
    await set_rls_company(session, company_id)
    record = await _record(session, import_id)
    # Statement snapshots are immutable, so the version from the first query
    # remains a consistent preview even if a new review commits before this read.
    diagnostics, statements = _review_evidence(
        _DIAGNOSTICS.validate_python(record[2].diagnostics),
        await _stored_statements(session, record),
    )
    return _preview(record, diagnostics, statements)


async def open_original(
    session: AsyncSession, company_id: UUID, import_id: UUID, storage: Storage
) -> tuple[str, bytes]:
    await set_rls_company(session, company_id)
    file = await session.scalar(select(BankImportFile).where(BankImportFile.import_id == import_id))
    if file is None:
        raise BankImportNotFound("Bank import not found.")
    try:
        return file.filename, storage.open(file.storage_key)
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
) -> BankImportPreviewRead:
    item, file, current = record
    active_diagnostics, reviewed_statements = _review_evidence(
        diagnostics, statements, extracting=operation == "EXTRACTION"
    )

    status: BankImportStatus
    completeness: BankReviewCompleteness
    if operation == "DISCARD":
        status = "DISCARDED"
        completeness = _COMPLETENESS.validate_python(current.completeness)
    elif (
        reviewed_statements
        and not _has_blocker(active_diagnostics)
        and all(statement.completeness == "COMPLETE" for statement in reviewed_statements)
    ):
        status, completeness = "READY", "COMPLETE"
    else:
        status, completeness = "NEEDS_REVIEW", "INCOMPLETE"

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
    )
    return _preview((item, file, revision), active_diagnostics, reviewed_statements)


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
        await set_rls_company(session, company_id)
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
    await set_rls_company(session, company_id)
    record = await _lock_review(session, import_id, body.expected_review_version)
    statements = {
        statement.id: statement for statement in await _stored_statements(session, record)
    }
    sources = await _require_sources(
        session, {change.source_id for change in body.statements if change.source_id}
    )
    for change in body.statements:
        statement = statements.get(change.id)
        if statement is None:
            raise BankImportNotFound("Bank statement group not found.")
        if change.source_id is not None and statement.camt and statement.camt.account_iban:
            if sources[change.source_id] != statement.camt.account_iban:
                raise BankCamtSourceMismatch
        statements[change.id] = _updated_statement(statement, change)

    preview = await _write_review(
        session,
        record,
        "OWNER_REVISION",
        _DIAGNOSTICS.validate_python(record[2].diagnostics),
        list(statements.values()),
        actor_id=actor_id,
        reason=body.reason,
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
    await set_rls_company(session, company_id)
    record = await _lock_review(session, import_id, expected_version)
    preview = await _write_review(
        session,
        record,
        "DISCARD",
        _DIAGNOSTICS.validate_python(record[2].diagnostics),
        await _stored_statements(session, record),
        actor_id=actor_id,
    )
    await session.commit()
    return preview
