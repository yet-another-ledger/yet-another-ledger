"""Evaluate and retain the annual books in a company-scoped transaction."""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Literal, cast
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from pydantic import BaseModel
from sqlalchemy import and_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from jai.models.book_year import BookCloseEvidenceRecord, BookCloseVersionRecord, BookYear
from jai.models.fixed_asset import FixedAsset, FixedAssetAnnualUse
from jai.schemas.book_year import (
    BookCloseAccrualSource,
    BookCloseBankCoverage,
    BookCloseEvidence,
    BookCloseFixedAssetEvidence,
    BookCloseIssue,
    BookCloseIssueCode,
    BookCloseResolution,
    BookCloseResolutionKind,
    BookCloseRowEvidence,
    BookCloseSource,
    BookCloseSourceKind,
    BookCloseSubsequentEvidence,
    BookCloseVersionDetail,
    BookCloseVersionHistory,
    BookCloseVersionSummary,
    BookYearPreview,
)
from jai.schemas.income_tax import (
    AnnualIncomeTaxWorksheet,
    BookAmount,
    BookPosition,
    BookRowId,
    BookYearIdentity,
    IncomeTaxAvailability,
    IncomeTaxEdition,
)
from jai.services.reporting import book_balance, income_tax
from jai.services.reporting.book_balance_sources import ZERO
from jai.services.reporting.book_close_bank import BookBankReview, evaluate_bank

CLOSE_TIMEZONE = ZoneInfo("Europe/Amsterdam")


class BookCloseNotFound(LookupError):
    """No close version exists for the selected company and year."""


class BookCloseNotReady(ValueError):
    def __init__(self, preview: BookYearPreview) -> None:
        super().__init__("The books are not ready to close.")
        self.preview = preview


class _FrozenBooks(BaseModel):
    worksheet: AnnualIncomeTaxWorksheet
    coverage: list[BookCloseBankCoverage]
    at_close_evidence: BookCloseEvidence


@dataclass(slots=True)
class BookYearEvaluation:
    preview: BookYearPreview
    projection: book_balance.BookSnapshotProjection | None
    bank: BookBankReview | None
    fixed_assets: list[BookCloseFixedAssetEvidence]


def current_close_time() -> datetime:
    return datetime.now(UTC)


def _amsterdam_time(now: datetime) -> datetime:
    if now.utcoffset() is None:
        raise ValueError("The booking clock must return a timezone-aware instant.")
    return now.astimezone(CLOSE_TIMEZONE)


async def _year_record(session: AsyncSession, identity: BookYearIdentity) -> BookYear | None:
    return (await session.scalars(select(BookYear).where(BookYear.id == identity.id))).one_or_none()


async def _version(
    session: AsyncSession, identity: BookYearIdentity, version: int,
) -> BookCloseVersionRecord:
    record = await session.scalar(select(BookCloseVersionRecord).where(
        BookCloseVersionRecord.book_year_id == identity.id,
        BookCloseVersionRecord.version == version,
    ))
    if record is None:
        raise BookCloseNotFound
    return record


def _summary(year: int, record: BookCloseVersionRecord) -> BookCloseVersionSummary:
    edition = None
    if record.edition_version is not None:
        assert record.country_code is not None
        edition = IncomeTaxEdition(
            country_code=record.country_code, year=year, version=record.edition_version,
        )
    return BookCloseVersionSummary(
        id=record.id, version=record.version, actor_id=record.actor_id, closed_at=record.closed_at,
        basis_version=record.basis_version, country_code=record.country_code,
        availability=cast(IncomeTaxAvailability, record.availability),
        availability_key=record.availability_key, edition=edition,
    )


async def read_prior_close_basis(
    session: AsyncSession, predecessor: BookYearIdentity,
) -> book_balance.PriorCloseBasis | None:
    """Supply Step 10 carryforward from the active immutable predecessor version."""
    year = await _year_record(session, predecessor)
    if year is None or year.active_close_version is None:
        return None
    record = await _version(session, predecessor, year.active_close_version)
    snapshot = _FrozenBooks.model_validate(record.payload)
    balance = snapshot.worksheet.balance_sheet
    return book_balance.PriorCloseBasis(
        book_year=predecessor, currency=balance.currency,
        close_version_id=record.id, close_version=record.version,
        closing={row.id: row.closing for row in balance.rows if row.closing is not None},
    )


