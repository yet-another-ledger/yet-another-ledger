"""Live, RLS-scoped evidence for private funding review."""

from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from hashlib import sha256
from uuid import UUID

from sqlalchemy import UUID as SqlUUID
from sqlalchemy import Select, and_, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from jai.models._enums import ExpenseKind, MileageTripOwnership, PaidBy
from jai.models.bank_links import BankBusinessLinkRevision
from jai.models.bank_owner import BankClassificationRevision, BankOwnerMovementRevision
from jai.models.bank_posting import BankPostedEntry
from jai.models.book_year import BookSupplementDecisionRecord, BookYear
from jai.models.expense import Expense
from jai.models.fixed_asset import FixedAsset
from jai.models.mileage import MileageTrip
from jai.schemas.bank_links import BankBusinessLinkRead
from jai.schemas.bank_owner import BankOwnerMovementRead
from jai.schemas.income_tax import BookAmount
from jai.schemas.private_funding import FundingSource, FundingTarget
from jai.services.bank_evidence_text import display_text
from jai.services.bank_link_candidates import _invoice_number_spans
from jai.services.bank_owner_history import _current_classification, entry_facts
from jai.services.bank_posting_evidence import meaningful_reference
from jai.services.bank_review_evidence import raw_evidence_fields
from jai.services.reporting import book_balance
from jai.services.reporting.book_balance_sources import ZERO, reference_key
from jai.services.reporting.book_close_snapshot import read_frozen_worksheet_on_snapshot
from jai.services.reporting.pl import _persisted_basis_currency


def digest(*values: object) -> str:
    # Each part has an unambiguous Python representation. Callers sort data
    # read from unordered SQL and sets before it becomes part of a basis.
    return sha256(repr(values).encode()).hexdigest()


def _reopen_count(book: BookYear | None) -> int:
    if book is None:
        return 0
    # Each close creates one version. Every version but the active close
    # has been reopened, so capturing a close leaves this count unchanged.
    return book.close_version_counter - int(book.active_close_version is not None)


def _last_material_versions(
    revisions: Iterable[tuple[UUID, int, *tuple[object, ...]]],
    *, initial_facts: tuple[object, ...] | None = None,
) -> dict[UUID, int]:
    """Track changes between successive revisions in object and version order."""
    versions = {}
    previous_id = None
    previous_facts = initial_facts
    for object_id, version, *values in revisions:
        if object_id != previous_id:
            previous_id = object_id
            previous_facts = initial_facts
        facts = tuple(values)
        if facts != previous_facts:
            versions[object_id] = version
            previous_facts = facts
    return versions


@dataclass(slots=True)
class Evidence:
    target: FundingTarget
    references: set[str]
    covered_purchase_ids: set[UUID] = field(default_factory=set)
    classification: str | None = None
    recognizes_amount: bool = True
    currency: str | None = "EUR"
    years: set[int] = field(default_factory=set)


def shared_reference(source: FundingSource, target: Evidence) -> bool:
    identifiers = [str(source.expense_id)]
    if source.trip_id is not None:
        identifiers.append(str(source.trip_id))
    if source.asset_id is not None:
        identifiers.append(str(source.asset_id))
    if source.reference is not None and meaningful_reference(source.reference):
        identifiers.append(reference_key(source.reference))
    if str(target.target.id) == source.reference:
        return True
    references = [reference_key(ref) for ref in target.references if ref.strip()]
    return any(
        any(_invoice_number_spans(ref, identifier))
        for ref in references for identifier in identifiers
    )


def _tenant_expenses() -> Select[tuple[Expense]]:
    # Expense predates RLS. Use the same transaction-local boundary as the
    # protected source tables, including the default-deny case.
    company = cast(func.nullif(func.current_setting("jai.company_id", True), ""), SqlUUID)
    return select(Expense).where(Expense.company_id == company)


async def expense_exists(session: AsyncSession, expense_id: UUID) -> bool:
    return await session.scalar(
        _tenant_expenses().with_only_columns(Expense.id).where(Expense.id == expense_id),
    ) is not None


