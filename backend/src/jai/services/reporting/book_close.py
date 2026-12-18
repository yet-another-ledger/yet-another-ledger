"""Evaluate and retain the annual books in a company-scoped transaction."""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Literal, cast
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import and_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from jai.models.book_year import (
    BookCloseCommandRecord,
    BookCloseEvidenceRecord,
    BookCloseVersionRecord,
    BookYear,
)
from jai.models.fixed_asset import FixedAsset, FixedAssetAnnualUse
from jai.schemas.bank import BankSourceRead
from jai.schemas.bank_owner import BankOwnerMovementRead
from jai.schemas.book_year import (
    BookCloseAccrualSource,
    BookCloseAccrualSourceChange,
    BookCloseAmountChange,
    BookCloseBankAccountChange,
    BookCloseBankAccountFacts,
    BookCloseBankCoverage,
    BookCloseBankEntryChange,
    BookCloseBankEntryEvidence,
    BookCloseBankEntryFacts,
    BookCloseCommand,
    BookCloseEvidence,
    BookCloseFixedAssetEvidence,
    BookCloseIssue,
    BookCloseIssueCode,
    BookCloseOwnerMovementChange,
    BookCloseOwnerMovementFacts,
    BookCloseResolution,
    BookCloseResolutionKind,
    BookCloseRowEvidence,
    BookCloseSource,
    BookCloseSourceKind,
    BookCloseSubsequentEvidence,
    BookCloseSubsequentExpenseAttachment,
    BookCloseSubsequentVatEvidence,
    BookCloseVersionComparison,
    BookCloseVersionDetail,
    BookCloseVersionHistory,
    BookCloseVersionSummary,
    BookCoverageBoundary,
    BookCoverageBoundaryFacts,
    BookCoveragePeriod,
    BookCoveragePeriodFacts,
    BookReopenAudit,
    BookReopenCommand,
    BookReopenResult,
    BookYearPreview,
    BookYearTransitionConflictCode,
    BookYearTransitionConflictDetail,
)
from jai.schemas.income_tax import (
    AnnualIncomeTaxWorksheet,
    BookAmount,
    BookBalanceTotals,
    BookPosition,
    BookRowId,
    BookYearIdentity,
    IncomeTaxSourceKind,
)
from jai.schemas.private_funding import BookOwnerFundingTotals
from jai.schemas.vat_balance import VatBalanceSavedBasis
from jai.services import book_guard
from jai.services.reporting import book_balance, filing, income_tax
from jai.services.reporting.book_balance_sources import ZERO
from jai.services.reporting.book_close_bank import (
    BookBankReview,
    evaluate_bank,
    project_bank_coverage,
)
from jai.services.reporting.book_close_expense import (
    capture_expense_attachments,
    open_expense_attachment,
    read_attachment_metadata,
    read_attachment_references,
    resolve_receipt_expense_ids,
)
from jai.services.reporting.book_close_groups import project_issue_groups
from jai.services.reporting.book_close_snapshot import (
    BookCloseNotFound as BookCloseNotFound,
)
from jai.services.reporting.book_close_snapshot import (
    FrozenBooks,
    append_close_evidence_on_snapshot,
    read_closed_vat_evidence,
    read_version_record,
    version_summary,
)
from jai.services.reporting.book_close_snapshot import (
    read_frozen_worksheet_on_snapshot as read_frozen_worksheet_on_snapshot,
)
from jai.services.reporting.private_funding import book_funding_basis, book_funding_facts
from jai.services.storage import Storage

CLOSE_TIMEZONE = ZoneInfo("Europe/Amsterdam")


class BookCloseNotReady(ValueError):
    def __init__(self, preview: BookYearPreview) -> None:
        super().__init__("The books are not ready to close.")
        self.preview = preview


class BookYearTransitionRejected(ValueError):
    def __init__(self, detail: BookYearTransitionConflictDetail) -> None:
        super().__init__(detail.code)
        self.detail = detail


@dataclass(slots=True)
class BookYearEvaluation:
    preview: BookYearPreview
    projection: book_balance.BookSnapshotProjection | None
    bank: BookBankReview | None
    fixed_assets: list[BookCloseFixedAssetEvidence]
    vat_basis: VatBalanceSavedBasis | None = None


def current_close_time() -> datetime:
    return datetime.now(UTC)


def _amsterdam_time(now: datetime) -> datetime:
    if now.utcoffset() is None:
        raise ValueError("The booking clock must return a timezone-aware instant.")
    return now.astimezone(CLOSE_TIMEZONE)


