"""Read immutable bank postings with their original reviewed statement snapshots."""

from decimal import Decimal
from uuid import UUID

from pydantic import TypeAdapter
from sqlalchemy import and_, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from jai.models.bank_import import BankImport, BankImportFile, BankImportStatementRevision
from jai.models.bank_posting import (
    BankEntryIdentity,
    BankImportConfirmation,
    BankPostedEntry,
    BankPostedObservation,
    BankPostedStatement,
)
from jai.schemas.bank import BankEntryRead
from jai.schemas.bank_import import BankStatementFormat, BankStatementGroupRead
from jai.services.bank_posting_chain import Period
from jai.services.bank_posting_evidence import (
    Candidate,
    Identity,
    OriginalBankFile,
    observation,
    source_candidate,
)
from jai.services.bank_posting_match import AccountEvidence, ExistingEntry, with_neighbor_evidence
from jai.services.money import quantize_to_minor_unit

_FORMAT: TypeAdapter[BankStatementFormat] = TypeAdapter(BankStatementFormat)
_IDENTITY: TypeAdapter[Identity] = TypeAdapter(Identity)


async def read_accounts(
    session: AsyncSession,
    source_ids: set[UUID],
) -> dict[UUID, AccountEvidence]:
    accounts = {source_id: AccountEvidence() for source_id in source_ids}
    if not accounts:
        return accounts
    original_snapshot = aliased(BankImportStatementRevision)
    first_version = (
        select(func.min(BankImportStatementRevision.version))
        .where(
            BankImportStatementRevision.company_id == BankPostedStatement.company_id,
            BankImportStatementRevision.import_id == BankPostedStatement.import_id,
            BankImportStatementRevision.statement_id == BankPostedStatement.statement_id,
        )
        .correlate(BankPostedStatement)
        .scalar_subquery()
    )
    posted_groups = (
        (
            await session.execute(
                select(
                    BankPostedStatement, BankImportStatementRevision, BankImportFile,
                    original_snapshot, BankImport.sha256,
                )
                .join(
                    BankImportStatementRevision,
                    and_(
                        BankImportStatementRevision.company_id == BankPostedStatement.company_id,
                        BankImportStatementRevision.import_id == BankPostedStatement.import_id,
                        BankImportStatementRevision.version == BankPostedStatement.review_version,
                        BankImportStatementRevision.statement_id
                        == BankPostedStatement.statement_id,
                    ),
                )
                .join(
                    original_snapshot,
                    and_(
                        original_snapshot.company_id == BankPostedStatement.company_id,
                        original_snapshot.import_id == BankPostedStatement.import_id,
                        original_snapshot.statement_id == BankPostedStatement.statement_id,
                        original_snapshot.version == first_version,
                    ),
                )
                .join(
                    BankImportFile,
                    and_(
                        BankImportFile.company_id == BankPostedStatement.company_id,
                        BankImportFile.import_id == BankPostedStatement.import_id,
                    ),
                )
                .join(
                    BankImport,
                    and_(
                        BankImport.company_id == BankImportFile.company_id,
                        BankImport.id == BankImportFile.import_id,
                    ),
                )
                .join(
                    BankImportConfirmation,
                    and_(
                        BankImportConfirmation.company_id == BankPostedStatement.company_id,
                        BankImportConfirmation.import_id == BankPostedStatement.import_id,
                    ),
                )
                .where(BankPostedStatement.source_id.in_(source_ids))
                .order_by(
                    BankImportConfirmation.confirmed_at,
                    BankPostedStatement.import_id,
                    BankImportStatementRevision.position,
                )
            )
        )
        .tuples()
        .all()
    )
    if not posted_groups:
        return accounts

    # Only fetch the observations from the already-read immutable groups. A
    # concurrent append between these SELECTs cannot mix their generations.
    group_keys = [(group.import_id, group.statement_id) for group, *_ in posted_groups]
    links = (
        (
            await session.execute(
                select(BankPostedObservation, BankPostedEntry.amount)
                .join(
                    BankPostedEntry,
                    and_(
                        BankPostedEntry.company_id == BankPostedObservation.company_id,
                        BankPostedEntry.source_id == BankPostedObservation.source_id,
                        BankPostedEntry.id == BankPostedObservation.entry_id,
                    ),
                )
                .where(
                    tuple_(
                        BankPostedObservation.import_id,
                        BankPostedObservation.statement_id,
                    ).in_(group_keys)
                )
            )
        )
        .tuples()
        .all()
    )
    grouped: dict[tuple[UUID, UUID], dict[UUID, tuple[BankPostedObservation, Decimal]]] = {
        key: {} for key in group_keys
    }
    for link, amount in links:
        grouped[link.import_id, link.statement_id][link.candidate_id] = link, amount

    for group, snapshot, file, initial_snapshot, sha256 in posted_groups:
        statement = _statement(snapshot)
        initial = statement if snapshot.version == initial_snapshot.version else (
            _statement(initial_snapshot)
        )
        originals = {original.id: original for original in initial.candidates}
        rows = {}
        format_name = _FORMAT.validate_python(file.format)
        original_file = OriginalBankFile(file.storage_key, file.size_bytes, sha256)
        group_links = grouped[group.import_id, group.statement_id]
        for reviewed in statement.candidates:
            link, amount = group_links[reviewed.id]
            row = observation(
                group.import_id,
                group.review_version,
                group.statement_id,
                file.filename,
                format_name,
                reviewed,
            )
            rows[link.entry_id] = Candidate(
                observation=row.model_copy(update={"amount": quantize_to_minor_unit(amount)}),
                identities=frozenset(),
                reversal=link.reversal,
                original=source_candidate(statement, reviewed, originals.get(reviewed.id)),
                establishes_entry=link.action in {"CREATE", "KEEP_BOTH"},
                original_file=original_file,
            )
        rows = dict(zip(rows, with_neighbor_evidence(list(rows.values())), strict=True))
        period = Period(
            statement_id=group.statement_id,
            source_id=group.source_id,
            coverage_start=group.coverage_start,
            coverage_end=group.coverage_end,
            opening=quantize_to_minor_unit(group.opening_balance),
            closing=quantize_to_minor_unit(group.closing_balance),
            rows={key: candidate.observation for key, candidate in rows.items()},
            import_id=group.import_id,
            file_id=file.id,
            filename=file.filename,
            review_version=group.review_version,
        )
        accounts[group.source_id].add(period, rows)

    # The stored aliases preserve the bank identities selected from the
    # original before posting, including older snapshots and explicit links.
    aliases = await session.scalars(
        select(BankEntryIdentity).where(BankEntryIdentity.source_id.in_(source_ids))
    )
    for alias in aliases:
        account = accounts[alias.source_id]
        if alias.entry_id in account.entries:
            key = _IDENTITY.validate_python((alias.kind, alias.value, alias.reversal))
            account.entries[alias.entry_id].identities.add(key)
            account.by_identity[key] = alias.entry_id
    return accounts


def _statement(snapshot: BankImportStatementRevision) -> BankStatementGroupRead:
    return BankStatementGroupRead.model_validate(
        {**snapshot.observations, "id": snapshot.statement_id, "source_id": snapshot.source_id}
    )


def entry_read(source_id: UUID, entry_id: UUID, entry: ExistingEntry) -> BankEntryRead:
    observations = sorted(entry.observations, key=lambda row: not row.establishes_entry)
    first, *rest = [row.observation for row in observations]
    # Keep the establishing description, including a reviewed blank. Later
    # evidence can fill unknown dates after their meanings agree under posting.
    for later in rest:
        first = first.model_copy(
            update={
                "booking_date": first.booking_date or later.booking_date,
                "value_date": first.value_date or later.value_date,
                "transaction_date": first.transaction_date or later.transaction_date,
            }
        )
    assert first.amount is not None
    return BankEntryRead(
        id=entry_id,
        source_id=source_id,
        amount=quantize_to_minor_unit(first.amount),
        booking_date=first.booking_date,
        value_date=first.value_date,
        transaction_date=first.transaction_date,
        description=first.description,
        evidence_count=len(entry.observations),
    )
