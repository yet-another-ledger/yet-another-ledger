"""Annual worksheet and versioned recognized-source allocations."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections import defaultdict
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Literal, cast

from pydantic import TypeAdapter
from sqlalchemy import and_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from jai.db import set_rls_company
from jai.models.book_year import BookCloseVersionRecord, BookYear
from jai.models.company import Company
from jai.models.income_tax import (
    IncomeTaxAllocationRevisionRecord as RevisionRecord,
)
from jai.models.income_tax import (
    IncomeTaxAllocationSourceRecord as SourceRecord,
)
from jai.models.income_tax import (
    IncomeTaxAllocationSplitRecord as SplitRecord,
)
from jai.models.income_tax import (
    IncomeTaxSupplementRecord as SupplementRecord,
)
from jai.schemas.income_tax import (
    IncomeTaxAccountingBasis,
    IncomeTaxAllocationChange,
    IncomeTaxAllocationCommand,
    IncomeTaxAllocationErrorCode,
    IncomeTaxAllocationErrorDetail,
    IncomeTaxAllocationIssue,
    IncomeTaxAllocationRevision,
    IncomeTaxAmountSupplement,
    IncomeTaxEdition,
    IncomeTaxInputStatus,
    IncomeTaxProfitLoss,
    IncomeTaxRow,
    IncomeTaxRowDefinition,
    IncomeTaxSource,
    IncomeTaxSplit,
    IncomeTaxSupplement,
    IncomeTaxSupplementChange,
    IncomeTaxWorksheet,
)
from jai.services import book_guard
from jai.services.money import quantize_to_minor_unit
from jai.services.reporting.book_predecessor import allocation_revision_exists
from jai.services.reporting.income_tax_catalogue import (
    Edition,
    EditionResolution,
    countries_with_edition_version,
    resolve_edition,
)
from jai.services.reporting.pl import ProfitLossContribution, read_profit_loss_contributions

_ZERO = Decimal("0.00")
_SUPPLEMENT = TypeAdapter[IncomeTaxSupplement](IncomeTaxSupplement)
_SOURCES = TypeAdapter(list[IncomeTaxSource])


class IncomeTaxAllocationRejected(Exception):
    def __init__(self, http_status: int, detail: IncomeTaxAllocationErrorDetail) -> None:
        super().__init__(detail.code)
        self.http_status = http_status
        self.detail = detail


def _reject(
    status: int,
    code: IncomeTaxAllocationErrorCode,
    worksheet: IncomeTaxWorksheet | None = None,
    issues: list[IncomeTaxAllocationIssue] | None = None,
) -> IncomeTaxAllocationRejected:
    return IncomeTaxAllocationRejected(status, IncomeTaxAllocationErrorDetail(
        code=code,
        current_version=worksheet.allocation_version if worksheet is not None else None,
        current_basis=worksheet.basis_version if worksheet is not None else None,
        issues=issues or [],
    ))


def _digest(data: object) -> str:
    return hashlib.sha256(json.dumps(
        data, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode()).hexdigest()


def _source_basis(source: IncomeTaxSource) -> str:
    return _digest(source.model_dump(mode="json"))


def _money(amount: Decimal) -> Decimal:
    return quantize_to_minor_unit(amount) if amount else _ZERO


def _native_source(edition: Edition, contribution: ProfitLossContribution) -> IncomeTaxSource:
    automatic_row = edition.automatic_rows.get(contribution.kind)
    required_row = edition.required_rows.get(contribution.kind)
    direction = "add" if contribution.is_revenue else "deduct"
    if required_row is None:
        eligible = [
            row.id for row in edition.rows
            if row.section == "profit_loss" and row.input_mode == "allocation"
            and row.sign == direction
        ]
    else:
        eligible = [required_row]
    amount = _money(contribution.amount)
    return IncomeTaxSource(
        id=contribution.id, kind=contribution.kind, document_id=contribution.document_id,
        document_reference=contribution.document_reference,
        related_document_id=contribution.related_document_id, category_id=contribution.category_id,
        category_label=contribution.category_label, recognized_on=contribution.recognized_on,
        side="income" if contribution.is_revenue else "expense", amount=amount,
        currency=contribution.currency,
        provisional=contribution.provisional, automatic_row_id=automatic_row,
        eligible_row_ids=eligible, allocation_mode="automatic" if automatic_row else "unassigned",
        can_restore_automatic=False,
        splits=[IncomeTaxSplit(row_id=automatic_row, amount=amount)] if automatic_row else [],
    )


def _source_with_splits(
    source: IncomeTaxSource,
    mode: Literal["manual", "unassigned"],
    splits: list[IncomeTaxSplit],
) -> IncomeTaxSource:
    return source.model_copy(update={
        "allocation_mode": mode, "splits": splits, "can_restore_automatic": True,
    })


async def _begin(session: AsyncSession, company_id: uuid.UUID) -> None:
    await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    await set_rls_company(session, company_id)


@dataclass(slots=True)
class _Projection:
    resolution: EditionResolution
    year: int
    currency: str | None
    accounting_basis: IncomeTaxAccountingBasis
    contributions: list[ProfitLossContribution]
    version: int | None = None
    basis: str | None = None
    native_sources: dict[str, IncomeTaxSource] = field(default_factory=dict)
    effective_sources: dict[str, IncomeTaxSource] = field(default_factory=dict)
    supplements: dict[str, IncomeTaxSupplement] = field(default_factory=dict)


def _accounting_basis(
    contributions: list[ProfitLossContribution], expected_currency: str,
) -> tuple[IncomeTaxAccountingBasis, str | None]:
    currencies = {contribution.currency for contribution in contributions}
    if not currencies:
        return "empty", expected_currency
    if None in currencies:
        return "unknown_currency", None
    if len(currencies) > 1:
        return "mixed_currency", None
    currency = currencies.pop()
    return ("supported" if currency == expected_currency else "unsupported_currency"), currency


async def _latest_source_allocations(
    session: AsyncSession,
    edition: IncomeTaxEdition,
) -> dict[str, tuple[SourceRecord, list[IncomeTaxSplit]]]:
    latest = (
        select(SourceRecord.company_id, SourceRecord.source_id, SourceRecord.version)
        .where(
            SourceRecord.tax_year == edition.year,
            SourceRecord.country_code == edition.country_code,
            SourceRecord.edition_version == edition.version,
        )
        .distinct(SourceRecord.company_id, SourceRecord.source_id)
        .order_by(SourceRecord.company_id, SourceRecord.source_id, SourceRecord.version.desc())
        .subquery()
    )
    rows = await session.execute(
        select(SourceRecord, SplitRecord)
        .join(latest, and_(
            SourceRecord.company_id == latest.c.company_id,
            SourceRecord.source_id == latest.c.source_id,
            SourceRecord.version == latest.c.version,
        ))
        .outerjoin(SplitRecord, and_(
            SplitRecord.company_id == SourceRecord.company_id,
            SplitRecord.tax_year == SourceRecord.tax_year,
            SplitRecord.country_code == SourceRecord.country_code,
            SplitRecord.edition_version == SourceRecord.edition_version,
            SplitRecord.version == SourceRecord.version,
            SplitRecord.source_id == SourceRecord.source_id,
            SplitRecord.is_previous.is_(False),
        ))
        .where(
            SourceRecord.tax_year == edition.year,
            SourceRecord.country_code == edition.country_code,
            SourceRecord.edition_version == edition.version,
        )
        .order_by(SourceRecord.source_id, SplitRecord.row_id)
    )
    current: dict[str, tuple[SourceRecord, list[IncomeTaxSplit]]] = {}
    for saved, split in rows:
        if saved.source_snapshot.get("allocation_mode") != "manual":
            continue
        _, splits = current.setdefault(saved.source_id, (saved, []))
        if split is not None:
            splits.append(IncomeTaxSplit(row_id=split.row_id, amount=_money(split.amount)))
    return current


async def _latest_supplements(
    session: AsyncSession, edition: IncomeTaxEdition,
) -> dict[str, IncomeTaxSupplement]:
    rows = await session.scalars(
        select(SupplementRecord)
        .where(
            SupplementRecord.tax_year == edition.year,
            SupplementRecord.country_code == edition.country_code,
            SupplementRecord.edition_version == edition.version,
        )
        .distinct(SupplementRecord.company_id, SupplementRecord.row_id)
        .order_by(
            SupplementRecord.company_id, SupplementRecord.row_id, SupplementRecord.version.desc(),
        )
    )
    latest: dict[str, IncomeTaxSupplement] = {}
    for row in rows:
        if (decision := _read_supplement(row.kind, row.amount, row.source_reference)) is not None:
            latest[row.row_id] = decision
    return latest


def _read_supplement(
    kind: str | None, amount: Decimal | None, source_reference: str | None,
) -> IncomeTaxSupplement | None:
    if kind is None:
        return None
    data: dict[str, object] = {"kind": kind, "source_reference": source_reference}
    if amount is not None:
        data["amount"] = _money(amount)
    return _SUPPLEMENT.validate_python(data)


async def _load_projection(
    session: AsyncSession, company_id: uuid.UUID, year: int,
    *,
    recognition_through: date | None = None,
) -> _Projection:
    country = await session.scalar(select(Company.country_code).where(Company.id == company_id))
    resolution = resolve_edition(country, year)
    edition = resolution.edition
    contributions = await read_profit_loss_contributions(
        session, company_id, date(year, 1, 1), date(year, 12, 31),
        recognition_through=recognition_through,
    )
    expected_currency = edition.accounting_currency if edition is not None else "EUR"
    accounting_basis, currency = _accounting_basis(contributions, expected_currency)
    projection = _Projection(resolution, year, currency, accounting_basis, contributions)
    if edition is None or accounting_basis not in {"empty", "supported"}:
        return projection

    # Per-source identity and canonical ordering make query plans irrelevant to the basis.
    native_sources = {
        contribution.id: _native_source(edition, contribution)
        for contribution in sorted(contributions, key=lambda item: (item.recognized_on, item.id))
    }
    source_bases = {id_: _source_basis(source) for id_, source in native_sources.items()}
    projection.native_sources = native_sources
    projection.effective_sources = native_sources.copy()
    projection.basis = _digest([
        str(company_id), edition.identity.model_dump(mode="json"), currency, source_bases,
    ])
    projection.version = (await session.scalar(
        select(RevisionRecord.version)
        .where(
            RevisionRecord.tax_year == year,
            RevisionRecord.country_code == edition.identity.country_code,
            RevisionRecord.edition_version == edition.identity.version,
        )
        .order_by(RevisionRecord.version.desc())
        .limit(1)
    )) or 0
    if projection.version:
        for id_, (record, splits) in (
            await _latest_source_allocations(session, edition.identity)
        ).items():
            source = native_sources.get(id_)
            if source is None:
                continue
            if source_bases[id_] == record.source_basis:
                projection.effective_sources[id_] = _source_with_splits(source, "manual", splits)
            else:
                # The audit remains available, but a changed fact needs an explicit decision.
                projection.effective_sources[id_] = _source_with_splits(source, "unassigned", [])
        projection.supplements = await _latest_supplements(session, edition.identity)
    return projection


@dataclass(slots=True)
class _RowAmounts:
    native: Decimal = _ZERO
    effective: Decimal = _ZERO
    has_recognized_amount: bool = False
    source_ids: list[str] = field(default_factory=list)


def _allocate_rows(sources: list[IncomeTaxSource]) -> defaultdict[str, _RowAmounts]:
    amounts: defaultdict[str, _RowAmounts] = defaultdict(_RowAmounts)
    for source in sources:
        supporting_rows = {split.row_id for split in source.splits}
        if source.automatic_row_id is not None:
            amounts[source.automatic_row_id].native += source.amount
            supporting_rows.add(source.automatic_row_id)
        for split in source.splits:
            row_amount = amounts[split.row_id]
            row_amount.effective += split.amount
            row_amount.has_recognized_amount |= bool(split.amount)
        for row_id in supporting_rows:
            amounts[row_id].source_ids.append(source.id)
    return amounts


def _can_supplement(definition: IncomeTaxRowDefinition) -> bool:
    return (
        definition.section == "profit_loss"
        and definition.sign in {"add", "deduct"}
        and definition.input_mode in {"allocation", "evidence_or_applicability"}
    )


def _reference_key(reference: str) -> str:
    return " ".join(reference.split()).casefold()


def _recognized_evidence(sources: Sequence[IncomeTaxSource | ProfitLossContribution]) -> set[str]:
    # The owner cites evidence for effects outside M10. Known incoming-source identifiers
    # or document references cannot also be used as evidence of an unbooked effect.
    return {
        _reference_key(reference)
        for source in sources
        for reference in (
            source.id, str(source.document_id), source.document_reference,
            str(source.related_document_id) if source.related_document_id is not None else None,
        )
        if reference
    }


async def expense_reference_affected_years(
    session: AsyncSession, company_id: uuid.UUID, expense_id: uuid.UUID,
    before: str | None, after: str | None, years: Collection[int],
) -> set[int]:
    """Check whether a reference edit changes a closed year's effective decisions."""
    close = BookCloseVersionRecord
    sources = close.payload["worksheet"]["sources"]
    records = await session.execute(
        select(BookYear.year, close.country_code, close.edition_version, sources)
        .join(close, (close.company_id == BookYear.company_id)
              & (close.book_year_id == BookYear.id)
              & (close.version == BookYear.active_close_version))
        .where(BookYear.year.in_(years), sources.contains([
            {"kind": "expense", "document_id": str(expense_id)},
        ])),
    )
    affected: set[int] = set()
    for year, country, version, frozen in records.tuples():
        if country is None or version is None:
            continue
        edition = IncomeTaxEdition(year=year, country_code=country, version=version)
        source = next(item for item in _SOURCES.validate_python(frozen)
                      if item.kind == "expense" and item.document_id == expense_id)
        if source.can_restore_automatic:
            allocations = await _latest_source_allocations(session, edition)
            if source.id in allocations and _reference_changes_allocation(
                source, allocations[source.id][0].source_basis, before, after,
            ):
                affected.add(year)
                continue
        supplement_references = {
            _reference_key(decision.source_reference)
            for decision in (await _latest_supplements(session, edition)).values()
            if isinstance(decision, IncomeTaxAmountSupplement)
        }
        changed_keys = {_reference_key(before or ""), _reference_key(after or "")}
        if len(changed_keys) == 1 or not changed_keys & supplement_references:
            continue
        last_day = date(year, 12, 31)
        original_sources = await read_profit_loss_contributions(
            session, company_id, date(year, 1, 1), last_day, recognition_through=last_day,
        )
        proposed_sources = [
            replace(item, document_reference=after) if item.id == source.id else item
            for item in original_sources
        ]
        if (_recognized_evidence(original_sources) ^ _recognized_evidence(proposed_sources)) & (
            supplement_references
        ):
            affected.add(year)
    return affected