async def _year_record(session: AsyncSession, identity: BookYearIdentity) -> BookYear | None:
    return (await session.scalars(select(BookYear).where(BookYear.id == identity.id))).one_or_none()


def _reopen_audit(record: BookCloseCommandRecord) -> BookReopenAudit:
    assert record.kind == "reopen" and record.reason is not None
    return BookReopenAudit(
        reason=record.reason, actor_id=record.actor_id, reopened_at=record.recorded_at,
    )


async def _reopen_audits(
    session: AsyncSession, identity: BookYearIdentity, *versions: int,
) -> dict[int, BookReopenAudit]:
    statement = select(BookCloseCommandRecord).where(
        BookCloseCommandRecord.book_year_id == identity.id,
        BookCloseCommandRecord.kind == "reopen",
    )
    if versions:
        statement = statement.where(BookCloseCommandRecord.version.in_(versions))
    return {row.version: _reopen_audit(row) for row in await session.scalars(statement)}


async def read_prior_close_basis(
    session: AsyncSession, predecessor: BookYearIdentity,
) -> book_balance.PriorCloseBasis | None:
    """Supply Step 10 carryforward from the active immutable predecessor version."""
    year = await _year_record(session, predecessor)
    if year is None or year.active_close_version is None:
        return None
    record = await read_version_record(session, predecessor, year.active_close_version)
    snapshot = FrozenBooks.model_validate(record.payload)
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
    latest_version = record.close_version_counter if record is not None else 0
    audits = await _reopen_audits(session, identity)
    rows = await session.scalars(
        select(BookCloseVersionRecord)
        .where(BookCloseVersionRecord.book_year_id == identity.id)
        .order_by(BookCloseVersionRecord.version.desc())
    )
    return BookCloseVersionHistory(
        book_year=identity, state="closed" if active_version is not None else "open",
        active_version=active_version, latest_version=latest_version,
        versions=[
            version_summary(year, row).model_copy(update={"reopened": audits.get(row.version)})
            for row in rows
        ],
    )


async def read_version_detail(
    session: AsyncSession, company_id: UUID, year: int, version: int,
) -> BookCloseVersionDetail:
    await book_balance._begin(session, company_id)
    identity = book_balance.identify_book_year(company_id, year)
    record = await read_version_record(session, identity, version)
    snapshot = FrozenBooks.model_validate(record.payload)
    audits = await _reopen_audits(session, identity, version)
    later_evidence = await session.scalars(
        select(BookCloseEvidenceRecord)
        .where(
            BookCloseEvidenceRecord.book_year_id == identity.id,
            BookCloseEvidenceRecord.version == version,
        )
        .order_by(BookCloseEvidenceRecord.added_at, BookCloseEvidenceRecord.id)
    )
    subsequent: list[
        BookCloseSubsequentEvidence | BookCloseSubsequentExpenseAttachment
        | BookCloseSubsequentVatEvidence
    ] = [
        BookCloseSubsequentEvidence.model_validate(row, from_attributes=True)
        for row in later_evidence
    ]
    subsequent.extend(await read_closed_vat_evidence(session, identity, version))
    for attachment in await read_attachment_references(session, identity.id, version):
        metadata = read_attachment_metadata(attachment)
        if attachment.captured_at_close:
            snapshot.at_close_evidence.expense_attachments.append(metadata)
        else:
            subsequent.append(BookCloseSubsequentExpenseAttachment.model_validate(
                {**metadata.model_dump(), "kind": "expense_attachment"},
            ))
    from jai.services.reporting.vat_balance_save import subsequent as subsequent_vat

    return BookCloseVersionDetail(
        vat_basis=snapshot.vat_basis,
        subsequent_vat_basis_revisions=await subsequent_vat(
            session, identity, version, snapshot.vat_basis,
        ),
        book_year=identity,
        metadata=version_summary(year, record).model_copy(update={"reopened": audits.get(version)}),
        worksheet=snapshot.worksheet,
        coverage=snapshot.coverage, at_close_evidence=snapshot.at_close_evidence,
        subsequent_evidence=sorted(subsequent, key=lambda item: (item.added_at, item.id)),
    )


type _ComparisonKey = tuple[
    Literal["native_profit_loss", "profit_loss", "balance_sheet", "totals"],
    str,
    BookPosition | None,
]