async def read_version_history(
    session: AsyncSession, company_id: UUID, year: int,
) -> BookCloseVersionHistory:
    await book_balance._begin(session, company_id)
    identity = book_balance.identify_book_year(company_id, year)
    record = await _year_record(session, identity)
    active_version = record.active_close_version if record is not None else None
    rows = await session.scalars(
        select(BookCloseVersionRecord)
        .where(BookCloseVersionRecord.book_year_id == identity.id)
        .order_by(BookCloseVersionRecord.version.desc())
    )
    return BookCloseVersionHistory(
        book_year=identity, state="closed" if active_version is not None else "open",
        active_version=active_version, versions=[_summary(year, row) for row in rows],
    )


async def read_version_detail(
    session: AsyncSession, company_id: UUID, year: int, version: int,
) -> BookCloseVersionDetail:
    await book_balance._begin(session, company_id)
    identity = book_balance.identify_book_year(company_id, year)
    record = await _version(session, identity, version)
    snapshot = _FrozenBooks.model_validate(record.payload)
    later_evidence = await session.scalars(
        select(BookCloseEvidenceRecord)
        .where(
            BookCloseEvidenceRecord.book_year_id == identity.id,
            BookCloseEvidenceRecord.version == version,
        )
        .order_by(BookCloseEvidenceRecord.added_at, BookCloseEvidenceRecord.id)
    )
    return BookCloseVersionDetail(
        book_year=identity, metadata=_summary(year, record), **snapshot.model_dump(),
        subsequent_evidence=[
            BookCloseSubsequentEvidence.model_validate(row, from_attributes=True)
            for row in later_evidence
        ],
    )


def _issue(
    identity: BookYearIdentity,
    code: BookCloseIssueCode,
    *,
    severity: Literal["blocker", "notice"] = "blocker",
    kind: BookCloseSourceKind = "book_year",
    target: BookCloseResolutionKind = "worksheet",
    resource_id: UUID | None = None,
    reference: str | None = None,
    row_id: str | None = None,
    position: BookPosition | None = None,
    amount: Decimal | None = None,
) -> BookCloseIssue:
    key = str(resource_id) if resource_id is not None else row_id or str(identity.id)
    return BookCloseIssue(
        code=code, severity=severity, year=identity.year, amount=amount,
        source=BookCloseSource(
            kind=kind, id=key, reference=reference, row_id=row_id, position=position,
        ),
        resolution=BookCloseResolution(
            kind=target, year=identity.year, row_id=row_id, position=position,
            resource_id=resource_id,
        ),
    )


def _cells(
    worksheet: AnnualIncomeTaxWorksheet,
) -> Iterator[tuple[BookRowId, BookPosition, BookAmount]]:
    for row in worksheet.balance_sheet.rows:
        if row.opening is not None:
            yield row.id, "opening", row.opening
        if row.closing is not None:
            yield row.id, "closing", row.closing
        if row.period is not None:
            yield row.id, "period", row.period