def _reference_changes_allocation(
    frozen: IncomeTaxSource, saved_basis: str, before: str | None, after: str | None,
) -> bool:
    # Allocation fingerprints use the native source before applying the saved split.
    # The close retains the original catalogue nomination, even after edition changes.
    automatic_row = frozen.automatic_row_id
    native = frozen.model_copy(update={
        "allocation_mode": "automatic" if automatic_row else "unassigned",
        "can_restore_automatic": False,
        "splits": [IncomeTaxSplit(row_id=automatic_row, amount=frozen.amount)]
        if automatic_row else [],
    })
    before_basis = _source_basis(native.model_copy(update={"document_reference": before}))
    after_basis = _source_basis(native.model_copy(update={"document_reference": after}))
    return (before_basis == saved_basis) != (after_basis == saved_basis)


def _conflicts_with_native(
    decision: IncomeTaxSupplement, row_amount: _RowAmounts, recognized_evidence: set[str],
) -> bool:
    if isinstance(decision, IncomeTaxAmountSupplement):
        return _reference_key(decision.source_reference) in recognized_evidence
    return row_amount.has_recognized_amount


def _project_row(
    definition: IncomeTaxRowDefinition,
    amounts: _RowAmounts,
    decision: IncomeTaxSupplement | None,
    recognized_evidence: set[str],
) -> IncomeTaxRow:
    calculated = bool(amounts.source_ids) or (
        definition.input_mode == "allocation" and definition.applicability == "always"
    )
    needs_review = decision is not None and _conflicts_with_native(
        decision, amounts, recognized_evidence,
    )
    active = None if needs_review else decision
    delta = _money(active.amount) if isinstance(active, IncomeTaxAmountSupplement) else None
    amount = None
    input_status: IncomeTaxInputStatus = "needs_input"
    if active is not None and active.kind == "not_applicable":
        input_status = "not_applicable"
    elif calculated or delta is not None:
        amount = _money(amounts.effective + (delta or _ZERO))
        input_status = (
            "confirmed_zero"
            if delta == _ZERO and not amounts.has_recognized_amount
            else "calculated"
        )
    return IncomeTaxRow(
        **definition.model_dump(),
        system_amount=_money(amounts.native)
        if calculated or definition.input_mode == "allocation" or active is not None else None,
        allocation_delta=_money(amounts.effective - amounts.native) if calculated else None,
        supplemental_delta=delta,
        amount=amount,
        input_status=input_status,
        provisional=input_status != "needs_input",
        source_ids=amounts.source_ids,
        can_edit_supplement=_can_supplement(definition),
        supplement=decision,
        supplement_needs_review=needs_review,
    )