def _comparison_amounts(
    worksheet: AnnualIncomeTaxWorksheet, *, filing_rows_comparable: bool,
) -> dict[_ComparisonKey, Decimal | None]:
    amounts: dict[_ComparisonKey, Decimal | None] = {}
    if profit_loss := worksheet.profit_loss:
        amounts.update({
            ("native_profit_loss", "revenue", "period"): profit_loss.revenue,
            ("native_profit_loss", "expenses", "period"): profit_loss.expenses,
            ("native_profit_loss", "profit", "period"): profit_loss.profit,
            ("native_profit_loss", "fixed_asset_depreciation", "period"):
                profit_loss.fixed_asset_depreciation,
        })
    if filing_rows_comparable:
        amounts.update({
            ("profit_loss", row.id, "period"): row.amount
            for row in worksheet.rows if row.section == "profit_loss"
        })
    amounts.update({
        ("balance_sheet", row_id, position): cell.amount
        for row_id, position, cell in _cells(worksheet)
    })
    sheet = worksheet.balance_sheet
    totals_by_position: dict[BookPosition, BookBalanceTotals] = {
        "opening": sheet.opening_totals,
        "closing": sheet.closing_totals,
    }
    for position, totals in totals_by_position.items():
        amounts["totals", "assets", position] = totals.assets
        amounts["totals", "liabilities", position] = totals.liabilities
        amounts["totals", "equity", position] = totals.equity
        amounts["totals", "liabilities_and_equity", position] = totals.liabilities_and_equity
    amounts["totals", "book_profit", "period"] = sheet.equity_check.book_profit
    return amounts


def _accrual_source_key(
    source: BookCloseAccrualSource,
) -> tuple[IncomeTaxSourceKind, UUID, date | None]:
    # One asset contributes once per month. Other documents contribute once per book year.
    period = (
        source.recognized_on.replace(day=1) if source.kind == "fixed_asset_depreciation" else None
    )
    return source.kind, source.document_id, period


def _accrual_source_facts(
    source: BookCloseAccrualSource,
) -> tuple[date, Decimal, UUID | None, str | None]:
    return source.recognized_on, source.amount, source.related_document_id, source.currency


def _accrual_source_changes(
    before: list[BookCloseAccrualSource], after: list[BookCloseAccrualSource],
) -> list[BookCloseAccrualSourceChange]:
    previous_sources = {_accrual_source_key(source): source for source in before}
    current_sources = {_accrual_source_key(source): source for source in after}
    changes = []
    for key in dict.fromkeys([*previous_sources, *current_sources]):
        previous = previous_sources.get(key)
        current = current_sources.get(key)
        if (
            previous is None or current is None
            or _accrual_source_facts(previous) != _accrual_source_facts(current)
        ):
            changes.append(BookCloseAccrualSourceChange(previous=previous, current=current))
    return changes


def _bank_accounting_facts(entry: BookCloseBankEntryEvidence) -> tuple[object, ...]:
    decision = entry.classification_revision
    vat = decision.vat if decision else None
    return (
        entry.source_id, entry.amount, entry.booking_on, entry.accounting_year,
        entry.classification,
        decision.recognized_date if decision else None,
        decision.manual_movement_id if decision else None,
        decision.counterpart_entry_id if decision else None,
        decision.reimbursement if decision else None,
        (vat.tax_year, vat.quarter) if vat else None,
    )


def _bank_entry_facts(
    entry: BookCloseBankEntryEvidence | None, account_labels: dict[UUID, str],
) -> BookCloseBankEntryFacts | None:
    if entry is None:
        return None
    return BookCloseBankEntryFacts(
        source_id=entry.source_id, account_label=account_labels.get(entry.source_id),
        amount=entry.amount, booking_on=entry.booking_on, accounting_year=entry.accounting_year,
        classification=entry.classification, classification_version=entry.classification_version,
        classification_revision=entry.classification_revision,
    )


def _bank_entry_changes(before: FrozenBooks, after: FrozenBooks) -> list[BookCloseBankEntryChange]:
    previous_entries = {entry.entry_id: entry for entry in before.at_close_evidence.bank_entries}
    current_entries = {entry.entry_id: entry for entry in after.at_close_evidence.bank_entries}
    previous_accounts = {account.source_id: account.label for account in before.coverage}
    current_accounts = {account.source_id: account.label for account in after.coverage}
    changes = []
    for entry_id in dict.fromkeys([*previous_entries, *current_entries]):
        previous = previous_entries.get(entry_id)
        current = current_entries.get(entry_id)
        if (
            previous is None or current is None
            or _bank_accounting_facts(previous) != _bank_accounting_facts(current)
        ):
            changes.append(BookCloseBankEntryChange(
                entry_id=entry_id, previous=_bank_entry_facts(previous, previous_accounts),
                current=_bank_entry_facts(current, current_accounts),
            ))
    return changes