def _balance_issues(worksheet: AnnualIncomeTaxWorksheet) -> Iterator[BookCloseIssue]:
    sheet = worksheet.balance_sheet
    identity = sheet.book_year
    opening = sheet.opening_basis
    if opening.kind == "undocumented":
        yield _issue(identity, "opening_undocumented", position="opening")
    elif opening.kind == "provisional_carry":
        predecessor = opening.previous_book_year
        assert predecessor is not None
        yield BookCloseIssue(
            code="predecessor_not_closed", severity="blocker", year=identity.year,
            source=BookCloseSource(
                kind="book_year", id=str(predecessor.id), reference=str(predecessor.year),
                position="opening",
            ),
            resolution=BookCloseResolution(
                kind="book_year", year=predecessor.year, resource_id=predecessor.id,
            ),
        )
    checks: tuple[tuple[BookCloseIssueCode, BookPosition, Decimal | None], ...] = (
        ("opening_balance_difference", "opening", sheet.opening_totals.difference),
        ("closing_balance_difference", "closing", sheet.closing_totals.difference),
        ("equity_difference", "period", sheet.equity_check.difference),
    )
    for check_code, position, amount in checks:
        if amount is not None and amount != ZERO:
            yield _issue(identity, check_code, position=position, amount=amount)
    for row_id, position, cell in _cells(worksheet):
        code: BookCloseIssueCode | None = None
        if cell.supplement_status == "needs_review":
            code = "book_input_needs_review"
        elif cell.status == "unknown":
            code = "book_amount_unknown"
        if code is not None:
            yield _issue(
                identity, code, kind="book_row", target="book_amount",
                row_id=row_id, position=position, amount=cell.amount,
            )


def _filing_issues(worksheet: AnnualIncomeTaxWorksheet) -> Iterator[BookCloseIssue]:
    identity = worksheet.balance_sheet.book_year
    if worksheet.accounting_basis in {"mixed_currency", "unknown_currency"} or (
        worksheet.accounting_basis != "empty"
        and worksheet.currency != worksheet.balance_sheet.currency
    ):
        yield _issue(identity, "accounting_basis_unavailable")
    if worksheet.availability != "supported":
        yield _issue(
            identity, "filing_edition_unavailable", severity="notice",
            kind="filing", target="filing", reference=worksheet.country_code,
        )
    elif (
        worksheet.unassigned_source_ids
        or worksheet.accounting_basis == "unsupported_currency"
        or any(
            row.section == "fiscal" and row.input_status == "needs_input" for row in worksheet.rows
        )
    ):
        yield _issue(
            identity, "filing_inputs_pending", severity="notice", kind="filing", target="filing",
        )
    for row in worksheet.rows:
        if row.section == "profit_loss" and row.supplement_needs_review:
            yield _issue(
                identity, "profit_loss_input_needs_review",
                kind="income_tax_row", target="income_tax_row", row_id=row.id,
            )


async def _read_assets(
    session: AsyncSession,
    projection: book_balance.BookSnapshotProjection,
    local_day: date,
) -> list[BookCloseFixedAssetEvidence]:
    sheet = projection.worksheet.balance_sheet
    records = await session.execute(
        select(FixedAsset, FixedAssetAnnualUse)
        .outerjoin(FixedAssetAnnualUse, and_(
            FixedAssetAnnualUse.company_id == FixedAsset.company_id,
            FixedAssetAnnualUse.asset_id == FixedAsset.id,
            FixedAssetAnnualUse.year == sheet.book_year.year,
        ))
        .where(FixedAsset.acquisition_date <= min(local_day, sheet.closing_on))
        .order_by(FixedAsset.id)
    )
    return [
        BookCloseFixedAssetEvidence(
            asset_id=asset.id, acquisition_expense_id=asset.acquisition_expense_id,
            register_version=asset.version, acquisition_on=asset.acquisition_date,
            in_service_on=asset.in_service_date, acquisition_cost=asset.acquisition_cost,
            residual_value=asset.residual_value, useful_life_years=asset.useful_life_years,
            use_type=cast(Literal["FULL_BUSINESS", "MIXED_USE"], asset.use_type),
            default_business_percentage=asset.business_percentage,
            annual_use_id=annual.id if annual is not None else None,
            annual_use_version=annual.version if annual is not None else None,
            estimated_business_percentage=annual.estimated_business_percentage
            if annual is not None else None,
            actual_business_percentage=annual.actual_business_percentage
            if annual is not None else None,
        )
        for asset, annual in records.tuples()
    ]


