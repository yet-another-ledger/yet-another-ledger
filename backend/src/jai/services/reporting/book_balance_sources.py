"""Dated native evidence for general books."""

from collections import defaultdict
from collections.abc import Mapping, Set
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from jai.models.expense import Expense
from jai.models.fixed_asset import FixedAsset
from jai.schemas.bank import BankSourceRead
from jai.schemas.bank_owner import BankOwnerMovementRead
from jai.schemas.iban import normalize_iban
from jai.schemas.income_tax import (
    BookAmount,
    BookAmountStatus,
    BookBankAccountCoverage,
    BookEvidence,
    BookEvidenceKind,
    BookPosition,
    BookRowId,
)
from jai.schemas.private_funding import PrivateFundingPreview
from jai.services.bank import read_sources
from jai.services.bank_owner_history import movement_list
from jai.services.bank_posting_chain import DaySpan, Period, balance_at, booking_spans
from jai.services.bank_posting_history import read_accounts
from jai.services.bank_posting_match import AccountEvidence
from jai.services.fixed_asset_preview import build_monthly_fixed_asset_schedule
from jai.services.money import quantize_to_minor_unit
from jai.services.reporting.book_close_snapshot import read_active_closes
from jai.services.reporting.pl import _persisted_basis_currency, fixed_asset_recognition_cutoff

ZERO = Decimal("0.00")
type BookCell = tuple[BookRowId, BookPosition]
type BookSection = Literal["assets", "liabilities", "equity", "owner_movements"]
type BankReferenceKey = tuple[Literal["uuid", "account_uuid", "iban", "label"], str]


def money(amount: Decimal) -> Decimal:
    return quantize_to_minor_unit(amount) if amount else ZERO


def reference_key(reference: str) -> str:
    return " ".join(reference.casefold().split())


@dataclass(frozen=True, slots=True)
class BankReferenceIndex:
    owners: Mapping[BankReferenceKey, set[UUID]]
    imports_by_file_id: Mapping[str, UUID]
    imports_by_filename: Mapping[str, set[UUID]]


@dataclass(frozen=True, slots=True)
class BankReferenceMatch:
    source_ids: set[UUID]
    identity: str | None
    matched_label: bool = False
    ambiguous_imports: Mapping[UUID, set[UUID]] = field(default_factory=dict)

    def for_allocated_sources(self, source_ids: set[UUID]) -> "BankReferenceMatch":
        eligible = [
            (import_id, owners) for import_id, owners in self.ambiguous_imports.items()
            if source_ids <= owners
        ]
        if len(eligible) != 1:
            return self
        (import_id, owners), = eligible
        return BankReferenceMatch(owners, str(import_id))


def resolve_bank_reference(
    index: BankReferenceIndex, reference: str, *, recognized_imports: Set[UUID],
) -> BankReferenceMatch | None:
    """Resolve account aliases and confirmed bank evidence before display labels."""
    key = reference_key(reference)
    if owners := index.owners.get(("uuid", key)):
        return BankReferenceMatch(owners, key)
    if file_import := index.imports_by_file_id.get(key):
        identity = str(file_import)
        return BankReferenceMatch(index.owners["uuid", identity], identity)
    # Match the identifiers rendered by the worksheet's English and Chinese locales.
    label, separator, display = reference.rpartition("·")
    identifier = " ".join(display.split())
    id_caption, _, source_id = identifier.lower().rpartition(" ")
    iban_caption, _, iban_value = identifier.partition(" ")
    shows_iban = iban_caption.lower() == "iban"
    owners = None
    if id_caption in {"account id", "账户 id"}:
        owners = index.owners.get(("account_uuid", source_id))
    elif not separator or shows_iban:
        try:
            iban = normalize_iban(iban_value if shows_iban else identifier)
        except ValueError:
            pass
        else:
            owners = index.owners.get(("iban", iban))
    if owners and (
        not separator or owners <= index.owners.get(("label", reference_key(label)), set())
    ):
        return BankReferenceMatch(owners, str(next(iter(owners))))
    if file_imports := index.imports_by_filename.get(key):
        if len(file_imports) > 1:
            # Prefer cutoff evidence while retaining confirmed ownership when
            # none of the originals can prove a balance at this cutoff.
            file_imports = file_imports.intersection(recognized_imports) or file_imports
        if len(file_imports) > 1:
            candidates = {
                import_id: index.owners["uuid", str(import_id)] for import_id in file_imports
            }
            return BankReferenceMatch(
                {owner for owners in candidates.values() for owner in owners},
                None,
                ambiguous_imports=candidates,
            )
        identity = str(next(iter(file_imports)))
        return BankReferenceMatch(index.owners["uuid", identity], identity)
    if owners := index.owners.get(("label", key)):
        account_identity = str(next(iter(owners))) if len(owners) == 1 else None
        return BankReferenceMatch(owners, account_identity, matched_label=True)
    return None