def _project_profit_loss(
    projection: _Projection, unassigned: list[IncomeTaxSource], rows: list[IncomeTaxRow],
) -> IncomeTaxProfitLoss | None:
    if projection.currency is None:
        return None
    revenue = expenses = depreciation = _ZERO
    depreciation_provisional = False
    for item in projection.contributions:
        if item.is_revenue:
            revenue += item.amount
        else:
            expenses += item.amount
            if item.kind == "fixed_asset_depreciation":
                depreciation += item.amount
                depreciation_provisional |= item.provisional
    supplemental_revenue = sum(
        (row.supplemental_delta for row in rows
         if row.sign == "add" and row.supplemental_delta is not None), _ZERO,
    )
    supplemental_expenses = sum(
        (row.supplemental_delta for row in rows
         if row.sign == "deduct" and row.supplemental_delta is not None), _ZERO,
    )
    supplemental_profit = supplemental_revenue - supplemental_expenses
    has_filing_projection = projection.version is not None
    return IncomeTaxProfitLoss(
        revenue=_money(revenue), expenses=_money(expenses), profit=_money(revenue - expenses),
        unassigned_revenue=sum((s.amount for s in unassigned if s.side == "income"), _ZERO),
        unassigned_expenses=sum((s.amount for s in unassigned if s.side == "expense"), _ZERO),
        fixed_asset_depreciation=_money(depreciation),
        fixed_asset_depreciation_provisional=depreciation_provisional,
        supplemental_revenue=supplemental_revenue if has_filing_projection else None,
        supplemental_expenses=supplemental_expenses if has_filing_projection else None,
        supplemental_profit_delta=supplemental_profit if has_filing_projection else None,
        period_result=_money(revenue - expenses + supplemental_profit)
        if has_filing_projection else None,
    )