async def private_expenses(
    session: AsyncSession, years: dict[int, BookYear], company_currency: str,
    *, currency_overrides: dict[int, str],
) -> list[FundingSource]:
    rows = (await session.execute(
        _tenant_expenses().add_columns(FixedAsset, MileageTrip)
        .outerjoin(FixedAsset, and_(
            FixedAsset.company_id == Expense.company_id,
            FixedAsset.acquisition_expense_id == Expense.id,
        ))
        .outerjoin(MileageTrip, and_(
            MileageTrip.company_id == Expense.company_id,
            MileageTrip.expense_id == Expense.id,
            MileageTrip.ownership == MileageTripOwnership.PRIVATE,
        ))
        .where(
            Expense.is_draft.is_(False), Expense.paid_by == PaidBy.PRIVATE,
            (
                (Expense.kind == ExpenseKind.PURCHASE)
                & (Expense.include_in_pl.is_(True) | FixedAsset.id.is_not(None))
            ) | (
                (Expense.kind == ExpenseKind.MILEAGE)
                & Expense.include_in_pl.is_(True) & MileageTrip.id.is_not(None)
            ),
        ).order_by(Expense.id)
    )).tuples()
    sources = []
    for expense, asset, trip in rows:
        day = trip.trip_date if trip is not None else expense.expense_date
        gross = Decimal(str(expense.base_gross_amount))
        posted = Decimal(str(trip.calculated_amount)) if trip is not None else gross
        currency = _persisted_basis_currency(expense.currency, expense.exchange_rate)
        book = years.get(day.year)
        book_currency = currency_overrides.get(
            day.year, (book.currency if book else None) or company_currency,
        )
        sources.append(FundingSource(
            expense_id=expense.id, date=day, trip_id=trip.id if trip else None,
            asset_id=asset.id if asset else None, recurring_expense_id=expense.recurring_expense_id,
            reference=display_text(expense.reference),
            original_gross=Decimal(str(expense.gross_amount)), currency=expense.currency,
            exchange_rate=Decimal(str(expense.exchange_rate)), base_currency=currency,
            locked_base_gross=gross,
            amount=posted if currency == book_currency and posted >= ZERO else None,
            version=digest(
                expense.updated_at, expense.expense_date, gross, expense.exchange_rate,
                expense.currency, expense.paid_by, expense.include_in_pl, expense.reference,
                expense.business_percentage, expense.recurring_expense_id,
                (asset.id, asset.version) if asset else None,
                (trip.id, trip.updated_at, trip.trip_date, trip.calculated_amount)
                if trip else None,
                book_currency, _reopen_count(book),
            ),
        ))
    return sorted(sources, key=lambda source: (source.date, source.expense_id))


async def bank_evidence(
    session: AsyncSession, movements: list[BankOwnerMovementRead], years: dict[int, BookYear],
) -> dict[UUID, Evidence]:
    link = BankBusinessLinkRevision
    current_links = (await session.scalars(
        select(link).distinct(link.entry_id).order_by(link.entry_id, link.version.desc())
    )).all()
    links = {row.entry_id: row.version for row in current_links}
    purchases: dict[UUID, set[UUID]] = defaultdict(set)
    for row in current_links:
        if row.action == "CONFIRM":
            purchases[row.entry_id].update(
                part.target.id for part in BankBusinessLinkRead.model_validate(row.link).targets
                if part.target.kind == "PURCHASE"
            )
    active = _current_classification()
    linked_movements = {item.bank_entry_id for item in movements if item.bank_entry_id is not None}
    bank = BankPostedEntry
    rows = (await session.execute(
        select(bank, active).outerjoin(active, and_(
            active.company_id == bank.company_id, active.entry_id == bank.id,
        )).where(
            bank.id.in_(linked_movements | purchases.keys())
            | (active.classification == "PRIVATE_REIMBURSEMENT"),
        ).order_by(bank.id)
    )).tuples().all()
    if not rows:
        return {}
    revision = BankClassificationRevision
    classification_history = (await session.execute(
        select(
            revision.entry_id, revision.version, revision.classification,
            revision.recognized_date, revision.manual_movement_id, revision.counterpart_entry_id,
            revision.reimbursement_entry_id, revision.reimbursement_version,
        )
        .where(revision.entry_id.in_({entry.id for entry, _ in rows}))
        .order_by(revision.entry_id, revision.version)
    )).tuples()
    versions = _last_material_versions(
        classification_history, initial_facts=("UNCLASSIFIED", None, None, None, None, None),
    )
    facts = await entry_facts(session, [row for row, _ in rows])
    result = {}
    for entry, classification in rows:
        fact = facts[entry.id]
        day = fact.entry.booking_date
        touched_years = fact.effective_years()
        if classification is not None and classification.recognized_date is not None:
            touched_years.add(classification.recognized_date.year)
        # All originals participate in overlap detection. Appending evidence for
        # the same posted facts does not revise an existing overlap.
        references = {
            field.value for item in fact.evidence.observations
            for field in raw_evidence_fields(item, item.original.camt if item.original else None)
            if field.kind in {"reference", "description", "remittance"}
        } | {str(entry.id)}
        result[entry.id] = Evidence(
            target=FundingTarget(
                id=entry.id, kind="BANK_PAYMENT", year=day.year if day else None,
                date=day, bank_entry_id=entry.id, amount=abs(entry.amount),
                reference=display_text(fact.entry.description),
                version=digest(
                    day, entry.amount, sorted(fact.booking_days),
                    links.get(entry.id, 0) if purchases.get(entry.id) else 0,
                    versions.get(entry.id, 0),
                    sorted((year, _reopen_count(years.get(year))) for year in touched_years),
                ),
            ),
            references=references,
            covered_purchase_ids=purchases.get(entry.id, set()),
            classification=classification.classification if classification is not None else None,
            recognizes_amount=False, years=touched_years,
        )
    return result