def _asset_issues(
    projection: book_balance.BookSnapshotProjection, assets: list[BookCloseFixedAssetEvidence],
) -> Iterator[BookCloseIssue]:
    identity = projection.worksheet.balance_sheet.book_year
    contributions = {
        source.document_id: source.document_reference for source in projection.contributions
        if source.kind == "fixed_asset_depreciation" and source.provisional
    }
    names = {
        proof.source_id: proof.reference
        for row_id, _, cell in _cells(projection.worksheet) if row_id == "equipment"
        for proof in cell.evidence if proof.kind == "fixed_asset"
    }
    for asset in assets:
        if asset.acquisition_cost > asset.residual_value and asset.asset_id in contributions:
            yield _issue(
                identity, "asset_use_missing", kind="fixed_asset", target="fixed_asset",
                resource_id=asset.asset_id,
                reference=names.get(str(asset.asset_id), contributions[asset.asset_id]),
            )


def _basis(
    projection: book_balance.BookSnapshotProjection,
    bank: BookBankReview,
    issues: list[BookCloseIssue],
    assets: list[BookCloseFixedAssetEvidence],
) -> str:
    """Hash accounting facts and attribution. Eligibility time and optional links are separate."""
    worksheet = projection.worksheet
    sheet = worksheet.balance_sheet
    rows = [
        (
            row_id, position,
            cell.model_dump(mode="json", include={
                "native_amount", "supplemental_amount", "amount", "status", "supplement",
                "supplement_status", "bank_discrepancies",
            }),
            [
                proof.model_dump(mode="json", exclude={"reference", "explanation_key"})
                for proof in cell.evidence
            ],
        )
        for row_id, position, cell in _cells(worksheet)
    ]
    coverage = [
        [
            str(item.source_id), item.opening_revision,
            item.opening.model_dump(mode="json", exclude={"evidence"}),
            item.closing.model_dump(mode="json", exclude={"evidence"}),
            [period.model_dump(mode="json") for period in item.periods],
            *(
                [item.account_closure.model_dump(mode="json")]
                if item.account_closure is not None else []
            ),
        ]
        for item in bank.coverage
    ]
    entries = [
        entry.model_dump(mode="json", exclude={
            "observations", "classification_revision", "link_revision", "link_version",
        })
        for entry in bank.entries
    ]
    contributions = [
        (
            source.id, str(source.amount), source.currency, source.provisional,
            str(source.category_id), str(source.related_document_id),
        )
        for source in sorted(projection.contributions, key=lambda source: source.id)
    ]
    accounting_issues = [
        issue.model_dump(mode="json", exclude={"source": {"reference"}})
        for issue in issues if issue.severity == "blocker" and issue.code != "too_early"
    ]
    return income_tax._digest([
        sheet.book_year.model_dump(mode="json"),
        sheet.currency, worksheet.accounting_basis, worksheet.country_code,
        worksheet.edition.model_dump(mode="json") if worksheet.edition else None,
        sheet.opening_basis.model_dump(mode="json", exclude={"explanation_key"}),
        sheet.supplement_version, worksheet.allocation_version, rows, coverage, entries,
        contributions, [asset.model_dump(mode="json") for asset in assets],
        [item.model_dump(mode="json", include={"id", "version", "movement_date", "amount"})
         for item in projection.owner_movements],
        [source.model_dump(mode="json", include={"id", "allocation_mode", "splits"})
         for source in worksheet.sources],
        accounting_issues,
    ])