@dataclass(frozen=True, slots=True)
class NativeSourceAlias:
    """An alternate source for a specific proof and its accounting role."""

    proof: BookEvidence
    source_id: UUID
    section: BookSection


@dataclass(slots=True)
class NativeAmount:
    amount: Decimal | None = None
    evidence: list[BookEvidence] = field(default_factory=list)
    incomplete: bool = False
    bank_accounts: list[BookBankAccountCoverage] = field(default_factory=list)
    source_aliases: list[NativeSourceAlias] = field(default_factory=list)

    @property
    def has_known_nonzero_balance(self) -> bool:
        return not self.incomplete and self.amount not in (None, ZERO)


def evidence(
    kind: BookEvidenceKind,
    source_id: UUID | str,
    reference: str | None,
    effective_on: date | None,
    amount: Decimal | None,
    *,
    period_start: date | None = None,
    period_end: date | None = None,
    related_invoice_id: UUID | None = None,
    related_quote_id: UUID | None = None,
    bank_import_id: UUID | None = None,
    bank_entry_id: UUID | None = None,
    bank_source_id: UUID | None = None,
) -> BookEvidence:
    rounded = money(amount) if amount is not None else None
    return BookEvidence(
        kind=kind,
        source_id=str(source_id),
        reference=reference,
        effective_on=effective_on,
        amount=rounded if rounded == amount else amount,
        explanation_key=f"incomeTax.balance.evidence.{kind}",
        period_start=period_start,
        period_end=period_end,
        related_invoice_id=related_invoice_id,
        related_quote_id=related_quote_id,
        bank_import_id=bank_import_id,
        bank_entry_id=bank_entry_id,
        bank_source_id=bank_source_id,
    )


def _bank_deposits_at(
    periods: list[Period], boundary: int, options: Mapping[UUID, list[DaySpan]],
) -> set[UUID]:
    """Find deposits booked before the cutoff in its continuous statement history."""
    first = boundary
    deposits: set[UUID] = set()
    for period in sorted(periods, key=lambda item: item.span, reverse=True):
        start, stop = period.span
        if not start <= first <= stop:
            continue
        first = start
        deposits.update(
            entry_id for entry_id, row in period.rows.items()
            if row.amount is not None and row.amount > ZERO
            and (days := options[entry_id]) and days[-1][1] <= boundary
        )
    return deposits


