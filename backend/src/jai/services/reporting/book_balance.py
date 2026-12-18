"""Annual balance sheet, carried openings and audited book supplements."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Literal, Protocol, cast
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import TypeAdapter
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from jai.db import set_rls_company
from jai.models.book_year import (
    BookSupplementBankAllocationRecord as AllocationRecord,
)
from jai.models.book_year import (
    BookSupplementDecisionRecord as DecisionRecord,
)
from jai.models.book_year import (
    BookSupplementRevisionRecord as RevisionRecord,
)
from jai.models.book_year import BookYear
from jai.models.company import Company
from jai.models.document import InvoiceRevision
from jai.schemas.bank import BankSourceRead
from jai.schemas.bank_owner import BankOwnerMovementRead
from jai.schemas.income_tax import (
    AnnualIncomeTaxWorksheet,
    BookAmount,
    BookAmountStatus,
    BookAmountSupplement,
    BookBalanceRow,
    BookBalanceSheet,
    BookBalanceTotals,
    BookBankAllocation,
    BookBankAllocationDiscrepancy,
    BookBankAmountInput,
    BookEquityCheck,
    BookEvidence,
    BookOpeningBasis,
    BookPosition,
    BookRowId,
    BookSupplement,
    BookSupplementChange,
    BookSupplementCommand,
    BookSupplementErrorDetail,
    BookSupplementInput,
    BookSupplementIssue,
    BookSupplementIssueCode,
    BookSupplementRevision,
    BookSupplementRevisionReference,
    BookSupplementStatus,
    BookYearIdentity,
    IncomeTaxWorksheet,
)
from jai.schemas.private_funding import PrivateFundingPreview
from jai.services import book_guard
from jai.services.reporting import income_tax
from jai.services.reporting.book_balance_sources import (
    ZERO,
    BankReferenceIndex,
    BankReferenceMatch,
    BookBankFacts,
    BookCell,
    BookSection,
    NativeAmount,
    evidence,
    money,
    project_owner_contributions,
    read_bank,
    read_equipment,
    read_owner_movements,
    reference_key,
    resolve_bank_reference,
)
from jai.services.reporting.book_predecessor import has_prior_bookkeeping
from jai.services.reporting.book_receivables import read_customer_balances
from jai.services.reporting.pl import ProfitLossContribution

_ROWS: dict[BookRowId, BookSection] = {
    "intangibles": "assets",
    "equipment": "assets",
    "financial_assets": "assets",
    "inventory": "assets",
    "work_in_progress": "assets",
    "trade_debtors": "assets",
    "vat_receivable": "assets",
    "other_receivables": "assets",
    "securities": "assets",
    "bank": "assets",
    "cash": "assets",
    "psp_in_transit": "assets",
    "capital": "equity",
    "reserves": "equity",
    "provisions": "liabilities",
    "long_term_debt": "liabilities",
    "trade_creditors": "liabilities",
    "vat_payable": "liabilities",
    "other_current_debt": "liabilities",
    "owner_contributions": "owner_movements",
    "owner_drawings": "owner_movements",
}
_SUPPLEMENT = TypeAdapter[BookSupplement](BookSupplement)
_MAX_BOOK_AMOUNT = Decimal("999999999999999.99")
_NUMBERED_DOCUMENT_EVIDENCE = {"invoice_issuance", "invoice_credit", "application"}
_CUSTOMER_IDENTITY_EVIDENCE = {*_NUMBERED_DOCUMENT_EVIDENCE, "payment", "refund"}


@dataclass(frozen=True, slots=True)
class PriorCloseBasis:
    """Trusted close-version evidence, provided by the book snapshot reader."""

    book_year: BookYearIdentity
    currency: str
    close_version_id: UUID
    close_version: int
    closing: Mapping[BookRowId, BookAmount]


class PriorCloseReader(Protocol):
    async def __call__(
        self,
        session: AsyncSession,
        predecessor: BookYearIdentity,
    ) -> PriorCloseBasis | None: ...


async def no_prior_close(
    session: AsyncSession,
    predecessor: BookYearIdentity,
) -> PriorCloseBasis | None:
    """Card 10 has no close storage. A snapshot reader can supply a seeded basis."""
    return None


class BookSupplementRejected(Exception):
    def __init__(self, http_status: int, detail: BookSupplementErrorDetail) -> None:
        super().__init__(detail.code)
        self.http_status = http_status
        self.detail = detail


def identify_book_year(company_id: UUID, year: int) -> BookYearIdentity:
    return BookYearIdentity(
        id=uuid5(NAMESPACE_URL, f"urn:jai:book-year:{company_id}:{year}"),
        company_id=company_id,
        year=year,
    )


async def _company_currency(session: AsyncSession, company_id: UUID) -> str:
    return (
        await session.execute(select(Company.base_currency).where(Company.id == company_id))
    ).scalar_one()


async def ensure_book_year(
    session: AsyncSession, identity: BookYearIdentity, currency: str | None = None,
) -> None:
    statement = insert(BookYear).values(
        company_id=identity.company_id, id=identity.id, year=identity.year, currency=currency,
    )
    await session.execute(
        statement.on_conflict_do_nothing(constraint="uq_book_year_company_year")
        if currency is None else statement.on_conflict_do_update(
            constraint="uq_book_year_company_year",
            set_={"currency": currency},
            where=BookYear.currency.is_(None),
        )
    )


async def _begin(session: AsyncSession, company_id: UUID, *, write: bool = False) -> None:
    if write:
        await book_guard.begin_write(session, company_id)
    else:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        await set_rls_company(session, company_id)


def _decision(row: DecisionRecord, *, previous: bool = False) -> BookSupplement | None:
    if previous:
        kind, mode, amount, basis, source = (
            row.previous_kind,
            row.previous_mode,
            row.previous_amount,
            row.previous_basis,
            row.previous_source_reference,
        )
    else:
        kind, mode, amount, basis, source = (
            row.kind,
            row.mode,
            row.amount,
            row.basis,
            row.source_reference,
        )
    if kind is None:
        return None
    values: dict[str, object] = {"kind": kind, "basis": basis, "source_reference": source}
    if amount is not None:
        values.update(
            mode=mode, amount=money(amount), bank_allocations=[
                {"source_id": allocation.source_id, "amount": money(allocation.amount)}
                for allocation in row.bank_allocations
                if allocation.is_previous == previous
            ],
        )
    return _SUPPLEMENT.validate_python(values)


def _decision_columns(decision: BookSupplement | None, prefix: str = "") -> dict[str, object]:
    values = {
        "kind": decision.kind if decision is not None else None,
        "mode": decision.mode if isinstance(decision, BookAmountSupplement) else None,
        "amount": decision.amount if isinstance(decision, BookAmountSupplement) else None,
        "basis": decision.basis if decision is not None else None,
        "source_reference": decision.source_reference if decision is not None else None,
    }
    return {prefix + key: value for key, value in values.items()}


@dataclass(frozen=True, slots=True)
class _VersionedDecision:
    value: BookSupplement
    revision: BookSupplementRevisionReference
    vat_reconciliation_basis: bool | None = None


@dataclass(frozen=True, slots=True)
class _NativeProvenance:
    identities: set[tuple[BookPosition, str]]
    scoped_identities: set[tuple[BookPosition, str, BookSection]]
    bank_owners: BankReferenceIndex
    recognized_bank_imports: dict[BookPosition, set[UUID]]
    excluded_bank_accounts: dict[BookPosition, set[UUID]]
    # None denotes a nonbank amount. Account labels can be shared by multiple accounts.
    amounts: dict[tuple[BookPosition, str, Decimal], set[UUID | None]]

    def has_identity(self, identity: tuple[BookPosition, str], section: BookSection) -> bool:
        return identity in self.identities or (*identity, section) in self.scoped_identities

    def match_bank_reference(
        self, position: BookPosition, reference: str,
    ) -> BankReferenceMatch | None:
        return resolve_bank_reference(
            self.bank_owners, reference,
            recognized_imports=self.recognized_bank_imports.get(position, frozenset()),
        )

    def has_excluded_bank_reference(self, position: BookPosition, reference: str) -> bool:
        excluded = self.excluded_bank_accounts.get(position)
        if not excluded:
            return False
        match = self.match_bank_reference(position, reference)
        return bool(
            match and (match.identity is not None or match.ambiguous_imports)
            and match.source_ids <= excluded
        )


async def _latest_decisions(
    session: AsyncSession,
    identity: BookYearIdentity,
) -> dict[BookCell, _VersionedDecision]:
    rows = await session.scalars(
        select(DecisionRecord)
        .where(DecisionRecord.book_year_id == identity.id)
        .options(selectinload(DecisionRecord.bank_allocations))
        .distinct(DecisionRecord.position, DecisionRecord.row_id)
        .order_by(DecisionRecord.position, DecisionRecord.row_id, DecisionRecord.version.desc())
    )
    return {
        (cast(BookRowId, row.row_id), cast(BookPosition, row.position)): _VersionedDecision(
            decision,
            BookSupplementRevisionReference(
                book_year=identity, version=row.version, position=cast(BookPosition, row.position),
            ),
            row.vat_reconciliation_basis,
        )
        for row in rows
        if (decision := _decision(row)) is not None
    }


async def _latest_version(session: AsyncSession, identity: BookYearIdentity) -> int:
    return (
        await session.scalar(
            select(RevisionRecord.version)
            .where(RevisionRecord.book_year_id == identity.id)
            .order_by(RevisionRecord.version.desc())
            .limit(1)
        )
    ) or 0


@dataclass(slots=True)
class _BookFacts:
    identity: BookYearIdentity
    currency: str
    version: int
    native: dict[BookCell, NativeAmount]
    provenance: _NativeProvenance
    decisions: dict[BookCell, _VersionedDecision]
    predecessor: BookYearIdentity | None
    prior_close: PriorCloseBasis | None
    previous_decisions: dict[BookCell, _VersionedDecision]
    worksheet: IncomeTaxWorksheet
    contributions: list[ProfitLossContribution]
    bank: BookBankFacts
    owner_movements: list[BankOwnerMovementRead]
    year_exists: bool
    stored_currency: str | None
    has_monetary_basis: bool
    private_funding: PrivateFundingPreview | None = None
    private_funding_basis: str | None = None
    legacy_funding_close: int | None = None
    legacy_owner_contributions: Decimal | None = None

    def effective_decision(self, cell: BookCell) -> _VersionedDecision | None:
        row, position = cell
        decision = self.decisions.get(cell)
        if decision is None and position == "opening":
            decision = self.previous_decisions.get((row, "closing"))
        return decision

    def effective_decisions(self) -> dict[BookCell, _VersionedDecision]:
        return {
            (row, "opening"): decision
            for (row, position), decision in self.previous_decisions.items()
            if position == "closing"
        } | self.decisions


async def _load(
    session: AsyncSession,
    identity: BookYearIdentity,
    prior_close_reader: PriorCloseReader,
    *,
    recognition_through: date | None = None,
    bank_source_override: BankSourceRead | None = None,
    include_private_funding: bool = True,
) -> _BookFacts:
    worksheet, contributions = await income_tax.project_accounting_on_snapshot(
        session, identity.company_id, identity.year, recognition_through=recognition_through,
    )
    year_record = await session.scalar(select(BookYear).where(BookYear.id == identity.id))
    stored_currency = year_record.currency if year_record is not None else None
    prior = await session.scalar(select(BookYear).where(BookYear.year == identity.year - 1))
    previous_identity = (
        BookYearIdentity(id=prior.id, company_id=prior.company_id, year=prior.year)
        if prior is not None
        else identify_book_year(identity.company_id, identity.year - 1)
    )
    prior_close = await prior_close_reader(session, previous_identity)
    if prior_close is not None and prior_close.book_year != previous_identity:
        raise ValueError("Prior close evidence does not match the predecessor book basis.")
    previous_version = (
        await _latest_version(session, previous_identity)
        if prior is not None and prior_close is None else 0
    )
    previous_decisions = (
        await _latest_decisions(session, previous_identity) if previous_version else {}
    )
    bank_facts = await read_bank(session, identity.year, source_override=bank_source_override)
    bank = bank_facts.boundaries
    owner, owner_movements = await read_owner_movements(session, identity.year)
    monetary_currency = (
        worksheet.currency
        if worksheet.accounting_basis in {"supported", "unsupported_currency"} else None
    )
    if monetary_currency is None and prior_close is not None:
        monetary_currency = prior_close.currency
    if monetary_currency is None and any(
        _has_numeric_evidence(cell) for cell in (*bank.values(), *owner.values())
    ):
        monetary_currency = "EUR"
    if monetary_currency is None and prior is not None and any(
        position == "closing" and isinstance(decision.value, BookAmountSupplement)
        for (_, position), decision in previous_decisions.items()
    ):
        monetary_currency = prior.currency
    currency = stored_currency or monetary_currency
    if currency is None:
        currency = await _company_currency(session, identity.company_id)
    native = bank
    if currency != "EUR":
        for bank_cell in bank.values():
            bank_cell.amount = None
            for account in bank_cell.bank_accounts:
                account.status = "missing"
                account.native_amount = None
            bank_cell.incomplete = bool(bank_cell.bank_accounts)
            for proof in bank_cell.evidence:
                proof.amount = None
        for owner_cell in owner.values():
            owner_cell.incomplete = bool(owner_cell.evidence)
            owner_cell.amount = None if owner_cell.incomplete else ZERO
            for proof in owner_cell.evidence:
                proof.amount = None
    equipment, prior_equipment = await read_equipment(
        session, identity.year, currency, recognition_through=recognition_through,
    )
    native.update(equipment)
    customers = await read_customer_balances(session, identity.company_id, identity.year, currency)
    predecessor = (
        previous_identity
        if (
            prior_close is not None or previous_version or bank_facts.has_prior_bookkeeping
            or prior_equipment or (prior is not None and prior.close_version_counter > 0)
            or await has_prior_bookkeeping(session, previous_identity, customers)
        )
        else None
    )
    invoice_ids = {
        proof.related_invoice_id
        for value in customers.values() for proof in value.evidence
        if proof.kind == "invoice_issuance" and proof.related_invoice_id is not None
    }
    revision_aliases: dict[UUID, list[UUID]] = {}
    if invoice_ids:
        revisions = await session.execute(
            select(InvoiceRevision.invoice_id, InvoiceRevision.id)
            .where(InvoiceRevision.invoice_id.in_(invoice_ids))
        )
        for invoice_id, revision_id in revisions.tuples():
            revision_aliases.setdefault(invoice_id, []).append(revision_id)
    native.update(customers)
    native.update(owner)
    facts = _BookFacts(
        identity=identity,
        currency=currency,
        version=await _latest_version(session, identity),
        native=native,
        provenance=_native_provenance(native, bank_facts.reference_index, revision_aliases),
        decisions=await _latest_decisions(session, identity),
        predecessor=predecessor,
        prior_close=prior_close,
        # Provisional applicability is adopted only if it also fits the opening cutoff.
        previous_decisions=(
            {
                (row, position): decision
                for (row, position), decision in previous_decisions.items()
                if position == "closing" and (
                    decision.value.kind != "not_applicable"
                    or _can_mark_not_applicable(native.get((row, "opening")))
                )
            }
            if prior and prior.currency in (None, currency) else {}
        ),
        worksheet=worksheet,
        contributions=contributions,
        bank=bank_facts,
        owner_movements=owner_movements,
        year_exists=year_record is not None,
        stored_currency=stored_currency,
        has_monetary_basis=(
            monetary_currency is not None
            or any(_has_numeric_evidence(cell) for cell in native.values())
        ),
    )

    if include_private_funding:
        # The funding evidence reader resolves supplement coverage against this
        # same worksheet with the derived amounts explicitly disabled.
        from jai.services.reporting import private_funding
        from jai.services.reporting.book_close_snapshot import read_frozen_worksheet_on_snapshot

        projection = await private_funding.project_on_snapshot(
            session, identity.company_id, identity.year,
            recognition_through=recognition_through,
            book_currency=currency,
            owner_movements=owner_movements,
        )
        facts.private_funding = projection.preview
        facts.private_funding_basis = private_funding.book_funding_basis(projection.preview)
        # Read the first pre-M22 close only while the live books are open and
        # still being reviewed against that original accounting policy.
        if (
            year_record and year_record.close_version_counter
            and not year_record.active_close_version
        ):
            version = year_record.close_version_counter
            _, frozen = await read_frozen_worksheet_on_snapshot(session, identity, version)
            if frozen.balance_sheet.private_funding is None:
                facts.legacy_funding_close = version
                facts.legacy_owner_contributions = (
                    frozen.balance_sheet.equity_check.owner_contributions
                )
    return facts


def _has_numeric_evidence(native: NativeAmount) -> bool:
    return any(item.amount is not None for item in native.evidence)


def _can_mark_not_applicable(native: NativeAmount | None) -> bool:
    # A synthetic empty total can be zero without proving an applicable fact.
    return native is None or (
        not native.incomplete
        and not native.bank_accounts
        and native.amount in (None, ZERO)
        and not _has_numeric_evidence(native)
    )


def _scalar_amount_conflict(
    provenance: _NativeProvenance,
    cell: BookCell,
    native: NativeAmount,
    decision: BookAmountSupplement,
    funding: PrivateFundingPreview | None = None,
) -> bool:
    row, position = cell
    if row == "bank" and decision.amount and provenance.has_excluded_bank_reference(
        position, decision.source_reference,
    ):
        return True
    if decision.mode == "documented_balance":
        if row == "owner_contributions" and funding is not None and any(
            item.source.amount is not None for item in funding.items
        ):
            return True
        return not native.incomplete and (
            native.amount not in (None, ZERO) or _has_numeric_evidence(native)
        )
    return native.amount is None and not native.incomplete


def _native_provenance(
    native_amounts: Mapping[BookCell, NativeAmount],
    bank_owners: BankReferenceIndex,
    invoice_revision_aliases: Mapping[UUID, list[UUID]],
) -> _NativeProvenance:
    identities: set[tuple[BookPosition, str]] = set()
    scoped_identities: set[tuple[BookPosition, str, BookSection]] = set()
    recognized_bank_imports: defaultdict[BookPosition, set[UUID]] = defaultdict(set)
    excluded_bank_accounts: defaultdict[BookPosition, set[UUID]] = defaultdict(set)
    amounts: defaultdict[tuple[BookPosition, str, Decimal], set[UUID | None]] = defaultdict(set)
    for (_, position), native in native_amounts.items():
        scoped_identities.update(
            (position, str(alias.source_id), alias.section)
            for alias in native.source_aliases if alias.proof.amount is not None
        )
        for item in native.evidence:
            if item.kind == "bank_account_not_yet_open" and item.bank_source_id is not None:
                # Keep the cutoff constraint independent of monetary provenance.
                excluded_bank_accounts[position].add(item.bank_source_id)
            # A zero-valued proof still identifies a fact already in the books.
            if item.amount is None:
                continue
            if item.kind == "bank_coverage" and item.bank_import_id is not None:
                recognized_bank_imports[position].add(item.bank_import_id)
            aliases = [item.source_id]
            aliases.extend(
                str(alias)
                for alias in (item.bank_entry_id, item.bank_import_id, item.bank_source_id)
                if alias is not None
            )
            if item.kind in _CUSTOMER_IDENTITY_EVIDENCE:
                if item.related_invoice_id is not None:
                    aliases.append(str(item.related_invoice_id))
                if item.related_quote_id is not None:
                    aliases.append(str(item.related_quote_id))
                if item.kind in _NUMBERED_DOCUMENT_EVIDENCE and item.reference:
                    aliases.append(item.reference)
                if item.kind == "invoice_issuance" and item.related_invoice_id is not None:
                    revision_ids = invoice_revision_aliases.get(item.related_invoice_id, [])
                    aliases.extend(
                        str(revision_id) for revision_id in revision_ids
                    )
            identities.update((position, reference_key(alias)) for alias in aliases)
            if item.amount and item.reference and item.kind not in _NUMBERED_DOCUMENT_EVIDENCE:
                key = position, reference_key(item.reference), abs(money(item.amount))
                amounts[key].add(item.bank_source_id)
    return _NativeProvenance(
        identities, scoped_identities, bank_owners, recognized_bank_imports,
        excluded_bank_accounts, amounts,
    )


def _bank_reference_conflicts(
    provenance: _NativeProvenance,
    reference: tuple[BookPosition, str],
    bank_reference: BankReferenceMatch | None,
    allocations: list[BookBankAllocation],
) -> bool:
    if bank_reference is not None and bank_reference.ambiguous_imports:
        return True
    if (bank_reference is None or bank_reference.matched_label) and provenance.has_identity(
        reference, "assets",
    ):
        return True
    if bank_reference is not None and bank_reference.identity is not None:
        return any(
            allocation.source_id not in bank_reference.source_ids for allocation in allocations
        )
    label_owners = bank_reference.source_ids if bank_reference is not None else set()
    excluded = provenance.excluded_bank_accounts.get(reference[0], set())
    eligible_label_owners = label_owners - excluded
    for allocation in allocations:
        if not allocation.amount:
            continue
        matching_amount = provenance.amounts.get((*reference, abs(money(allocation.amount))))
        if matching_amount and (
            None in matching_amount
            or (
                allocation.source_id not in matching_amount
                and allocation.source_id not in eligible_label_owners
            )
        ):
            return True
    return False


def _shared_bank_group_match(
    native: NativeAmount,
    owners: set[UUID],
    allocations: Mapping[UUID, Decimal],
    amount: Decimal,
    row: BookRowId,
) -> Literal["native", "allocated"] | None:
    """Match one complete cutoff group or an individual allocated balance."""
    balances: list[Decimal] = []
    allocated_balances: list[Decimal] = []
    for account in native.bank_accounts:
        if account.source_id not in owners:
            continue
        if account.native_amount is not None:
            balances.append(account.native_amount)
        elif (allocated := allocations.get(account.source_id)) is not None:
            allocated_balances.append(allocated)
            balances.append(allocated)
        else:
            return None
    if row == "other_current_debt":
        balances = [-min(balance, ZERO) for balance in balances]
        allocated_balances = [-balance for balance in allocated_balances if balance < ZERO]
    if len(balances) > 1 and (
        money(sum(balances, ZERO)) == money(amount)
        or money(sum((max(balance, ZERO) for balance in balances), ZERO)) == money(amount)
    ):
        return "allocated" if allocated_balances else "native"
    if any(abs(money(balance)) == abs(money(amount)) for balance in allocated_balances):
        return "allocated"
    return None


def _duplicate_references(facts: _BookFacts) -> set[BookCell]:
    provenance = facts.provenance
    decisions: defaultdict[tuple[BookPosition, str], set[BookCell]] = defaultdict(set)
    bank_asset_decisions: defaultdict[tuple[BookPosition, str], set[BookCell]] = defaultdict(set)
    bank_debt_decisions: defaultdict[tuple[BookPosition, str], set[BookCell]] = defaultdict(set)
    allocations_by_position: dict[BookPosition, dict[UUID, Decimal]] = {}
    shared_label_decisions: list[tuple[BookCell, set[UUID], Decimal]] = []
    ambiguous_filename_decisions: dict[BookCell, Mapping[UUID, set[UUID]]] = {}
    duplicates: set[BookCell] = set()
    for cell, versioned in facts.effective_decisions().items():
        decision = versioned.value
        if not isinstance(decision, BookAmountSupplement):
            continue
        position = cell[1]
        bank_reference = provenance.match_bank_reference(position, decision.source_reference)
        if bank_reference is not None and decision.bank_allocations:
            bank_reference = bank_reference.for_allocated_sources({
                allocation.source_id for allocation in decision.bank_allocations
            })
        reference = position, reference_key(decision.source_reference)
        section = _ROWS[cell[0]]
        identity = reference
        if bank_reference is not None and bank_reference.identity is not None:
            identity = position, bank_reference.identity
        if decision.bank_allocations:
            conflict = _bank_reference_conflicts(
                provenance, reference, bank_reference, decision.bank_allocations,
            )
            has_amount = any(allocation.amount for allocation in decision.bank_allocations)
        else:
            has_amount = bool(decision.amount)
            conflict = provenance.has_identity(identity, section)
            candidates = bank_reference.ambiguous_imports if bank_reference is not None else {}
            if bank_reference is None or bank_reference.matched_label or candidates:
                # The same text can still reference a native document or other source.
                amount_key = (*reference, abs(money(decision.amount)))
                conflict = (
                    conflict
                    or (reference != identity and provenance.has_identity(reference, section))
                    or (has_amount and amount_key in provenance.amounts)
                    or any(
                        provenance.has_identity((position, str(import_id)), section)
                        for import_id in candidates
                    )
                )
            if has_amount and candidates and not conflict:
                ambiguous_filename_decisions[cell] = candidates
        if conflict:
            duplicates.add(cell)
            continue
        if has_amount:
            decisions[identity].add(cell)
        if decision.bank_allocations:
            # A typed allocation claims the account, even with separate evidence.
            allocations = {
                allocation.source_id: allocation.amount for allocation in decision.bank_allocations
            }
            native_bank = facts.native.get(("bank", position))
            if native_bank is not None:
                if _bank_supplement(native_bank, decision).status != "needs_review":
                    allocations_by_position[position] = allocations
            for source_id, allocated in allocations.items():
                if allocated:
                    bank_asset_decisions[position, str(source_id)].add(cell)
                if allocated < ZERO:
                    bank_debt_decisions[position, str(source_id)].add(cell)
        elif has_amount and bank_reference is not None:
            can_match_bank_group = section == "assets" or cell[0] == "other_current_debt"
            # A precise account reference also claims the overdraft in term debt.
            # A lender label alone does not distinguish an account from a separate loan.
            precise_term_debt = cell[0] == "long_term_debt" and not bank_reference.matched_label
            if bank_reference.identity is not None and (can_match_bank_group or precise_term_debt):
                index = bank_asset_decisions if section == "assets" else bank_debt_decisions
                index[identity].add(cell)
            elif bank_reference.matched_label and can_match_bank_group:
                shared_label_decisions.append((
                    cell, bank_reference.source_ids, decision.amount,
                ))
    for cell, candidates in ambiguous_filename_decisions.items():
        # A manual decision with an exact original can establish relevance even
        # when neither original provides a native balance at the cutoff.
        for import_id in candidates:
            if precise := decisions.get((cell[1], str(import_id))):
                duplicates.add(cell)
                duplicates.update(precise)
    for cell, owners, amount in shared_label_decisions:
        position = cell[1]
        native_bank = facts.native.get(("bank", position))
        if native_bank is None:
            continue
        match = _shared_bank_group_match(
            native_bank, owners, allocations_by_position.get(position, {}), amount, cell[0],
        )
        if match is not None:
            duplicates.add(cell)
        if match == "allocated":
            duplicates.add(("bank", position))
    for indexed in (decisions, bank_asset_decisions, bank_debt_decisions):
        duplicates.update(cell for cells in indexed.values() if len(cells) > 1 for cell in cells)
    return duplicates


@dataclass(frozen=True, slots=True)
class _BankSupplement:
    pending: dict[UUID, Decimal]
    missing: bool
    status: BookSupplementStatus
    discrepancies: list[BookBankAllocationDiscrepancy]


def _bank_supplement(native: NativeAmount, decision: BookAmountSupplement) -> _BankSupplement:
    accounts = {account.source_id: account for account in native.bank_accounts}
    pending: dict[UUID, Decimal] = {}
    discrepancies: list[BookBankAllocationDiscrepancy] = []
    uncovered_allocation = False
    for allocation in decision.bank_allocations:
        account = accounts.get(allocation.source_id)
        if account is None:
            uncovered_allocation = True
        elif account.status == "missing":
            pending[allocation.source_id] = allocation.amount
        elif account.native_amount is not None and account.native_amount != allocation.amount:
            discrepancies.append(BookBankAllocationDiscrepancy(
                source_id=allocation.source_id,
                manual_amount=allocation.amount,
                native_amount=account.native_amount,
                difference=money(account.native_amount - allocation.amount),
            ))
    missing = uncovered_allocation or any(
        account.status == "missing" and source_id not in pending
        for source_id, account in accounts.items()
    )
    status: BookSupplementStatus = "applied"
    if discrepancies or uncovered_allocation:
        status = "needs_review"
    elif len(pending) < len(decision.bank_allocations):
        status = "partially_superseded" if pending else "superseded"
    return _BankSupplement(pending, missing, status, discrepancies)


@dataclass(frozen=True, slots=True)
class _BankOverdraft:
    native: Decimal | None
    supplemental: Decimal
    incomplete: bool
    evidence: list[BookEvidence]


def _bank_overdraft(
    bank: NativeAmount, supplement: _BankSupplement | None,
    decision: BookAmountSupplement | None, scalar: BookAmountSupplement | None,
    day: date,
) -> _BankOverdraft:
    """Keep signed cutoff evidence while presenting borrowed amounts as liabilities."""
    native = {
        account.source_id: -account.native_amount
        for account in bank.bank_accounts
        if account.native_amount is not None and account.native_amount < ZERO
    }
    pending = supplement.pending if supplement is not None else {}
    unresolved = {
        account.source_id for account in bank.bank_accounts
        if account.status == "missing" and account.source_id not in pending
    }
    discrepancies = [
        item for item in supplement.discrepancies
        if min(item.manual_amount, ZERO) != min(item.native_amount, ZERO)
    ] if supplement is not None else []
    unresolved.update(item.source_id for item in discrepancies)
    proofs = [
        item for item in bank.evidence
        if item.bank_source_id in native or item.bank_source_id in unresolved
    ]
    manual = ZERO
    if supplement is not None and decision is not None:
        for source_id, amount in pending.items():
            if amount < ZERO:
                manual -= amount
                proofs.append(evidence(
                    "book_supplement", decision.source_reference, decision.basis, day,
                    amount, bank_source_id=source_id,
                ))
        proofs.extend(
            evidence(
                "book_supplement", decision.source_reference, decision.basis, day,
                item.manual_amount, bank_source_id=item.source_id,
            )
            for item in discrepancies
        )
    if scalar is not None:
        manual -= scalar.amount
        proofs.append(evidence(
            "book_supplement", scalar.source_reference, scalar.basis, day, scalar.amount,
        ))
    incomplete = (
        bank.incomplete if supplement is None else supplement.missing or bool(discrepancies)
    )
    verified = any(account.native_amount is not None for account in bank.bank_accounts)
    native_amount = sum(native.values(), ZERO) if verified else None
    return _BankOverdraft(native_amount, manual, incomplete, proofs)


def _status(amount: Decimal | None) -> BookAmountStatus:
    if amount is None:
        return "unknown"
    if amount == ZERO:
        return "confirmed_zero"
    return "calculated"


def _amount(
    facts: _BookFacts,
    row_id: BookRowId,
    position: BookPosition,
    duplicate_references: set[BookCell],
    bank_supplement: _BankSupplement | None,
    overdraft: _BankOverdraft | None,
    *,
    include_private_funding: bool = True,
) -> BookAmount:
    cell = row_id, position
    native = facts.native.get(cell, NativeAmount())
    effective = facts.effective_decision(cell)
    decision = effective.value if effective is not None else None
    vat_basis = effective.vat_reconciliation_basis if effective else None
    day = (
        date(facts.identity.year, 1, 1)
        if position == "opening"
        else date(
            facts.identity.year,
            12,
            31,
        )
    )
    if position == "opening" and facts.prior_close is not None:
        close = facts.prior_close
        value = close.closing.get(row_id) if close.currency == facts.currency else None
        proof = evidence(
            "prior_close",
            close.close_version_id,
            str(close.close_version),
            day,
            value.amount if value is not None else None,
        )
        if value is not None:
            return value.model_copy(
                update={
                    "evidence": [proof, *value.evidence], "can_edit": False,
                    "can_mark_not_applicable": False,
                    "supplement_origin": "inherited" if value.supplement is not None else None,
                }
            )
        return BookAmount(
            native_amount=None,
            supplemental_amount=None,
            amount=None,
            status="unknown",
            explanation_key="incomeTax.balance.status.unknown",
            evidence=[proof],
            supplement=None,
            can_edit=False,
            can_mark_not_applicable=False,
        )

    proofs = list(native.evidence)
    can_mark_not_applicable = _can_mark_not_applicable(native)
    has_overdraft = overdraft is not None and bool(overdraft.native or overdraft.supplemental)
    native_amount = (
        native.amount if not native.incomplete or _has_numeric_evidence(native) else None
    )
    amount = native_amount if not native.incomplete else None
    supplemental_amount = None
    supplement_status: BookSupplementStatus | None = None
    bank_discrepancies: list[BookBankAllocationDiscrepancy] = []
    not_applicable = False
    inherited = (
        position == "opening" and facts.predecessor is not None and cell not in facts.decisions
    )
    if decision is not None:
        if cell in duplicate_references:
            amount, supplement_status = None, "needs_review"
        elif decision.kind == "not_applicable":
            if can_mark_not_applicable:
                amount, supplement_status, not_applicable = ZERO, "applied", True
            else:
                supplement_status = "needs_review"
        elif decision.bank_allocations:
            assert bank_supplement is not None
            bank_discrepancies = bank_supplement.discrepancies
            supplement_status = bank_supplement.status
            if bank_supplement.pending:
                supplemental_amount = sum(
                    (max(value, ZERO) for value in bank_supplement.pending.values()), ZERO,
                )
            amount = None
            if not bank_supplement.missing and not any(
                max(item.manual_amount, ZERO) != max(item.native_amount, ZERO)
                for item in bank_discrepancies
            ):
                amount = (native_amount or ZERO) + (supplemental_amount or ZERO)
        elif _scalar_amount_conflict(
            facts.provenance, cell, native, decision,
            facts.private_funding if include_private_funding else None,
        ) or (
            row_id == "bank" and native.bank_accounts
        ) or (has_overdraft and decision.mode == "documented_balance"):
            amount, supplement_status = None, "needs_review"
        else:
            reported = max(decision.amount, ZERO) if row_id == "bank" else decision.amount
            if decision.mode == "documented_balance":
                amount = money(reported)
                supplemental_amount = money(amount - (native_amount or ZERO))
            else:
                supplemental_amount = money(reported)
                if not native.incomplete:
                    amount = (native_amount or ZERO) + supplemental_amount
            supplement_status = "applied"
        allocations = decision.bank_allocations if decision.kind == "amount" else []
        if allocations:
            proofs.extend(
                evidence(
                    "book_supplement", decision.source_reference, decision.basis, day,
                    allocation.amount, bank_source_id=allocation.source_id,
                )
                for allocation in allocations
            )
        else:
            proof = evidence(
                "book_supplement", decision.source_reference, decision.basis, day,
                decision.amount
                if decision.kind == "amount" and supplemental_amount is not None else None,
            )
            proof.vat_reconciliation_reference = vat_basis
            proofs.append(proof)
    if overdraft is not None:
        proofs.extend(overdraft.evidence)
        if overdraft.native is not None:
            native_amount = (native_amount or ZERO) + overdraft.native
        elif overdraft.incomplete and native_amount == ZERO and not _has_numeric_evidence(native):
            native_amount = None
        if overdraft.supplemental:
            supplemental_amount = (supplemental_amount or ZERO) + overdraft.supplemental
        if overdraft.incomplete:
            amount = None
        elif amount is not None:
            amount += (overdraft.native or ZERO) + overdraft.supplemental
        if overdraft.incomplete or has_overdraft:
            if not_applicable:
                supplement_status = "needs_review"
            not_applicable = can_mark_not_applicable = False
    if inherited:
        assert facts.predecessor is not None
        proofs.append(
            evidence(
                "provisional_carry",
                facts.predecessor.id,
                str(facts.predecessor.year),
                day,
                amount if decision is not None or (overdraft and overdraft.supplemental) else None,
            )
        )

    status = "not_applicable" if not_applicable else _status(amount)
    result = BookAmount(
        native_amount=money(native_amount) if native_amount is not None else None,
        supplemental_amount=supplemental_amount,
        amount=money(amount) if amount is not None else None,
        status=status,
        explanation_key=f"incomeTax.balance.status.{status}",
        evidence=proofs,
        supplement=decision,
        vat_reconciliation_basis=vat_basis,
        supplement_origin=("inherited" if inherited else "local") if decision is not None else None,
        supplement_status=supplement_status,
        bank_accounts=native.bank_accounts,
        bank_discrepancies=bank_discrepancies,
        can_edit=True,
        can_mark_not_applicable=can_mark_not_applicable,
    )
    if (
        include_private_funding and row_id == "owner_contributions"
        and facts.private_funding is not None
    ):
        return project_owner_contributions(result, facts.private_funding)
    return result


def _complete_sum(values: list[Decimal | None]) -> Decimal | None:
    if any(item is None for item in values):
        return None
    return money(sum((item for item in values if item is not None), ZERO))


def _difference(left: Decimal | None, right: Decimal | None) -> Decimal | None:
    return money(left - right) if left is not None and right is not None else None


def _totals(
    rows: list[BookBalanceRow], position: Literal["opening", "closing"]
) -> BookBalanceTotals:
    parts: dict[str, list[Decimal | None]] = {"assets": [], "equity": [], "liabilities": []}
    for row in rows:
        value = row.opening if position == "opening" else row.closing
        if value is not None:
            parts[row.section].append(value.amount)
    assets, equity, liabilities = (_complete_sum(parts[key]) for key in parts)
    right = _complete_sum([equity, liabilities])
    return BookBalanceTotals(
        assets=assets,
        equity=equity,
        liabilities=liabilities,
        liabilities_and_equity=right,
        difference=_difference(assets, right),
    )


def _opening_basis(facts: _BookFacts, opening: BookBalanceTotals) -> BookOpeningBasis:
    kind: Literal["undocumented", "documented", "prior_close", "provisional_carry"]
    if facts.prior_close is not None:
        kind = "prior_close"
    elif facts.predecessor is not None:
        kind = "provisional_carry"
    elif opening.difference is not None:
        kind = "documented"
    else:
        kind = "undocumented"
    return BookOpeningBasis(
        kind=kind,
        explanation_key=f"incomeTax.balance.opening.{kind}",
        previous_book_year=facts.predecessor,
        close_version_id=facts.prior_close.close_version_id if facts.prior_close else None,
        close_version=facts.prior_close.close_version if facts.prior_close else None,
        provisional=kind != "prior_close",
    )


def _compute_equity(
    worksheet: IncomeTaxWorksheet,
    currency: str,
    rows: list[BookBalanceRow],
    opening: BookBalanceTotals,
    closing: BookBalanceTotals,
) -> BookEquityCheck:
    flows = {row.id: row.period.amount for row in rows if row.period is not None}
    contributions, drawings = flows["owner_contributions"], flows["owner_drawings"]
    equity_delta = _difference(closing.equity, opening.equity)
    result = (
        money(equity_delta + drawings - contributions)
        if equity_delta is not None and drawings is not None and contributions is not None
        else None
    )
    pnl = worksheet.profit_loss
    native_profit = supplemental = profit = None
    if pnl is not None and (
        worksheet.currency == currency or worksheet.accounting_basis == "empty"
    ):
        native_profit = pnl.profit
        supplemental = pnl.supplemental_profit_delta
        profit = pnl.period_result if pnl.period_result is not None else native_profit
    return BookEquityCheck(
        opening_equity=opening.equity,
        closing_equity=closing.equity,
        owner_contributions=contributions,
        owner_drawings=drawings,
        equity_result=result,
        native_profit=native_profit,
        supplemental_profit_delta=supplemental,
        book_profit=profit,
        difference=_difference(result, profit),
        provisional=True,
    )


def _project(facts: _BookFacts) -> BookBalanceSheet:
    duplicates = _duplicate_references(facts)
    bank_supplements: dict[BookPosition, _BankSupplement] = {}
    overdrafts: dict[BookPosition, _BankOverdraft] = {}
    boundaries: tuple[tuple[BookPosition, date], ...] = (
        ("opening", date(facts.identity.year, 1, 1)),
        ("closing", date(facts.identity.year, 12, 31)),
    )
    for position, day in boundaries:
        cell: BookCell = "bank", position
        bank = facts.native[cell]
        effective = facts.effective_decision(cell)
        decision = effective.value if effective is not None else None
        supplement = None
        scalar = None
        if cell not in duplicates and isinstance(decision, BookAmountSupplement):
            if decision.bank_allocations:
                supplement = bank_supplements[position] = _bank_supplement(bank, decision)
            elif (
                decision.amount < ZERO and not bank.bank_accounts
                and not _scalar_amount_conflict(facts.provenance, cell, bank, decision)
            ):
                scalar = decision
        if facts.currency == "EUR" or scalar is not None:
            overdrafts[position] = _bank_overdraft(
                bank, supplement, decision if isinstance(decision, BookAmountSupplement) else None,
                scalar, day,
            )
    def amount(row: BookRowId, position: BookPosition) -> BookAmount:
        return _amount(
            facts, row, position, duplicates,
            bank_supplements.get(position) if row == "bank" else None,
            overdrafts.get(position) if row == "other_current_debt" else None,
        )

    rows = []
    for row_id, section in _ROWS.items():
        flow = section == "owner_movements"
        rows.append(
            BookBalanceRow(
                id=row_id,
                section=section,
                explanation_key=f"incomeTax.balance.rows.{row_id}",
                opening=None if flow else amount(row_id, "opening"),
                closing=None if flow else amount(row_id, "closing"),
                period=amount(row_id, "period") if flow else None,
            )
        )
    opening, closing = _totals(rows, "opening"), _totals(rows, "closing")
    opening_basis = _opening_basis(facts, opening)
    equity = _compute_equity(facts.worksheet, facts.currency, rows, opening, closing)
    basis_version = income_tax._digest(
        [
            facts.identity.model_dump(mode="json"),
            facts.currency,
            opening_basis.model_dump(mode="json"),
            [row.model_dump(mode="json") for row in rows],
            sorted(facts.provenance.scoped_identities),
            [
                decision.revision.model_dump(mode="json")
                for cell, decision in sorted(facts.effective_decisions().items())
                if cell not in facts.decisions
            ],
            equity.model_dump(mode="json"),
            facts.worksheet.basis_version,
            facts.private_funding_basis,
        ]
    )
    return BookBalanceSheet(
        book_year=facts.identity,
        currency=facts.currency,
        opening_on=date(facts.identity.year, 1, 1),
        closing_on=date(facts.identity.year, 12, 31),
        opening_basis=opening_basis,
        basis_version=basis_version,
        supplement_version=facts.version,
        rows=rows,
        opening_totals=opening,
        closing_totals=closing,
        equity_check=equity,
        private_funding=facts.private_funding,
        legacy_funding_close=facts.legacy_funding_close,
        legacy_owner_contributions=facts.legacy_owner_contributions,
    )


async def read_annual_worksheet(
    session: AsyncSession,
    company_id: UUID,
    year: int,
    *,
    prior_close_reader: PriorCloseReader = no_prior_close,
) -> AnnualIncomeTaxWorksheet:
    from jai.services.reporting.book_close_snapshot import read_active_closes

    identity = identify_book_year(company_id, year)
    for attempt in range(3):
        await _begin(session, company_id, write=True)
        close = (await read_active_closes(session, [year])).get(year)
        if close is not None:
            # Filing presentation retains the current edition. The book facts
            # displayed beside it come from the active immutable close.
            worksheet, _ = await income_tax.project_accounting_on_snapshot(
                session, company_id, year,
            )
            return AnnualIncomeTaxWorksheet(
                **worksheet.model_dump(), balance_sheet=close.snapshot.worksheet.balance_sheet,
            )
        facts = await _load(session, identity, prior_close_reader)
        if facts.year_exists and (
            facts.stored_currency is not None or not facts.has_monetary_basis
        ):
            break
        try:
            await ensure_book_year(
                session, identity, facts.currency if facts.has_monetary_basis else None,
            )
            await session.commit()
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) != "40001" or attempt == 2:
                raise
            await session.rollback()
        else:
            break
    return _annual_worksheet(facts)


def _annual_worksheet(facts: _BookFacts) -> AnnualIncomeTaxWorksheet:
    return AnnualIncomeTaxWorksheet(
        **facts.worksheet.model_dump(), balance_sheet=_project(facts),
    )


async def project_annual_worksheet_on_snapshot(
    session: AsyncSession, identity: BookYearIdentity, prior_close_reader: PriorCloseReader,
    *, include_private_funding: bool = True,
) -> AnnualIncomeTaxWorksheet:
    """Read the live annual worksheet without establishing a book-year record."""
    return _annual_worksheet(await _load(
        session, identity, prior_close_reader, include_private_funding=include_private_funding,
    ))


@dataclass(slots=True)
class BookSnapshotProjection:
    worksheet: AnnualIncomeTaxWorksheet
    contributions: list[ProfitLossContribution]
    supplement_references: list[BookSupplementRevisionReference]
    bank: BookBankFacts
    owner_movements: list[BankOwnerMovementRead]


async def project_book_on_snapshot(
    session: AsyncSession,
    identity: BookYearIdentity,
    prior_close_reader: PriorCloseReader,
    *,
    recognition_through: date,
    bank_source_override: BankSourceRead | None = None,
) -> BookSnapshotProjection:
    """Read the existing book projection without establishing the year identity."""
    facts = await _load(
        session, identity, prior_close_reader, recognition_through=recognition_through,
        bank_source_override=bank_source_override,
    )
    return BookSnapshotProjection(
        _annual_worksheet(facts), facts.contributions,
        [decision.revision for decision in facts.effective_decisions().values()],
        facts.bank, facts.owner_movements,
    )


def _reject(
    http_status: int,
    code: Literal["invalid_supplement", "version_conflict", "basis_conflict", "revision_not_found"],
    sheet: BookBalanceSheet | None = None,
    issues: list[BookSupplementIssue] | None = None,
) -> BookSupplementRejected:
    return BookSupplementRejected(
        http_status,
        BookSupplementErrorDetail(
            code=code,
            current_version=sheet.supplement_version if sheet else None,
            current_basis=sheet.basis_version if sheet else None,
            issues=issues or [],
        ),
    )


def _invalid_edit(
    facts: _BookFacts,
    cell: BookCell,
    decision: BookSupplement | None,
    current: BookAmount | None,
) -> BookSupplementIssueCode | None:
    row, position = cell
    flow = _ROWS[row] == "owner_movements"
    if (position == "period") != flow:
        return "invalid_position"
    if position == "opening" and facts.prior_close is not None:
        return "prior_close_locked"
    if decision is None:
        return None if cell in facts.decisions else "no_change"
    native = facts.native.get(cell, NativeAmount())
    if decision.kind == "not_applicable" and (
        current is None or not current.can_mark_not_applicable
    ):
        return "native_evidence_conflict"
    effective = facts.effective_decision(cell)
    if effective is not None and decision == effective.value:
        return "no_change"
    if isinstance(decision, BookAmountSupplement) and flow and decision.amount < ZERO:
        return "negative_amount"
    if isinstance(decision, BookAmountSupplement):
        if decision.bank_allocations:
            if row != "bank" or facts.currency != "EUR":
                return "invalid_bank_allocation"
            accounts = {account.source_id: account.status for account in native.bank_accounts}
            sources = {allocation.source_id for allocation in decision.bank_allocations}
            if (
                len(sources) != len(decision.bank_allocations) or sources - accounts.keys()
                or sum((allocation.amount for allocation in decision.bank_allocations), ZERO)
                != decision.amount
            ):
                return "invalid_bank_allocation"
            if any(accounts[source_id] == "verified" for source_id in sources):
                return "native_evidence_conflict"
            return None
        if _scalar_amount_conflict(facts.provenance, cell, native, decision, facts.private_funding):
            return "native_evidence_conflict"
        if row == "bank" and native.bank_accounts:
            return "bank_allocation_required" if native.incomplete else "native_evidence_conflict"
    return None


def _normalize_decision(
    decision: BookSupplementInput | None,
) -> tuple[BookSupplement | None, BookSupplementIssueCode | None]:
    if decision is None or decision.kind == "not_applicable":
        return decision, None
    allocations = sorted(decision.bank_allocations, key=lambda item: item.source_id)
    bank = [
        BookBankAllocation(source_id=allocation.source_id, amount=money(allocation.amount))
        for allocation in allocations
    ]
    total = (
        sum((allocation.amount for allocation in bank), ZERO)
        if isinstance(decision, BookBankAmountInput) else money(decision.amount)
    )
    if abs(total) > _MAX_BOOK_AMOUNT:
        return None, "invalid_bank_allocation"
    return BookAmountSupplement(
        kind="amount", amount=total, mode=decision.mode, basis=decision.basis,
        source_reference=decision.source_reference, bank_allocations=bank,
    ), None


def _balance_cells(sheet: BookBalanceSheet) -> dict[BookCell, BookAmount]:
    amounts: dict[BookCell, BookAmount] = {}
    for row in sheet.rows:
        cells: tuple[tuple[BookPosition, BookAmount | None], ...] = (
            ("opening", row.opening), ("closing", row.closing), ("period", row.period),
        )
        for position, value in cells:
            if value is not None:
                amounts[row.id, position] = value
    return amounts


def _validate(
    facts: _BookFacts,
    command: BookSupplementCommand,
    current: BookBalanceSheet,
    *,
    vat_reconciliation_basis: bool | None = None,
) -> tuple[list[BookSupplementChange], BookBalanceSheet]:
    if command.expected_version != current.supplement_version:
        raise _reject(409, "version_conflict", current)
    if command.expected_basis != current.basis_version:
        raise _reject(409, "basis_conflict", current)
    issues: list[BookSupplementIssue] = []
    changes: list[BookSupplementChange] = []
    seen: set[BookCell] = set()
    amounts = _balance_cells(current)
    for edit in command.edits:
        cell = edit.row_id, edit.position
        decision, normalization_issue = _normalize_decision(edit.decision)
        issue: BookSupplementIssueCode | None = (
            "duplicate_edit" if cell in seen
            else normalization_issue or _invalid_edit(facts, cell, decision, amounts.get(cell))
        )
        if issue is not None:
            issues.append(
                BookSupplementIssue(code=issue, row_id=edit.row_id, position=edit.position)
            )
        else:
            previous = facts.effective_decision(cell)
            changes.append(
                BookSupplementChange(
                    row_id=edit.row_id,
                    position=edit.position,
                    previous_decision=previous.value if previous is not None else None,
                    previous_vat_reconciliation_basis=(
                        previous.vat_reconciliation_basis if previous else None
                    ),
                    vat_reconciliation_basis=vat_reconciliation_basis if decision else None,
                    previous_amount=amounts[cell].amount,
                    previous_supplement_revision=previous.revision if previous else None,
                    decision=decision,
                )
            )
        seen.add(cell)

    for change in changes:
        cell = change.row_id, change.position
        if change.decision is None:
            facts.decisions.pop(cell, None)
        else:
            facts.decisions[cell] = _VersionedDecision(
                change.decision,
                BookSupplementRevisionReference(
                    book_year=facts.identity, version=facts.version + 1, position=change.position,
                ),
                change.vat_reconciliation_basis,
            )
    duplicates = _duplicate_references(facts)
    for change in changes:
        cell = change.row_id, change.position
        if change.decision is not None and cell in duplicates:
            issues.append(
                BookSupplementIssue(code="duplicate_evidence", row_id=cell[0], position=cell[1])
            )
    if issues:
        raise _reject(400, "invalid_supplement", current, issues)
    proposed = _project(facts)
    projected = _balance_cells(proposed)
    for change in changes:
        decision = change.decision
        if change.row_id != "other_current_debt" or decision is None:
            continue
        # A bank edit in the same command can establish an overdraft.
        # Review full-row decisions against the resulting liability.
        value = projected[change.row_id, change.position]
        if (decision.kind == "not_applicable" and not value.can_mark_not_applicable) or (
            decision.kind == "amount" and decision.mode == "documented_balance"
            and value.supplement_status == "needs_review"
        ):
            issues.append(BookSupplementIssue(
                code="native_evidence_conflict", row_id=change.row_id, position=change.position,
            ))
    if issues:
        raise _reject(400, "invalid_supplement", current, issues)
    return changes, proposed


async def _record(
    session: AsyncSession,
    facts: _BookFacts,
    current: BookBalanceSheet,
    proposed: BookBalanceSheet,
    changes: list[BookSupplementChange],
    reason: str,
    actor_id: UUID,
    *,
    default_vat_reconciliation_reason: bool | None = None,
) -> bool:
    has_monetary_basis = facts.has_monetary_basis or any(
        isinstance(change.decision, BookAmountSupplement) for change in changes
    )
    if not facts.year_exists or facts.stored_currency is None and has_monetary_basis:
        await ensure_book_year(
            session, facts.identity, facts.currency if has_monetary_basis else None,
        )
    key = {
        "company_id": facts.identity.company_id,
        "book_year_id": facts.identity.id,
        "version": facts.version + 1,
    }
    version = await session.scalar(
        insert(RevisionRecord)
        .values(
            **key,
            previous_version=facts.version or None,
            basis_version=current.basis_version,
            opening_provenance=proposed.opening_basis.model_dump(mode="json"),
            reason=reason,
            default_vat_reconciliation_reason=default_vat_reconciliation_reason,
            actor_id=actor_id,
            saved_at=datetime.now(UTC),
        )
        .on_conflict_do_nothing(
            index_elements=["company_id", "book_year_id", "version"],
        )
        .returning(RevisionRecord.version)
    )
    if version is None:
        return False
    amounts = _balance_cells(proposed)
    decisions: list[dict[str, object]] = []
    allocations: list[dict[str, object]] = []
    for change in changes:
        cell = change.row_id, change.position
        decision_key = {**key, "row_id": change.row_id, "position": change.position}
        previous = change.previous_supplement_revision
        effective = facts.effective_decision(cell)
        reference = effective.revision if effective is not None else None
        decisions.append({
            **decision_key,
            "previous_value": change.previous_amount,
            "previous_vat_reconciliation_basis": change.previous_vat_reconciliation_basis,
            "vat_reconciliation_basis": change.vat_reconciliation_basis,
            "previous_book_year_id": previous.book_year.id if previous is not None else None,
            "previous_revision_version": previous.version if previous is not None else None,
            "previous_revision_position": previous.position if previous is not None else None,
            "effective_value": amounts[cell].amount,
            "effective_book_year_id": reference.book_year.id if reference is not None else None,
            "effective_revision_version": reference.version if reference is not None else None,
            "effective_revision_position": reference.position if reference is not None else None,
            **_decision_columns(change.previous_decision, "previous_"),
            **_decision_columns(change.decision),
        })
        for is_previous, decision in ((True, change.previous_decision), (False, change.decision)):
            if isinstance(decision, BookAmountSupplement):
                allocations.extend({
                    **decision_key,
                    "is_previous": is_previous,
                    "source_id": allocation.source_id,
                    "amount": allocation.amount,
                } for allocation in decision.bank_allocations)
    await session.execute(insert(DecisionRecord), decisions)
    if allocations:
        await session.execute(insert(AllocationRecord), allocations)
    facts.version = version
    return True


async def _reproject_funding_after_supplement(
    session: AsyncSession, facts: _BookFacts,
) -> BookBalanceSheet:
    """Evaluate overlap against the proposed supplement in the guarded transaction."""
    from jai.services.reporting import private_funding
    from jai.services.reporting.private_funding_sources import read_m21_owner_cell

    identity = facts.identity
    cell: BookCell = "owner_contributions", "period"
    book = await session.get(BookYear, (identity.company_id, identity.id))
    proposed_book = BookYear(
        company_id=identity.company_id, id=identity.id, year=identity.year,
        currency=facts.currency, close_version_counter=book.close_version_counter if book else 0,
    )
    effective = facts.decisions.get(cell)
    proposed_decision = (
        DecisionRecord(version=effective.revision.version, **_decision_columns(effective.value))
        if effective is not None else None
    )

    async def read_owner_cell(
        snapshot: AsyncSession, company_id: UUID, year: int,
    ) -> tuple[str, BookAmount]:
        if year == identity.year:
            base = _amount(
                facts, *cell, _duplicate_references(facts), None, None,
                include_private_funding=False,
            )
            return facts.currency, base
        return await read_m21_owner_cell(snapshot, company_id, year)

    projection = await private_funding.project_on_snapshot(
        session, identity.company_id, identity.year, read_owner_cell=read_owner_cell,
        book_currency=facts.currency, owner_movements=facts.owner_movements,
        supplement_override=(proposed_book, proposed_decision),
    )
    facts.private_funding = projection.preview
    facts.private_funding_basis = private_funding.book_funding_basis(projection.preview)
    return _project(facts)


async def review_supplements(
    session: AsyncSession,
    company_id: UUID,
    actor_id: UUID,
    year: int,
    command: BookSupplementCommand,
    *,
    save: bool,
    prior_close_reader: PriorCloseReader = no_prior_close,
) -> BookBalanceSheet:
    await book_guard.begin_write(session, company_id)
    await book_guard.guard_years(session, year)
    identity = identify_book_year(company_id, year)
    facts = await _load(session, identity, prior_close_reader)
    current = _project(facts)
    changes, proposed = _validate(facts, command, current)
    writes_owner_supplement = any(change.row_id == "owner_contributions" for change in changes)
    if writes_owner_supplement:
        from jai.services.reporting.private_funding import guard_frozen_coverage

        await guard_frozen_coverage(session, ("SUPPLEMENT", identity.id))
    if (facts.private_funding and facts.private_funding.items) or writes_owner_supplement:
        proposed = await _reproject_funding_after_supplement(session, facts)
    adds_monetary_history = any(
        isinstance(change.decision, BookAmountSupplement)
        and not isinstance(change.previous_decision, BookAmountSupplement)
        for change in changes
    )
    await book_guard.guard_years(
        session, new_history_year=year if adds_monetary_history else None,
        new_predecessor_year=year if facts.version == 0 else None,
    )
    if not save:
        # The review is still based on the saved version and its source basis.
        return proposed.model_copy(update={"basis_version": current.basis_version})
    try:
        inserted = await _record(
            session, facts, current, proposed, changes, command.reason, actor_id
        )
        if inserted:
            await session.commit()
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != "40001":
            raise
        inserted = False
    if not inserted:
        await session.rollback()
        await _begin(session, company_id)
        latest = await _load(session, identity, prior_close_reader)
        raise _reject(409, "version_conflict", _project(latest))
    return proposed.model_copy(update={"supplement_version": facts.version})


async def read_supplement_revision(
    session: AsyncSession,
    company_id: UUID,
    year: int,
    version: int,
) -> BookSupplementRevision:
    await _begin(session, company_id)
    identity = identify_book_year(company_id, year)
    return await read_supplement_revision_on_snapshot(session, identity, version)


async def read_supplement_revision_on_snapshot(
    session: AsyncSession, identity: BookYearIdentity, version: int,
) -> BookSupplementRevision:
    record = await session.scalar(
        select(RevisionRecord).where(
            RevisionRecord.book_year_id == identity.id,
            RevisionRecord.version == version,
        )
    )
    if record is None:
        raise _reject(404, "revision_not_found")
    rows = (await session.scalars(
        select(DecisionRecord)
        .where(
            DecisionRecord.book_year_id == identity.id,
            DecisionRecord.version == version,
        )
        .options(selectinload(DecisionRecord.bank_allocations))
        .order_by(DecisionRecord.position, DecisionRecord.row_id)
    )).all()
    other_years = {
        year_id for row in rows
        for year_id in (row.previous_book_year_id, row.effective_book_year_id)
        if year_id is not None and year_id != identity.id
    }
    identities = {identity.id: identity}
    if other_years:
        referenced_years = await session.scalars(
            select(BookYear).where(BookYear.id.in_(other_years))
        )
        for referenced in referenced_years:
            identities[referenced.id] = BookYearIdentity(
                id=referenced.id, company_id=referenced.company_id, year=referenced.year,
            )
    return BookSupplementRevision(
        book_year=identity,
        version=record.version,
        previous_version=record.previous_version or 0,
        basis_version=record.basis_version,
        reason=record.reason,
        default_vat_reconciliation_reason=record.default_vat_reconciliation_reason,
        actor_id=record.actor_id,
        saved_at=record.saved_at,
        changes=[
            BookSupplementChange(
                row_id=cast(BookRowId, row.row_id),
                position=cast(BookPosition, row.position),
                previous_decision=_decision(row, previous=True),
                previous_vat_reconciliation_basis=row.previous_vat_reconciliation_basis,
                vat_reconciliation_basis=row.vat_reconciliation_basis,
                previous_amount=(
                    money(row.previous_value) if row.previous_value is not None else None
                ),
                previous_supplement_revision=(
                    BookSupplementRevisionReference(
                        book_year=identities[row.previous_book_year_id],
                        version=row.previous_revision_version,
                        position=cast(BookPosition, row.previous_revision_position),
                    ) if row.previous_revision_version is not None
                    and row.previous_book_year_id is not None else None
                ),
                decision=_decision(row),
                effective_amount=(
                    money(row.effective_value) if row.effective_value is not None else None
                ),
                effective_supplement_revision=(
                    BookSupplementRevisionReference(
                        book_year=identities[row.effective_book_year_id],
                        version=row.effective_revision_version,
                        position=cast(BookPosition, row.effective_revision_position),
                    ) if row.effective_revision_version is not None
                    and row.effective_book_year_id is not None else None
                ),
            )
            for row in rows
        ],
    )