def _project(projection: _Projection) -> IncomeTaxWorksheet:
    sources = list(projection.effective_sources.values())
    unassigned = [source for source in sources if source.allocation_mode == "unassigned"]
    edition = projection.resolution.edition
    rows: list[IncomeTaxRow] = []
    if edition is not None and projection.version is not None:
        amounts = _allocate_rows(sources)
        evidence = _recognized_evidence(sources)
        rows = [
            _project_row(
                definition, amounts[definition.id], projection.supplements.get(definition.id),
                evidence,
            )
            for definition in edition.rows
        ]
    profit_loss = _project_profit_loss(projection, unassigned, rows)
    if edition is not None and edition.book_profit_row_id is not None and profit_loss is not None:
        has_supplements = any(row.supplemental_delta is not None for row in rows)
        for row in rows:
            if row.id == edition.book_profit_row_id:
                row.system_amount = profit_loss.profit
                row.allocation_delta = _ZERO
                row.supplemental_delta = (
                    profit_loss.supplemental_profit_delta if has_supplements else None
                )
                row.amount = profit_loss.period_result
                row.input_status = "calculated"
                row.provisional = True
                row.source_ids = list(projection.effective_sources)
                break
    availability = projection.resolution.status
    return IncomeTaxWorksheet(
        country_code=projection.resolution.country_code, year=projection.year,
        availability=availability, availability_key=f"incomeTax.availability.{availability}",
        available_years=list(projection.resolution.available_years),
        edition=edition.identity if edition is not None else None,
        accounting_basis=projection.accounting_basis, currency=projection.currency,
        basis_status="provisional", basis_version=projection.basis,
        allocation_version=projection.version, profit_loss=profit_loss, rows=rows, sources=sources,
        unassigned_source_ids=[source.id for source in unassigned],
    )