async def evaluate_book_year_on_snapshot(
    session: AsyncSession,
    identity: BookYearIdentity,
    *,
    now: datetime,
) -> BookYearEvaluation:
    """Evaluate the same facts in a read-only preview or a future guarded close."""
    local_time = _amsterdam_time(now)
    year = identity.year
    earliest = datetime(year + 1, 1, 1, tzinfo=CLOSE_TIMEZONE)
    year_record = await _year_record(session, identity)
    active = year_record.active_close_version if year_record is not None else None
    if active is not None:
        record = await _version(session, identity, active)
        frozen = _FrozenBooks.model_validate(record.payload)
        return BookYearEvaluation(BookYearPreview(
            book_year=identity, state="closed", active_version=active,
            basis_version=record.basis_version, earliest_close_at=earliest, ready=False,
            issues=[_issue(identity, "already_closed", target="book_year")],
            coverage=frozen.coverage, worksheet=frozen.worksheet,
        ), None, None, [])

    projection = await book_balance.project_book_on_snapshot(
        session, identity, read_prior_close_basis, recognition_through=local_time.date(),
    )
    worksheet = projection.worksheet
    owner_entry_ids = {
        item.bank_entry_id for item in projection.owner_movements if item.bank_entry_id is not None
    }
    bank = await evaluate_bank(session, projection.bank, worksheet.balance_sheet, owner_entry_ids)
    assets = await _read_assets(session, projection, local_time.date())
    issues = [
        *_balance_issues(worksheet), *bank.issues, *_filing_issues(worksheet),
        *_asset_issues(projection, assets),
    ]
    if local_time < earliest:
        issues.insert(0, _issue(identity, "too_early", target="book_year"))
    issues.sort(key=lambda issue: issue.severity != "blocker")
    return BookYearEvaluation(BookYearPreview(
        book_year=identity, state="open", active_version=None,
        basis_version=_basis(projection, bank, issues, assets), earliest_close_at=earliest,
        ready=not any(issue.severity == "blocker" for issue in issues),
        issues=issues, coverage=bank.coverage, worksheet=worksheet,
    ), projection, bank, assets)


async def read_preview(
    session: AsyncSession, company_id: UUID, year: int, *, now: datetime,
) -> BookYearPreview:
    await book_balance._begin(session, company_id)
    result = await evaluate_book_year_on_snapshot(
        session, book_balance.identify_book_year(company_id, year), now=now,
    )
    return result.preview


def _freeze(worksheet: AnnualIncomeTaxWorksheet) -> AnnualIncomeTaxWorksheet:
    assert worksheet.balance_sheet.opening_basis.kind in {"documented", "prior_close"}
    frozen = worksheet.model_copy(deep=True)
    frozen.basis_status = "finalized"
    for row in frozen.rows:
        row.provisional = False
        row.can_edit_supplement = False
    for _, _, cell in _cells(frozen):
        cell.can_edit = False
        cell.can_mark_not_applicable = False
    frozen.balance_sheet.opening_basis.provisional = False
    frozen.balance_sheet.equity_check.provisional = False
    return frozen


async def _capture_evidence(
    session: AsyncSession,
    projection: book_balance.BookSnapshotProjection,
    bank: BookBankReview,
    assets: list[BookCloseFixedAssetEvidence],
) -> BookCloseEvidence:
    worksheet = projection.worksheet
    identity = worksheet.balance_sheet.book_year
    references = {
        (ref.book_year.year, ref.version): ref.book_year for ref in projection.supplement_references
    }
    if version := worksheet.balance_sheet.supplement_version:
        references[identity.year, version] = identity
    return BookCloseEvidence(
        book_rows=[
            BookCloseRowEvidence(row_id=row_id, position=position, evidence=cell.evidence)
            for row_id, position, cell in _cells(worksheet) if cell.evidence
        ],
        accrual_sources=[
            BookCloseAccrualSource(
                id=item.id, kind=item.kind, document_id=item.document_id,
                document_reference=item.document_reference,
                related_document_id=item.related_document_id, recognized_on=item.recognized_on,
                amount=item.amount, side="income" if item.is_revenue else "expense",
                currency=item.currency, provisional=item.provisional,
            )
            for item in sorted(
                projection.contributions, key=lambda item: (item.recognized_on, item.id),
            )
        ],
        bank_entries=bank.entries,
        book_supplement_revisions=[
            await book_balance.read_supplement_revision_on_snapshot(session, reference, version)
            for (_, version), reference in sorted(references.items())
        ],
        allocation_revisions=[
            await income_tax.read_allocation_revision_on_snapshot(
                session, worksheet.edition, version,
            )
            for version in range(1, (worksheet.allocation_version or 0) + 1)
            if worksheet.edition is not None
        ],
        owner_movements=projection.owner_movements, fixed_assets=assets,
    )