def _coverage_period_facts(periods: list[BookCoveragePeriod]) -> list[BookCoveragePeriodFacts]:
    # Different statement files can prove the same interval. Join overlapping
    # and adjacent ranges of equal status before comparing the coverage itself.
    merged: list[BookCoveragePeriodFacts] = []
    for period in sorted(periods, key=lambda item: (item.status, item.start, item.end)):
        if (
            merged and merged[-1].status == period.status
            and (period.start - merged[-1].end).days <= 1
        ):
            merged[-1].end = max(merged[-1].end, period.end)
        else:
            merged.append(BookCoveragePeriodFacts(
                start=period.start, end=period.end, status=period.status,
            ))
    return sorted(merged, key=lambda item: (item.start, item.end, item.status))


def _coverage_boundary_facts(boundary: BookCoverageBoundary) -> BookCoverageBoundaryFacts:
    return BookCoverageBoundaryFacts(
        status=boundary.status, signed_balance=boundary.signed_balance,
        asset_amount=boundary.asset_amount, overdraft_amount=boundary.overdraft_amount,
    )


def _bank_account_facts(account: BookCloseBankCoverage) -> BookCloseBankAccountFacts:
    return BookCloseBankAccountFacts(
        label=account.label, opening_revision=account.opening_revision,
        closed_on=account.account_closure.closed_on if account.account_closure else None,
        opening=_coverage_boundary_facts(account.opening),
        closing=_coverage_boundary_facts(account.closing),
        periods=_coverage_period_facts(account.periods),
    )


def _bank_account_changes(
    before: list[BookCloseBankCoverage], after: list[BookCloseBankCoverage],
) -> list[BookCloseBankAccountChange]:
    previous_accounts = {account.source_id: _bank_account_facts(account) for account in before}
    current_accounts = {account.source_id: _bank_account_facts(account) for account in after}
    display_fields = {"label", "opening_revision"}
    changes = []
    for source_id in sorted(previous_accounts.keys() | current_accounts.keys()):
        previous = previous_accounts.get(source_id)
        current = current_accounts.get(source_id)
        if (
            previous is None or current is None
            or previous.model_dump(exclude=display_fields)
            != current.model_dump(exclude=display_fields)
        ):
            changes.append(BookCloseBankAccountChange(
                source_id=source_id, previous=previous, current=current,
            ))
    return changes


def _owner_movement_changes(
    before: list[BankOwnerMovementRead], after: list[BankOwnerMovementRead],
) -> list[BookCloseOwnerMovementChange]:
    previous_movements = {
        movement.id: BookCloseOwnerMovementFacts.model_validate(movement, from_attributes=True)
        for movement in before
    }
    current_movements = {
        movement.id: BookCloseOwnerMovementFacts.model_validate(movement, from_attributes=True)
        for movement in after
    }
    changes = []
    for movement_id in sorted(previous_movements.keys() | current_movements.keys()):
        previous = previous_movements.get(movement_id)
        current = current_movements.get(movement_id)
        if (
            (previous is None or previous.status == "VOID")
            and (current is None or current.status == "VOID")
        ):
            continue
        if (
            previous is None or current is None
            or previous.model_dump(exclude={"version"}) != current.model_dump(exclude={"version"})
        ):
            changes.append(BookCloseOwnerMovementChange(
                movement_id=movement_id, previous=previous, current=current,
            ))
    return changes