async def read_worksheet(
    session: AsyncSession, company_id: uuid.UUID, year: int,
) -> IncomeTaxWorksheet:
    await _begin(session, company_id)
    return await project_worksheet_on_snapshot(session, company_id, year)


async def project_worksheet_on_snapshot(
    session: AsyncSession, company_id: uuid.UUID, year: int,
) -> IncomeTaxWorksheet:
    """Build the worksheet in a snapshot already scoped to the company."""
    worksheet, _ = await project_accounting_on_snapshot(session, company_id, year)
    return worksheet


async def project_accounting_on_snapshot(
    session: AsyncSession, company_id: uuid.UUID, year: int,
    *,
    recognition_through: date | None = None,
) -> tuple[IncomeTaxWorksheet, list[ProfitLossContribution]]:
    """Retain the established P&L sources even without a filing edition."""
    projection = await _load_projection(
        session, company_id, year, recognition_through=recognition_through,
    )
    return _project(projection), projection.contributions


def _validate_splits(
    source: IncomeTaxSource, splits: list[IncomeTaxSplit],
) -> list[IncomeTaxAllocationIssue]:
    issues: list[IncomeTaxAllocationIssue] = []
    seen: set[str] = set()
    for split in splits:
        if split.row_id in seen:
            issues.append(IncomeTaxAllocationIssue(
                code="duplicate_row", source_id=source.id, row_id=split.row_id,
            ))
        seen.add(split.row_id)
        if split.row_id not in source.eligible_row_ids:
            issues.append(IncomeTaxAllocationIssue(
                code="invalid_row", source_id=source.id, row_id=split.row_id,
            ))
        if (source.amount and split.amount * source.amount <= 0) or (
            not source.amount and (split.amount or len(splits) != 1)
        ):
            issues.append(IncomeTaxAllocationIssue(
                code="invalid_split_amount", source_id=source.id, row_id=split.row_id,
            ))
    if sum((split.amount for split in splits), _ZERO) != source.amount:
        issues.append(IncomeTaxAllocationIssue(code="unbalanced_split", source_id=source.id))
    return issues