def _bank_boundary(
    source: BankSourceRead,
    periods: list[Period],
    year_start: date,
    boundary: date,
    effective_on: date,
    account_opened_on: date | None,
) -> tuple[Decimal | None, list[BookEvidence], list[NativeSourceAlias]]:
    ordinal = boundary.toordinal()
    options = booking_spans(periods)
    closure = source.opening.account_closure if source.opening is not None else None
    terminal_boundary = closure.closed_on.toordinal() + 1 if closure is not None else None
    coverage_through = min(ordinal, terminal_boundary) if terminal_boundary is not None else ordinal
    after_closure = closure is not None and closure.closed_on < effective_on
    amount: Decimal | None
    if after_closure:
        amount = ZERO
    elif source.opening is not None and source.opening.opening_date == boundary:
        amount = source.opening.balance
    else:
        balances = {
            balance
            for period in periods
            if period.span[0] <= ordinal <= period.span[1]
            if (balance := balance_at(period, ordinal, options)) is not None
        }
        amount = next(iter(balances)) if len(balances) == 1 else None

    remaining = year_start.toordinal()
    if account_opened_on is not None:
        remaining = max(remaining, account_opened_on.toordinal())
    coverage: list[BookEvidence] = []
    earlier_cutoff_proof = False
    for period in sorted(periods, key=lambda item: (item.span, item.statement_id)):
        start, stop = period.span
        if stop < year_start.toordinal() or start > coverage_through:
            continue
        # A statement starting at the cutoff can prove the balance as of that
        # boundary. When earlier coverage already proves it, the statement's
        # later activity belongs to the new year. Keep pure balance evidence.
        if start == coverage_through == ordinal and period.rows and earlier_cutoff_proof:
            continue
        terminal_statement = closure is not None and stop == terminal_boundary and stop <= ordinal
        statement_boundary = stop if terminal_statement else ordinal
        statement_amount = balance_at(period, statement_boundary, options)
        if start < ordinal <= stop and statement_amount is not None and statement_amount == amount:
            earlier_cutoff_proof = True
        coverage.append(
            evidence(
                "bank_coverage",
                period.statement_id,
                source.label,
                closure.closed_on if closure is not None and terminal_statement else effective_on,
                statement_amount,
                period_start=period.coverage_start,
                period_end=period.coverage_end,
                bank_import_id=period.import_id,
                bank_source_id=source.id,
            )
        )
        if start > remaining:
            coverage.append(
                evidence(
                    "bank_coverage",
                    source.id,
                    source.label,
                    effective_on,
                    None,
                    period_start=date.fromordinal(remaining),
                    period_end=date.fromordinal(start - 1),
                    bank_source_id=source.id,
                )
            )
        remaining = max(remaining, stop)
    if remaining < coverage_through:
        coverage.append(
            evidence(
                "bank_coverage",
                source.id,
                source.label,
                effective_on,
                None,
                period_start=date.fromordinal(remaining),
                period_end=date.fromordinal(coverage_through - 1),
                bank_source_id=source.id,
            )
        )
    if closure is not None and terminal_boundary is not None and ordinal >= terminal_boundary:
        coverage.append(evidence(
            "bank_account_closed", source.id, closure.source_reference, closure.closed_on, ZERO,
            bank_source_id=source.id,
        ))
    if after_closure:
        return amount, coverage, []

    account = evidence(
        "bank_account",
        source.id,
        source.label,
        effective_on,
        amount,
        period_start=source.opening.opening_date if source.opening is not None else None,
        period_end=effective_on if amount is not None else None,
        bank_source_id=source.id,
    )
    aliases = [
        NativeSourceAlias(account, entry_id, "assets")
        for entry_id in _bank_deposits_at(periods, ordinal, options)
    ] if amount is not None else []
    return amount, [account, *coverage], aliases


@dataclass(slots=True)
class BookBankFacts:
    sources: list[BankSourceRead]
    accounts: dict[UUID, AccountEvidence]
    boundaries: dict[BookCell, NativeAmount]
    reference_index: BankReferenceIndex
    has_prior_bookkeeping: bool


def actual_account_opening(source: BankSourceRead, periods: list[Period]) -> date | None:
    actual = source.opening.account_opened_on if source.opening is not None else None
    if actual is not None and any(period.coverage_start < actual for period in periods):
        # Preserve older accepted evidence until the dates agree.
        return None
    return actual


def _belongs_to_closed_year(
    source: BankSourceRead, account: AccountEvidence, closing: date, captured: set[UUID],
) -> bool:
    if source.id in captured:
        return True
    if source.opening is None:
        return bool(account.periods)
    actual = actual_account_opening(source, account.periods)
    return actual is None or actual <= closing