async def compare_versions(
    session: AsyncSession, company_id: UUID, year: int, version: int, previous_version: int,
) -> BookCloseVersionComparison:
    await book_balance._begin(session, company_id)
    identity = book_balance.identify_book_year(company_id, year)
    current = await read_version_record(session, identity, version)
    previous = await read_version_record(session, identity, previous_version)
    audits = await _reopen_audits(session, identity, version, previous_version)
    previous_summary = version_summary(year, previous)
    current_summary = version_summary(year, current)
    filing_rows_comparable = (
        previous_summary.edition is not None and previous_summary.edition == current_summary.edition
    )
    previous_books = FrozenBooks.model_validate(previous.payload)
    current_books = FrozenBooks.model_validate(current.payload)
    before = _comparison_amounts(
        previous_books.worksheet, filing_rows_comparable=filing_rows_comparable,
    )
    after = _comparison_amounts(
        current_books.worksheet, filing_rows_comparable=filing_rows_comparable,
    )
    filing_labels = {
        row.id: row.label
        for books in (previous_books, current_books)
        for row in books.worksheet.rows if row.section == "profit_loss"
    }
    changes = []
    for key in dict.fromkeys([*before, *after]):
        previous_amount, amount = before.get(key), after.get(key)
        if previous_amount != amount:
            section, row_id, position = key
            changes.append(BookCloseAmountChange(
                section=section, row_id=row_id, position=position,
                previous_amount=previous_amount, amount=amount,
                label=filing_labels.get(row_id) if section == "profit_loss" else None,
                delta=(
                    amount - previous_amount
                    if amount is not None and previous_amount is not None else None
                ),
            ))
    before_funding = previous_books.worksheet.balance_sheet.private_funding
    after_funding = current_books.worksheet.balance_sheet.private_funding
    before_vat = previous_books.vat_basis
    after_vat = current_books.vat_basis
    return BookCloseVersionComparison(
        previous_vat_basis=before_vat, current_vat_basis=after_vat,
        vat_basis_changed=(before_vat.financial_basis if before_vat else None)
        != (after_vat.financial_basis if after_vat else None),
        vat_evidence_changed=bool(
            before_vat and after_vat and (
                before_vat.quarters != after_vat.quarters
                or before_vat.opening_items != after_vat.opening_items
                or before_vat.adjustments != after_vat.adjustments
                or before_vat.inherited_adjustments != after_vat.inherited_adjustments
                or before_vat.filing_adjustments != after_vat.filing_adjustments
                or before_vat.settlements != after_vat.settlements
                or before_vat.manual_balance != after_vat.manual_balance
            )
        ),
        previous_owner_funding=(
            BookOwnerFundingTotals.model_validate(before_funding.model_dump())
            if before_funding else None
        ),
        current_owner_funding=(
            BookOwnerFundingTotals.model_validate(after_funding.model_dump())
            if after_funding else None
        ),
        funding_sources_changed=(
            (book_funding_facts(before_funding) if before_funding else None)
            != (book_funding_facts(after_funding) if after_funding else None)
        ),
        book_year=identity,
        previous=previous_summary.model_copy(
            update={"reopened": audits.get(previous_version)},
        ),
        current=current_summary.model_copy(update={"reopened": audits.get(version)}),
        filing_rows_comparable=filing_rows_comparable,
        changes=changes,
        source_changes=_accrual_source_changes(
            previous_books.at_close_evidence.accrual_sources,
            current_books.at_close_evidence.accrual_sources,
        ),
        bank_changes=_bank_entry_changes(previous_books, current_books),
        account_changes=_bank_account_changes(previous_books.coverage, current_books.coverage),
        owner_movement_changes=_owner_movement_changes(
            previous_books.at_close_evidence.owner_movements,
            current_books.at_close_evidence.owner_movements,
        ),
    )


async def read_version_attachment(
    session: AsyncSession, company_id: UUID, year: int, version: int,
    attachment_id: UUID, storage: Storage,
) -> tuple[bytes, str, str]:
    await book_balance._begin(session, company_id)
    identity = book_balance.identify_book_year(company_id, year)
    return await open_expense_attachment(session, identity.id, version, attachment_id, storage)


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


def _opening_impact(projection: book_balance.BookSnapshotProjection) -> tuple[object, ...]:
    sheet = projection.worksheet.balance_sheet
    coverage, carry_differences = project_bank_coverage(projection.bank, sheet)
    return (
        sheet.opening_basis.kind,
        # A confirmed baseline is itself a dated fact even if an accepted
        # statement can separately prove the same cutoff totals.
        [
            (
                source.id, source.opening.opening_date, source.opening.balance,
            )
            for source in projection.bank.sources if source.opening is not None
            and source.opening.opening_date.year == sheet.book_year.year
        ],
        [
            (
                row, position, cell.native_amount, cell.supplemental_amount, cell.amount,
                cell.status, cell.supplement_status, cell.bank_discrepancies,
                [(account.source_id, account.status, account.native_amount)
                 for account in cell.bank_accounts],
            )
            for row, position, cell in _cells(projection.worksheet)
        ],
        [
            (
                item.source_id, item.opening.status, item.opening.signed_balance,
                item.closing.status, item.closing.signed_balance,
                item.account_closure.closed_on if item.account_closure is not None else None,
                [(period.start, period.end, period.status) for period in item.periods],
            )
            for item in coverage
        ],
        carry_differences,
    )