def _prepare_changes(
    projection: _Projection, current: IncomeTaxWorksheet, command: IncomeTaxAllocationCommand,
) -> tuple[list[IncomeTaxAllocationChange], list[IncomeTaxSupplementChange]]:
    if current.edition is None:
        raise _reject(409, "edition_unavailable", current)
    if projection.version is None:
        raise _reject(409, "accounting_basis_unavailable", current)
    if command.expected_version != current.allocation_version:
        raise _reject(409, "version_conflict", current)
    if command.expected_basis != current.basis_version:
        raise _reject(409, "basis_conflict", current)

    issues: list[IncomeTaxAllocationIssue] = []
    changes: list[IncomeTaxAllocationChange] = []
    seen: set[str] = set()
    for edit in command.edits:
        if edit.source_id in seen:
            issues.append(IncomeTaxAllocationIssue(
                code="duplicate_source", source_id=edit.source_id,
            ))
            continue
        seen.add(edit.source_id)
        previous = projection.effective_sources.get(edit.source_id)
        if previous is None:
            issues.append(IncomeTaxAllocationIssue(code="unknown_source", source_id=edit.source_id))
            continue
        if edit.splits is None:
            if not previous.can_restore_automatic:
                issues.append(IncomeTaxAllocationIssue(code="no_change", source_id=edit.source_id))
                continue
            source = projection.native_sources[edit.source_id]
        else:
            split_issues = _validate_splits(previous, edit.splits)
            if split_issues:
                issues.extend(split_issues)
                continue
            splits = sorted(
                (IncomeTaxSplit(row_id=split.row_id, amount=_money(split.amount))
                 for split in edit.splits),
                key=lambda split: split.row_id,
            )
            if previous.allocation_mode == "manual" and splits == previous.splits:
                issues.append(IncomeTaxAllocationIssue(code="no_change", source_id=edit.source_id))
                continue
            source = _source_with_splits(previous, "manual", splits)
        changes.append(IncomeTaxAllocationChange(
            source=source, previous_splits=previous.splits, previous_mode=previous.allocation_mode,
            previous_can_restore_automatic=previous.can_restore_automatic,
        ))
    supplement_changes = _prepare_supplement_changes(projection, command, changes, issues)
    if issues:
        raise _reject(400, "invalid_allocation", current, issues)
    return changes, supplement_changes


def _prepare_supplement_changes(
    projection: _Projection,
    command: IncomeTaxAllocationCommand,
    changes: list[IncomeTaxAllocationChange],
    issues: list[IncomeTaxAllocationIssue],
) -> list[IncomeTaxSupplementChange]:
    if not command.supplement_edits:
        return []
    edition = projection.resolution.edition
    assert edition is not None
    definitions = {row.id: row for row in edition.rows if _can_supplement(row)}
    proposed_sources = projection.effective_sources.copy()
    proposed_sources.update((change.source.id, change.source) for change in changes)
    sources = list(proposed_sources.values())
    amounts = _allocate_rows(sources)
    recognized_evidence = _recognized_evidence(sources)
    decisions = projection.supplements.copy()
    seen: set[str] = set()
    supplement_changes: list[IncomeTaxSupplementChange] = []
    for edit in command.supplement_edits:
        row_id, decision = edit.row_id, edit.decision
        if isinstance(decision, IncomeTaxAmountSupplement):
            decision = decision.model_copy(update={"amount": _money(decision.amount)})
        definition = definitions.get(row_id)
        previous = projection.supplements.get(row_id)
        if row_id in seen:
            issues.append(IncomeTaxAllocationIssue(code="duplicate_supplement", row_id=row_id))
        elif definition is None:
            issues.append(IncomeTaxAllocationIssue(code="invalid_supplement", row_id=row_id))
        elif previous == decision:
            issues.append(IncomeTaxAllocationIssue(code="no_change", row_id=row_id))
        elif decision is not None and decision.kind == "not_applicable" and (
            definition.applicability == "always" or amounts[row_id].has_recognized_amount
        ):
            issues.append(IncomeTaxAllocationIssue(
                code="not_applicable_with_native_amount", row_id=row_id,
            ))
        else:
            supplement_changes.append(IncomeTaxSupplementChange(
                row_id=row_id, previous_decision=previous, decision=decision,
            ))
            if decision is None:
                decisions.pop(row_id, None)
            else:
                decisions[row_id] = decision
        seen.add(row_id)
    evidence_uses: defaultdict[str, list[str]] = defaultdict(list)
    for row_id, decision in decisions.items():
        if isinstance(decision, IncomeTaxAmountSupplement):
            evidence_uses[_reference_key(decision.source_reference)].append(row_id)
    for change in supplement_changes:
        if isinstance(change.decision, IncomeTaxAmountSupplement):
            key = _reference_key(change.decision.source_reference)
            if key in recognized_evidence or len(evidence_uses[key]) > 1:
                issues.append(IncomeTaxAllocationIssue(
                    code="duplicate_evidence", row_id=change.row_id,
                ))
    return supplement_changes