async def read_bank(
    session: AsyncSession, year: int, *, source_override: BankSourceRead | None = None,
) -> BookBankFacts:
    sources_by_id = {source.id: source for source in await read_sources(session)}
    if source_override is not None:
        sources_by_id[source_override.id] = source_override
    sources = sorted(sources_by_id.values(), key=lambda item: item.id)
    accounts = await read_accounts(session, set(sources_by_id))
    opening, closing = date(year, 1, 1), date(year, 12, 31)
    close = (await read_active_closes(session, {year})).get(year)
    if close is not None:
        captured = {item.source_id for item in close.snapshot.coverage}
        # A registration still awaiting confirmation belongs in open-year
        # readiness. For a closed year, preserve the captured account scope.
        sources = [
            source for source in sources
            if _belongs_to_closed_year(source, accounts[source.id], closing, captured)
        ]
        accounts = {source.id: accounts[source.id] for source in sources}
    # Confirmed ownership is independent of proof of a cutoff balance.
    owners: defaultdict[BankReferenceKey, set[UUID]] = defaultdict(set)
    imports_by_file_id: dict[str, UUID] = {}
    # Several groups in one file share its import ID. Keep the distinct originals
    # so a reused filename can be resolved against evidence at the cutoff.
    imports_by_filename: defaultdict[str, set[UUID]] = defaultdict(set)
    for source in sources:
        owners["account_uuid", str(source.id)].add(source.id)
        owners["iban", source.iban].add(source.id)
        owners["label", reference_key(source.label)].add(source.id)
    for source_id, account in accounts.items():
        owners["uuid", str(source_id)].add(source_id)
        for entry_id in account.entries:
            owners["uuid", str(entry_id)].add(source_id)
        for period in account.periods:
            owners["uuid", str(period.statement_id)].add(source_id)
            if period.import_id is not None:
                owners["uuid", str(period.import_id)].add(source_id)
                if period.file_id is not None and period.filename is not None:
                    imports_by_file_id[str(period.file_id)] = period.import_id
                    imports_by_filename[reference_key(period.filename)].add(period.import_id)

    previous_start = date(year - 1, 1, 1)
    # Actual account opening affects coverage, independently of when books begin.
    # Earlier confirmed balances and accepted statement coverage establish book history.
    prior_bank = any(
        (source.opening is not None and source.opening.opening_date < opening)
        or any(
            period.coverage_start < opening and period.coverage_end >= previous_start
            for period in accounts[source.id].periods
        )
        for source in sources
    )
    results: dict[BookCell, NativeAmount] = {}
    boundaries: tuple[tuple[BookPosition, date, date], ...] = (
        ("opening", opening, opening),
        ("closing", closing + timedelta(days=1), closing),
    )
    for position, boundary, effective_on in boundaries:
        result = NativeAmount()
        for source in sources:
            periods = accounts[source.id].periods
            actual_opening = actual_account_opening(source, periods)
            if actual_opening is not None and actual_opening > effective_on:
                result.evidence.append(
                    evidence(
                        "bank_account_not_yet_open",
                        source.id,
                        source.label,
                        actual_opening,
                        None,
                        bank_source_id=source.id,
                    )
                )
                continue
            amount, proofs, aliases = _bank_boundary(
                source,
                periods,
                opening,
                boundary,
                effective_on,
                actual_opening,
            )
            result.evidence.extend(proofs)
            result.source_aliases.extend(aliases)
            result.bank_accounts.append(
                BookBankAccountCoverage(
                    source_id=source.id,
                    label=source.label,
                    iban=source.iban,
                    status="verified" if amount is not None else "missing",
                    native_amount=amount,
                )
            )
            if amount is None:
                result.incomplete = True
            else:
                result.amount = (result.amount or ZERO) + max(amount, ZERO)
        if sources and not result.bank_accounts:
            result.amount = ZERO
        results["bank", position] = result
    return BookBankFacts(
        sources, accounts, results,
        BankReferenceIndex(owners, imports_by_file_id, imports_by_filename), prior_bank,
    )