async def guard_bank_opening(
    session: AsyncSession, company_id: UUID, candidate: BankSourceRead,
) -> None:
    """Compare the live cutoff and close coverage before inserting an opening revision."""
    closed = await book_guard.closed_years(session)
    affected = set()
    for year in closed:
        identity = book_balance.identify_book_year(company_id, year)
        cutoff = date(year, 12, 31)
        before = await book_balance.project_book_on_snapshot(
            session, identity, read_prior_close_basis, recognition_through=cutoff,
        )
        after = await book_balance.project_book_on_snapshot(
            session, identity, read_prior_close_basis, recognition_through=cutoff,
            bank_source_override=candidate,
        )
        if _opening_impact(before) != _opening_impact(after):
            affected.add(year)
    book_guard.require_open(closed, affected)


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
    unresolved_funding = False
    if sheet.private_funding is not None:
        seen_frozen_targets = set()
        for overlap in sheet.private_funding.frozen_overlaps:
            target = overlap.target
            if target.id in seen_frozen_targets:
                continue
            seen_frozen_targets.add(target.id)
            unresolved_funding = True
            yield _issue(
                identity, "private_funding_overlap", kind="private_funding",
                target="private_funding", resource_id=target.id, reference=target.reference,
                row_id="owner_contributions", position="period", amount=target.amount,
            )
        for item in sheet.private_funding.items:
            if item.net_amount is None:
                funding_code: BookCloseIssueCode = "private_funding_basis_missing"
            elif any(pair.state != "resolved" for pair in item.overlaps):
                funding_code = "private_funding_overlap"
            else:
                continue
            unresolved_funding = True
            yield _issue(
                identity, funding_code, kind="private_funding", target="private_funding",
                resource_id=item.source.expense_id, reference=item.source.reference,
                row_id="owner_contributions", position="period", amount=item.source.amount,
            )
    for row_id, position, cell in _cells(worksheet):
        code: BookCloseIssueCode | None = None
        if cell.supplement_status == "needs_review":
            code = "book_input_needs_review"
        elif cell.status == "unknown" and not (
            row_id == "owner_contributions" and unresolved_funding
        ):
            code = "book_amount_unknown"
        if code is not None:
            yield _issue(
                identity, code, kind="book_row", target="book_amount",
                row_id=row_id, position=position, amount=cell.amount,
            )


async def _filing_issues(
    session: AsyncSession, worksheet: AnnualIncomeTaxWorksheet,
) -> list[BookCloseIssue]:
    issues: list[BookCloseIssue] = []
    identity = worksheet.balance_sheet.book_year
    if worksheet.accounting_basis in {"mixed_currency", "unknown_currency"} or (
        worksheet.accounting_basis != "empty"
        and worksheet.currency != worksheet.balance_sheet.currency
    ):
        issues.append(_issue(identity, "accounting_basis_unavailable"))
    if worksheet.availability != "supported":
        issues.append(_issue(
            identity, "filing_edition_unavailable", severity="notice",
            kind="filing", target="filing", reference=worksheet.country_code,
        ))
    elif (
        worksheet.unassigned_source_ids
        or worksheet.accounting_basis == "unsupported_currency"
        or await filing.has_pending_draft_inputs_on_snapshot(session, worksheet)
    ):
        issues.append(_issue(
            identity, "filing_inputs_pending", severity="notice", kind="filing", target="filing",
        ))
    for row in worksheet.rows:
        if row.section == "profit_loss" and row.supplement_needs_review:
            issues.append(_issue(
                identity, "profit_loss_input_needs_review",
                kind="income_tax_row", target="income_tax_row", row_id=row.id,
            ))
    return issues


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
    vat_basis: VatBalanceSavedBasis | None = None,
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
    for data, entry in zip(entries, bank.entries, strict=True):
        decision = entry.classification_revision
        if decision is not None and decision.reimbursement is not None:
            data["reimbursement"] = decision.reimbursement.model_dump(mode="json")
        if decision is not None and decision.vat is not None:
            # Evidence-only successor revisions preserve the signed amount and period.
            data.pop("classification_version")
            data["vat"] = decision.vat.model_dump(mode="json", exclude={"reference"})
    contributions = [
        (
            source.id, source.recognized_on.isoformat(), str(source.amount), source.currency,
            source.provisional,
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
        book_funding_basis(sheet.private_funding) if sheet.private_funding else None,
        vat_basis.financial_basis if vat_basis else None,
    ])