def _supplement_columns(
    decision: IncomeTaxSupplement | None, *, prefix: str = "",
) -> dict[str, object]:
    return {
        f"{prefix}kind": decision.kind if decision is not None else None,
        f"{prefix}source_reference": decision.source_reference if decision is not None else None,
        f"{prefix}amount": decision.amount
        if isinstance(decision, IncomeTaxAmountSupplement) else None,
    }


async def _record_revision(
    session: AsyncSession,
    company_id: uuid.UUID,
    actor_id: uuid.UUID,
    projection: _Projection,
    reason: str,
    changes: list[IncomeTaxAllocationChange],
    supplement_changes: list[IncomeTaxSupplementChange],
) -> bool:
    edition = projection.resolution.edition
    assert edition is not None and projection.version is not None and projection.basis is not None
    key: dict[str, object] = {
        "company_id": company_id, "tax_year": projection.year,
        "country_code": edition.identity.country_code,
        "edition_version": edition.identity.version, "version": projection.version + 1,
    }
    inserted = await session.scalar(
        insert(RevisionRecord).values(
            **key,
            previous_version=projection.version or None, basis_version=projection.basis,
            reason=reason, actor_id=actor_id, saved_at=datetime.now(UTC),
        ).on_conflict_do_nothing(
            index_elements=["company_id", "tax_year", "country_code", "edition_version", "version"]
        ).returning(RevisionRecord.version)
    )
    if inserted is None:
        return False
    if changes:
        await session.execute(insert(SourceRecord), [{
            **key,
            "source_id": change.source.id,
            "recognized_amount": change.source.amount,
            "source_basis": _source_basis(projection.native_sources[change.source.id]),
            "previous_mode": change.previous_mode,
            "previous_can_restore_automatic": change.previous_can_restore_automatic,
            "source_snapshot": change.source.model_dump(mode="json", exclude={"amount", "splits"}),
        } for change in changes])
    split_rows = [
        {**key, "source_id": change.source.id, "row_id": split.row_id, "amount": split.amount,
         "is_previous": is_previous}
        for change in changes
        for is_previous, splits in ((True, change.previous_splits), (False, change.source.splits))
        for split in splits
    ]
    if split_rows:
        await session.execute(insert(SplitRecord), split_rows)
    if supplement_changes:
        await session.execute(insert(SupplementRecord), [{
            **key,
            "row_id": change.row_id,
            **_supplement_columns(change.previous_decision, prefix="previous_"),
            **_supplement_columns(change.decision),
        } for change in supplement_changes])
    await session.commit()
    projection.version = inserted
    return True


async def review_allocations(
    session: AsyncSession,
    company_id: uuid.UUID,
    actor_id: uuid.UUID,
    year: int,
    command: IncomeTaxAllocationCommand,
    *,
    save: bool,
) -> IncomeTaxWorksheet:
    await book_guard.begin_write(session, company_id)
    await book_guard.guard_years(session, year)
    projection = await _load_projection(session, company_id, year)
    current = _project(projection)
    changes, supplement_changes = _prepare_changes(projection, current, command)
    adds_monetary_history = any(
        change.decision is not None and change.decision.kind == "amount"
        and (change.previous_decision is None or change.previous_decision.kind != "amount")
        for change in supplement_changes
    )
    first_revision = (
        projection.version == 0
        and not await session.scalar(select(allocation_revision_exists(year)))
    )
    await book_guard.guard_years(
        session, new_history_year=year if adds_monetary_history else None,
        new_predecessor_year=year if first_revision else None,
    )
    if save:
        try:
            inserted = await _record_revision(
                session, company_id, actor_id, projection, command.reason, changes,
                supplement_changes,
            )
        except DBAPIError as exc:
            # A competing insert of our next version can abort a repeatable-read snapshot.
            if getattr(exc.orig, "sqlstate", None) != "40001":
                raise
            inserted = False
        if not inserted:
            await session.rollback()
            latest = await read_worksheet(session, company_id, year)
            raise _reject(409, "version_conflict", latest)
    for change in changes:
        projection.effective_sources[change.source.id] = change.source
    for supplement_change in supplement_changes:
        if supplement_change.decision is None:
            projection.supplements.pop(supplement_change.row_id)
        else:
            projection.supplements[supplement_change.row_id] = supplement_change.decision
    return _project(projection)