async def capture_book_close(
    session: AsyncSession, company_id: UUID, year: int, actor_id: UUID, *, now: datetime,
) -> BookCloseVersionSummary:
    """Seed an isolated close through the real evaluator and immutable storage.

    The caller owns commit/rollback. This helper has no public route. The formal
    mutation will coordinate with all guarded writes before using the evaluator.
    """
    await book_balance._begin(session, company_id, write=True)
    identity = book_balance.identify_book_year(company_id, year)
    evaluation = await evaluate_book_year_on_snapshot(session, identity, now=now)
    if not evaluation.preview.ready:
        raise BookCloseNotReady(evaluation.preview)
    return await _store_book_close(session, evaluation, actor_id, now)


async def _store_book_close(
    session: AsyncSession, evaluation: BookYearEvaluation, actor_id: UUID, now: datetime,
) -> BookCloseVersionSummary:
    assert evaluation.projection is not None and evaluation.bank is not None
    identity = evaluation.preview.book_year
    worksheet = _freeze(evaluation.preview.worksheet)
    snapshot = _FrozenBooks(
        worksheet=worksheet, coverage=evaluation.bank.coverage,
        at_close_evidence=await _capture_evidence(
            session, evaluation.projection, evaluation.bank, evaluation.fixed_assets,
        ),
    )
    await book_balance.ensure_book_year(session, identity, worksheet.balance_sheet.currency)
    new_version = (await session.execute(
        update(BookYear).where(BookYear.id == identity.id, BookYear.active_close_version.is_(None))
        .values(close_version_counter=BookYear.close_version_counter + 1)
        .returning(BookYear.close_version_counter)
    )).scalar_one()
    record = BookCloseVersionRecord(
        company_id=identity.company_id, book_year_id=identity.id, version=new_version, id=uuid4(),
        actor_id=actor_id, closed_at=now, country_code=worksheet.country_code,
        availability=worksheet.availability, availability_key=worksheet.availability_key,
        edition_version=worksheet.edition.version if worksheet.edition else None,
        basis_version=evaluation.preview.basis_version, payload=snapshot.model_dump(mode="json"),
    )
    session.add(record)
    await session.flush()
    await session.execute(update(BookYear).where(BookYear.id == identity.id).values(
        active_close_version=record.version,
    ))
    return _summary(identity.year, record)


def _captured_bank_originals(snapshot: _FrozenBooks) -> Iterator[UUID | None]:
    for account in snapshot.coverage:
        yield from (period.import_id for period in account.periods)
        for boundary in (account.opening, account.closing):
            yield from (proof.bank_import_id for proof in boundary.evidence)
    for row in snapshot.at_close_evidence.book_rows:
        yield from (proof.bank_import_id for proof in row.evidence)
    for entry in snapshot.at_close_evidence.bank_entries:
        yield from (observation.reviewed.import_id for observation in entry.observations)


async def append_close_evidence(
    session: AsyncSession,
    company_id: UUID,
    year: int,
    version: int,
    evidence: BookCloseSubsequentEvidence,
) -> None:
    """Append typed evidence, retaining its original close version and source revision."""
    await book_balance._begin(session, company_id, write=True)
    await append_close_evidence_on_snapshot(
        session, book_balance.identify_book_year(company_id, year), version, evidence,
    )


async def append_close_evidence_on_snapshot(
    session: AsyncSession,
    identity: BookYearIdentity,
    version: int,
    evidence: BookCloseSubsequentEvidence,
) -> None:
    record = await _version(session, identity, version)
    snapshot = _FrozenBooks.model_validate(record.payload)
    if evidence.kind == "trace_link":
        entries = {entry.entry_id: entry for entry in snapshot.at_close_evidence.bank_entries}
        anchor = entries.get(evidence.entry_id) if evidence.entry_id is not None else None
        if anchor is None or evidence.link_revision is None or (
            evidence.link_revision <= (anchor.link_version or 0)
        ):
            raise ValueError("A supplemental link must follow an entry captured at close.")
    elif (
        evidence.import_id is not None
        and evidence.import_id in _captured_bank_originals(snapshot)
    ):
        raise ValueError("This original was already present at close.")
    session.add(BookCloseEvidenceRecord(
        company_id=identity.company_id, book_year_id=identity.id, version=version,
        **evidence.model_dump(),
    ))
    await session.flush()