async def evaluate_book_year_on_snapshot(
    session: AsyncSession,
    identity: BookYearIdentity,
    *,
    now: datetime,
) -> BookYearEvaluation:
    """Evaluate the same facts in a read-only preview or a guarded close."""
    local_time = _amsterdam_time(now)
    year = identity.year
    earliest = datetime(year + 1, 1, 1, tzinfo=CLOSE_TIMEZONE)
    year_record = await _year_record(session, identity)
    active = year_record.active_close_version if year_record is not None else None
    latest = year_record.close_version_counter if year_record is not None else 0
    if active is not None:
        record = await read_version_record(session, identity, active)
        frozen = FrozenBooks.model_validate(record.payload)
        issues = [_issue(identity, "already_closed", target="book_year")]
        return BookYearEvaluation(BookYearPreview(
            book_year=identity, state="closed", active_version=active, latest_version=latest,
            basis_version=record.basis_version, earliest_close_at=earliest, ready=False,
            issues=issues, issue_groups=await project_issue_groups(session, year, issues),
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
    filing_issues = await _filing_issues(session, worksheet)
    issues = [
        *_balance_issues(worksheet), *bank.issues, *filing_issues,
        *_asset_issues(projection, assets),
    ]
    from jai.services.reporting import vat_balance
    from jai.services.reporting.vat_balance_save import latest as latest_vat_basis

    accepted_vat = await latest_vat_basis(session, identity)
    if accepted_vat is not None:
        vat_review = await vat_balance.project_on_snapshot(
            session, identity.company_id, year, now=now, sheet=worksheet.balance_sheet,
        )
        if vat_review.requires_reconfirmation:
            issues.extend(
                _issue(
                    identity, "vat_balance_reconfirmation", kind="vat_balance",
                    target="vat_balance", row_id=cell.row, position="closing",
                ) for cell in vat_review.cells
            )
            accepted_vat = None
    if local_time < earliest:
        issues.insert(0, _issue(identity, "too_early", target="book_year"))
    issues.sort(key=lambda issue: issue.severity != "blocker")
    return BookYearEvaluation(BookYearPreview(
        book_year=identity, state="open", active_version=None, latest_version=latest,
        basis_version=_basis(projection, bank, issues, assets, accepted_vat),
        earliest_close_at=earliest,
        ready=not any(issue.severity == "blocker" for issue in issues),
        issues=issues, issue_groups=await project_issue_groups(session, year, issues),
        coverage=bank.coverage, worksheet=worksheet,
    ), projection, bank, assets, accepted_vat)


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
    sheet = frozen.balance_sheet
    sheet.legacy_funding_close = None
    sheet.legacy_owner_contributions = None
    if sheet.private_funding is not None:
        sheet.private_funding.closed = True
        for item in sheet.private_funding.items:
            for pair in item.overlaps:
                pair.allowed_actions = []
                pair.maximum_coverage = None
    sheet.equity_check.provisional = False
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


def _transition_conflict(
    code: BookYearTransitionConflictCode,
    identity: BookYearIdentity,
    *,
    latest: int,
    active: int | None,
    preview: BookYearPreview | None = None,
    successor: int | None = None,
) -> BookYearTransitionRejected:
    return BookYearTransitionRejected(BookYearTransitionConflictDetail(
        code=code, year=identity.year, current_version=latest, active_version=active,
        preview=preview, successor_year=successor,
    ))


async def _accepted_command(
    session: AsyncSession, command_id: UUID,
) -> BookCloseCommandRecord | None:
    return (await session.scalars(select(BookCloseCommandRecord).where(
        BookCloseCommandRecord.command_id == command_id,
    ))).one_or_none()


async def close_book_year_on_snapshot(
    session: AsyncSession,
    company_id: UUID,
    actor_id: UUID,
    year: int,
    command: BookCloseCommand,
    *,
    now: datetime,
) -> BookCloseVersionSummary:
    """Freeze the reviewed basis on the caller's company-locked transaction."""
    identity = book_balance.identify_book_year(company_id, year)
    recorded = await _accepted_command(session, command.command_id)
    if (
        recorded is not None
        and recorded.kind == "close"
        and recorded.actor_id == actor_id
        and recorded.book_year_id == identity.id
        and recorded.version == command.expected_version + 1
    ):
        frozen = await read_version_record(session, identity, recorded.version)
        if frozen.basis_version == command.expected_basis:
            return version_summary(year, frozen)

    evaluation = await evaluate_book_year_on_snapshot(session, identity, now=now)
    preview = evaluation.preview
    code: BookYearTransitionConflictCode | None = None
    if recorded is not None:
        code = "command_id_conflict"
    elif preview.latest_version != command.expected_version:
        code = "version_conflict"
    elif preview.basis_version != command.expected_basis:
        code = "basis_conflict"
    elif not preview.ready:
        code = "book_close_not_ready"
    if code is not None:
        raise _transition_conflict(
            code, identity, latest=preview.latest_version, active=preview.active_version,
            preview=preview,
        )

    stamp = now.astimezone(UTC)
    closed = await _store_book_close(session, evaluation, actor_id, stamp)
    session.add(BookCloseCommandRecord(
        company_id=company_id, book_year_id=identity.id, version=closed.version,
        command_id=command.command_id, kind="close", actor_id=actor_id, recorded_at=stamp,
    ))
    await session.flush()
    return closed


async def reopen_book_year_on_snapshot(
    session: AsyncSession,
    company_id: UUID,
    actor_id: UUID,
    year: int,
    command: BookReopenCommand,
    *,
    now: datetime,
) -> BookReopenResult:
    """Retain the exact version and reason while reopening under the company lock."""
    identity = book_balance.identify_book_year(company_id, year)
    recorded = await _accepted_command(session, command.command_id)
    if (
        recorded is not None
        and recorded.kind == "reopen"
        and recorded.actor_id == actor_id
        and recorded.book_year_id == identity.id
        and recorded.version == command.expected_version
        and recorded.reason == command.reason
    ):
        return BookReopenResult(
            book_year=identity, version=recorded.version, reopened=_reopen_audit(recorded),
        )

    books = await _year_record(session, identity)
    active = books.active_close_version if books is not None else None
    latest = books.close_version_counter if books is not None else 0
    code: BookYearTransitionConflictCode | None = None
    if recorded is not None:
        code = "command_id_conflict"
    elif latest != command.expected_version:
        code = "version_conflict"
    elif active is None:
        code = "book_year_not_closed"
    if code is not None:
        raise _transition_conflict(code, identity, latest=latest, active=active)

    successor = await session.scalar(select(BookYear.year).where(
        BookYear.year > year, BookYear.active_close_version.is_not(None),
    ).order_by(BookYear.year.desc()).limit(1))
    if successor is not None:
        raise _transition_conflict(
            "reopen_successor_first", identity, latest=latest, active=active, successor=successor,
        )

    audit = BookCloseCommandRecord(
        company_id=company_id, book_year_id=identity.id, version=command.expected_version,
        command_id=command.command_id, kind="reopen", actor_id=actor_id,
        recorded_at=_amsterdam_time(now).astimezone(UTC), reason=command.reason,
    )
    session.add(audit)
    await session.flush()
    await session.execute(update(BookYear).where(
        BookYear.id == identity.id, BookYear.active_close_version == command.expected_version,
    ).values(active_close_version=None))
    return BookReopenResult(
        book_year=identity, version=command.expected_version, reopened=_reopen_audit(audit),
    )


async def capture_book_close(
    session: AsyncSession, company_id: UUID, year: int, actor_id: UUID, *, now: datetime,
) -> BookCloseVersionSummary:
    """Seed an isolated close through the real evaluator and immutable storage.

    The caller owns commit/rollback. This helper has no public route.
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
    evidence = await _capture_evidence(
        session, evaluation.projection, evaluation.bank, evaluation.fixed_assets,
    )
    expense_ids = await resolve_receipt_expense_ids(
        session, identity.company_id, identity.year, evidence,
    )
    vat_basis = evaluation.vat_basis
    if vat_basis is not None:
        from jai.services.reporting.vat_balance_save import for_cutoff

        vat_basis = for_cutoff(vat_basis)
    snapshot = FrozenBooks(
        worksheet=worksheet, coverage=evaluation.bank.coverage, at_close_evidence=evidence,
        receipt_expense_ids=expense_ids, vat_basis=vat_basis,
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
    await capture_expense_attachments(session, record, expense_ids)
    await session.execute(update(BookYear).where(BookYear.id == identity.id).values(
        active_close_version=record.version,
    ))
    return version_summary(identity.year, record)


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