async def read_equipment(
    session: AsyncSession,
    year: int,
    currency: str,
    *,
    recognition_through: date | None = None,
) -> tuple[dict[BookCell, NativeAmount], bool]:
    """Read equipment balances and whether the opening evidences a prior book."""
    opening, closing = date(year, 1, 1), date(year, 12, 31)
    recognized_through = (
        fixed_asset_recognition_cutoff(closing)
        if recognition_through is None else min(closing, recognition_through)
    )
    records = (
        await session.execute(
            select(FixedAsset, Expense.currency, Expense.exchange_rate)
            .join(
                Expense,
                (FixedAsset.acquisition_expense_id == Expense.id)
                & (FixedAsset.company_id == Expense.company_id),
            )
            .where(FixedAsset.acquisition_date <= recognized_through)
            .order_by(FixedAsset.acquisition_date, FixedAsset.id)
        )
    ).tuples()
    positions: dict[BookPosition, tuple[date, NativeAmount]] = {
        "opening": (opening - timedelta(days=1), NativeAmount(ZERO)),
        "closing": (closing, NativeAmount(ZERO)),
    }
    has_carried_opening = False
    for asset, source_currency, rate in records:
        in_service_on = asset.in_service_date
        if in_service_on is None:
            schedule = []
        else:
            schedule = build_monthly_fixed_asset_schedule(
                asset.acquisition_cost,
                asset.residual_value,
                asset.useful_life_years,
                in_service_on,
                Decimal("100"),
            )
        for position, (cutoff, result) in positions.items():
            booked_through = min(cutoff, recognized_through)
            if asset.acquisition_date > booked_through:
                continue
            booked = [row for row in schedule if row.period_end <= booked_through]
            effective_on = opening if position == "opening" else closing
            period_end = cutoff
            if booked_through < cutoff:
                # The supporting date advances with booked activity, as does the evidence.
                period_end = booked[-1].period_end if booked else asset.acquisition_date
                effective_on = period_end
            if _persisted_basis_currency(source_currency, rate) != currency:
                result.incomplete = True
                result.evidence.append(
                    evidence(
                        "history_unavailable",
                        asset.id,
                        asset.name,
                        effective_on,
                        None,
                    )
                )
                continue
            value = asset.acquisition_cost - sum((row.amount for row in booked), ZERO)
            result.amount = (result.amount or ZERO) + value
            proof = evidence(
                "fixed_asset",
                asset.id,
                asset.name,
                effective_on,
                value,
                period_start=asset.acquisition_date,
                period_end=period_end,
            )
            result.evidence.append(proof)
            # The purchase can also substantiate a separate liability to the supplier.
            result.source_aliases.append(
                NativeSourceAlias(proof, asset.acquisition_expense_id, "assets"),
            )
            # An acquisition on the closing day can establish the first opening.
            # An earlier acquisition or use by the cutoff evidences the prior book.
            if position == "opening" and value > ZERO and (
                asset.acquisition_date < cutoff
                or (in_service_on is not None and in_service_on <= booked_through)
            ):
                has_carried_opening = True
    return (
        {("equipment", position): item[1] for position, item in positions.items()},
        has_carried_opening and positions["opening"][1].has_known_nonzero_balance,
    )


async def read_owner_movements(
    session: AsyncSession, year: int,
) -> tuple[dict[BookCell, NativeAmount], list[BankOwnerMovementRead]]:
    movements = await movement_list(session, year)
    groups = {
        "CONTRIBUTION": NativeAmount(movements.contributions),
        "DRAWING": NativeAmount(movements.drawings),
    }
    for movement in movements.items:
        group = groups[movement.direction]
        proof = evidence(
            "owner_movement",
            movement.id,
            movement.evidence or movement.explanation,
            movement.movement_date,
            movement.amount,
            bank_entry_id=movement.bank_entry_id if movement.origin == "BANK" else None,
        )
        group.evidence.append(proof)
        if movement.origin == "MANUAL" and movement.bank_entry_id is not None:
            group.source_aliases.append(
                NativeSourceAlias(proof, movement.bank_entry_id, "owner_movements"),
            )
    return {
        ("owner_contributions", "period"): groups["CONTRIBUTION"],
        ("owner_drawings", "period"): groups["DRAWING"],
    }, movements.items

def project_owner_contributions(base: BookAmount, funding: PrivateFundingPreview) -> BookAmount:
    """Add verified noncash funding after recognizing the original supplement."""
    if not funding.items:
        return base
    pending = funding.purchases.unresolved_sources or funding.mileage.unresolved_sources
    net = funding.purchases.net + funding.mileage.net
    applicable = bool(pending or net or any(item.covered_amount for item in funding.items))
    native = (
        money(base.native_amount + net)
        if base.native_amount is not None and not pending else base.native_amount
    )
    status: BookAmountStatus
    if pending or base.amount is None or (applicable and base.status == "not_applicable"):
        amount, status = None, "unknown"
    elif net:
        amount = money(base.amount + net)
        status = "calculated" if amount else "confirmed_zero"
    else:
        amount, status = base.amount, base.status
    proofs = [
        evidence(
            "private_mileage_funding" if item.source.trip_id is not None
            else "private_purchase_funding",
            item.source.trip_id or item.source.expense_id,
            item.source.reference,
            item.source.date,
            item.net_amount if all(pair.state == "resolved" for pair in item.overlaps) else None,
        )
        for item in funding.items
    ]
    return base.model_copy(update={
        "native_amount": native,
        "amount": amount,
        "status": status,
        "supplement_status": (
            "needs_review" if applicable and base.status == "not_applicable"
            else base.supplement_status
        ),
        "explanation_key": f"incomeTax.balance.status.{status}",
        "evidence": [*base.evidence, *proofs],
        "can_mark_not_applicable": base.can_mark_not_applicable and not applicable,
    })