async def _history_edition(
    session: AsyncSession,
    company_id: uuid.UUID,
    year: int,
    edition_version: str | None,
    country_code: str | None,
) -> IncomeTaxEdition:
    if edition_version is None:
        if country_code is None:
            country_code = await session.scalar(
                select(Company.country_code).where(Company.id == company_id)
            )
        edition = resolve_edition(country_code, year).edition
        if edition is None:
            raise _reject(404, "allocation_version_not_found")
        return edition.identity
    if country_code is None:
        recorded_countries = await session.scalars(
            select(RevisionRecord.country_code)
            .where(
                RevisionRecord.tax_year == year, RevisionRecord.edition_version == edition_version,
            )
            .distinct()
        )
        countries = countries_with_edition_version(year, edition_version).union(recorded_countries)
        if len(countries) > 1:
            raise _reject(409, "ambiguous_edition")
        if not countries:
            raise _reject(404, "allocation_version_not_found")
        country_code = countries.pop()
    return IncomeTaxEdition(country_code=country_code, year=year, version=edition_version)


async def read_allocation_revision(
    session: AsyncSession,
    company_id: uuid.UUID,
    year: int,
    version: int,
    edition_version: str | None,
    country_code: str | None = None,
) -> IncomeTaxAllocationRevision:
    await _begin(session, company_id)
    edition = await _history_edition(session, company_id, year, edition_version, country_code)
    return await read_allocation_revision_on_snapshot(session, edition, version)


async def read_allocation_revision_on_snapshot(
    session: AsyncSession, edition: IncomeTaxEdition, version: int,
) -> IncomeTaxAllocationRevision:
    year = edition.year
    record = await session.scalar(select(RevisionRecord).where(
        RevisionRecord.tax_year == year, RevisionRecord.country_code == edition.country_code,
        RevisionRecord.edition_version == edition.version, RevisionRecord.version == version,
    ))
    if record is None:
        raise _reject(404, "allocation_version_not_found")
    decisions = (await session.scalars(
        select(SourceRecord)
        .where(
            SourceRecord.tax_year == year, SourceRecord.country_code == edition.country_code,
            SourceRecord.edition_version == edition.version, SourceRecord.version == version,
        )
        .order_by(SourceRecord.source_id)
    )).all()
    splits = (await session.scalars(
        select(SplitRecord)
        .where(
            SplitRecord.tax_year == year, SplitRecord.country_code == edition.country_code,
            SplitRecord.edition_version == edition.version, SplitRecord.version == version,
        )
        .order_by(SplitRecord.row_id)
    )).all()
    by_source_phase: defaultdict[tuple[str, bool], list[IncomeTaxSplit]] = defaultdict(list)
    for split in splits:
        by_source_phase[split.source_id, split.is_previous].append(
            IncomeTaxSplit(row_id=split.row_id, amount=_money(split.amount))
        )
    supplements = await session.scalars(
        select(SupplementRecord)
        .where(
            SupplementRecord.tax_year == year,
            SupplementRecord.country_code == edition.country_code,
            SupplementRecord.edition_version == edition.version,
            SupplementRecord.version == version,
        )
        .order_by(SupplementRecord.row_id)
    )
    return IncomeTaxAllocationRevision(
        edition=edition,
        version=record.version, previous_version=record.previous_version or 0,
        basis_version=record.basis_version, reason=record.reason, actor_id=record.actor_id,
        saved_at=record.saved_at,
        changes=[
            IncomeTaxAllocationChange(
                source=IncomeTaxSource.model_validate({
                    **decision.source_snapshot, "amount": _money(decision.recognized_amount),
                    "splits": by_source_phase[decision.source_id, False],
                }),
                previous_mode=cast(
                    Literal["automatic", "manual", "unassigned"], decision.previous_mode,
                ),
                previous_can_restore_automatic=decision.previous_can_restore_automatic,
                previous_splits=by_source_phase[decision.source_id, True],
            )
            for decision in decisions
        ],
        supplement_changes=[
            IncomeTaxSupplementChange(
                row_id=supplement.row_id,
                previous_decision=_read_supplement(
                    supplement.previous_kind, supplement.previous_amount,
                    supplement.previous_source_reference,
                ),
                decision=_read_supplement(
                    supplement.kind, supplement.amount, supplement.source_reference,
                ),
            )
            for supplement in supplements
        ],
    )