async def movement_evidence(
    session: AsyncSession,
    movements: list[BankOwnerMovementRead], bank: dict[UUID, Evidence], years: dict[int, BookYear],
) -> list[Evidence]:
    contributions = [item for item in movements if item.direction == "CONTRIBUTION"]
    manual_ids = {item.id for item in contributions if item.origin == "MANUAL"}
    versions = {}
    if manual_ids:
        revision = BankOwnerMovementRevision
        movement_history = (await session.execute(
            select(
                revision.movement_id, revision.version, revision.movement_date, revision.direction,
                revision.amount, revision.is_void, revision.bank_entry_id, revision.bank_effect,
            )
            .where(revision.movement_id.in_(manual_ids))
            .order_by(revision.movement_id, revision.version)
        )).tuples()
        versions = _last_material_versions(movement_history)

    result = []
    for movement in contributions:
        related = bank.get(movement.bank_entry_id) if movement.bank_entry_id is not None else None
        year = movement.movement_date.year
        book = years.get(year)
        references = {str(movement.id), movement.explanation}
        if movement.evidence:
            references.add(movement.evidence)
        if related is not None:
            references.update(related.references)
        result.append(Evidence(
            target=FundingTarget(
                id=movement.id, kind=movement.origin, year=year, date=movement.movement_date,
                amount=movement.amount, bank_entry_id=movement.bank_entry_id,
                reference=display_text(
                    movement.evidence or (related.target.reference if related else None)
                    or movement.explanation
                ),
                version=digest(
                    # Explanation and evidence can change without revising the movement's
                    # economic facts. They still participate in the pair's overlap check.
                    versions[movement.id] if movement.origin == "MANUAL" else None,
                    movement.origin, movement.status, movement.movement_date, movement.direction,
                    movement.amount, movement.bank_entry_id, movement.bank_effect,
                    related.target.version if related else None,
                    _reopen_count(book),
                ),
            ),
            references=references, years={year} | (related.years if related else set()),
            covered_purchase_ids=related.covered_purchase_ids if related else set(),
        ))
    return result


type OwnerSupplementCellReader = Callable[
    [AsyncSession, UUID, int], Awaitable[tuple[str, BookAmount]],
]


async def read_m21_owner_cell(
    session: AsyncSession, company_id: UUID, year: int,
) -> tuple[str, BookAmount]:
    """Resolve whether the original M21 ledger actually recognizes the supplement."""
    from jai.services.reporting.book_close import read_prior_close_basis

    worksheet = await book_balance.project_annual_worksheet_on_snapshot(
        session, book_balance.identify_book_year(company_id, year),
        read_prior_close_basis, include_private_funding=False,
    )
    cell = next(item.period for item in worksheet.balance_sheet.rows
                if item.id == "owner_contributions")
    assert cell is not None
    return worksheet.balance_sheet.currency, cell


async def _read_frozen_owner_cell(session: AsyncSession, book: BookYear) -> tuple[str, BookAmount]:
    assert book.active_close_version is not None
    identity = book_balance.identify_book_year(book.company_id, book.year)
    _, worksheet = await read_frozen_worksheet_on_snapshot(
        session, identity, book.active_close_version,
    )
    balance = worksheet.balance_sheet
    cell = next(item.period for item in balance.rows if item.id == "owner_contributions")
    assert cell is not None
    return balance.currency, cell


async def supplement_evidence(
    session: AsyncSession, sources: list[FundingSource],
    company_id: UUID, read_owner_cell: OwnerSupplementCellReader,
    override: tuple[BookYear, BookSupplementDecisionRecord | None] | None = None,
) -> list[Evidence]:
    decision = BookSupplementDecisionRecord
    rows = list((await session.execute(
        select(BookYear, decision)
        .join(decision, and_(
            decision.company_id == BookYear.company_id, decision.book_year_id == BookYear.id,
        ))
        .where(decision.row_id == "owner_contributions", decision.position == "period")
        .distinct(BookYear.year)
        .order_by(BookYear.year, decision.version.desc())
    )).tuples())
    if override is not None:
        book, row = override
        rows = [pair for pair in rows if pair[0].year != book.year]
        if row is not None:
            rows.append((book, row))
    result = []
    for book, row in rows:
        if row.kind != "amount" or row.amount is None or row.amount <= ZERO:
            continue
        assert row.source_reference is not None
        target = FundingTarget(
            id=book.id, kind="SUPPLEMENT", year=book.year, date=None,
            amount=row.amount, bank_entry_id=None, reference=display_text(row.source_reference),
            version=digest(row.version, row.source_reference, row.amount, row.mode,
                           _reopen_count(book)),
        )
        evidence = Evidence(
            target=target, references={row.source_reference}, recognizes_amount=False,
            currency=book.currency, years={book.year},
        )
        matches = [source for source in sources if shared_reference(source, evidence)]
        if (
            len(matches) == 1 and matches[0].amount is not None and row.amount <= matches[0].amount
            and row.mode == "additional"
        ):
            if book.active_close_version is None:
                currency, cell = await read_owner_cell(session, company_id, book.year)
            else:
                currency, cell = await _read_frozen_owner_cell(session, book)
            evidence.recognizes_amount = (
                cell.supplement_status == "applied" and cell.supplemental_amount == row.amount
            )
            evidence.currency = currency
        target.version = digest(target.version, evidence.currency, evidence.recognizes_amount)
        result.append(evidence)
    return result
