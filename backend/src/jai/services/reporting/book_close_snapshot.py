"""Shared access to an immutable book close on the caller's accounting snapshot."""

from collections.abc import Collection, Iterator
from dataclasses import dataclass
from typing import cast
from uuid import UUID, uuid4

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from jai.models.bank_owner import BankClassificationRevision, BankClassificationVat
from jai.models.book_year import (
    BookCloseEvidenceRecord,
    BookCloseVatEvidenceRecord,
    BookCloseVersionRecord,
    BookYear,
)
from jai.schemas.bank import BankEntryRead
from jai.schemas.book_year import (
    BookCloseBankCoverage,
    BookCloseEvidence,
    BookCloseSubsequentEvidence,
    BookCloseSubsequentVatEvidence,
    BookCloseVersionSummary,
)
from jai.schemas.income_tax import (
    AnnualIncomeTaxWorksheet,
    BookYearIdentity,
    IncomeTaxAvailability,
    IncomeTaxEdition,
)
from jai.schemas.vat_balance import VatBalanceSavedBasis
from jai.services.bank_evidence_text import display_text


class BookCloseNotFound(LookupError):
    """No close version exists for the selected company and year."""

    def __init__(self, version: int) -> None:
        self.version = version
        super().__init__(f"Book close version {version} was not found.")


class FrozenBooks(BaseModel):
    worksheet: AnnualIncomeTaxWorksheet
    coverage: list[BookCloseBankCoverage]
    at_close_evidence: BookCloseEvidence
    receipt_expense_ids: list[UUID] | None = None
    vat_basis: VatBalanceSavedBasis | None = None


async def read_version_record(
    session: AsyncSession, identity: BookYearIdentity, version: int,
) -> BookCloseVersionRecord:
    record = await session.scalar(select(BookCloseVersionRecord).where(
        BookCloseVersionRecord.book_year_id == identity.id,
        BookCloseVersionRecord.version == version,
    ))
    if record is None:
        raise BookCloseNotFound(version)
    return record


def version_summary(year: int, record: BookCloseVersionRecord) -> BookCloseVersionSummary:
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


async def read_frozen_worksheet_on_snapshot(
    session: AsyncSession, identity: BookYearIdentity, version: int,
) -> tuple[BookCloseVersionSummary, AnnualIncomeTaxWorksheet]:
    """Read the accounting worksheet on an exact immutable close basis."""
    record = await read_version_record(session, identity, version)
    snapshot = FrozenBooks.model_validate(record.payload)
    return version_summary(identity.year, record), snapshot.worksheet


@dataclass(frozen=True)
class ActiveBookClose:
    identity: BookYearIdentity
    version: int
    snapshot: FrozenBooks


async def read_active_closes(
    session: AsyncSession, years: Collection[int],
) -> dict[int, ActiveBookClose]:
    if not years:
        return {}
    rows = (await session.execute(
        select(BookYear.year, BookCloseVersionRecord)
        .join(BookYear, (BookYear.company_id == BookCloseVersionRecord.company_id)
              & (BookYear.id == BookCloseVersionRecord.book_year_id)
              & (BookYear.active_close_version == BookCloseVersionRecord.version))
        .where(BookYear.year.in_(years)),
    )).tuples()
    return {
        year: ActiveBookClose(
            BookYearIdentity(id=record.book_year_id, company_id=record.company_id, year=year),
            record.version, FrozenBooks.model_validate(record.payload),
        )
        for year, record in rows
    }


def _captured_bank_originals(snapshot: FrozenBooks) -> Iterator[UUID | None]:
    for account in snapshot.coverage:
        yield from (period.import_id for period in account.periods)
        for boundary in (account.opening, account.closing):
            yield from (proof.bank_import_id for proof in boundary.evidence)
    for row in snapshot.at_close_evidence.book_rows:
        yield from (proof.bank_import_id for proof in row.evidence)
    for entry in snapshot.at_close_evidence.bank_entries:
        yield from (observation.reviewed.import_id for observation in entry.observations)


async def append_close_evidence_on_snapshot(
    session: AsyncSession,
    identity: BookYearIdentity,
    version: int,
    evidence: BookCloseSubsequentEvidence,
) -> None:
    record = await read_version_record(session, identity, version)
    snapshot = FrozenBooks.model_validate(record.payload)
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


async def append_closed_vat_evidence(
    session: AsyncSession, entry: BankEntryRead, revision: int,
) -> None:
    if entry.booking_date is None:
        return
    year = entry.booking_date.year
    close = (await read_active_closes(session, {year})).get(year)
    if close is None or not any(
        captured.entry_id == entry.id
        and captured.classification_version is not None
        and captured.classification_version < revision
        for captured in close.snapshot.at_close_evidence.bank_entries
    ):
        return
    await session.flush()
    session.add(BookCloseVatEvidenceRecord(
        company_id=close.identity.company_id, book_year_id=close.identity.id,
        version=close.version, id=uuid4(), entry_id=entry.id, classification_version=revision,
    ))


async def read_closed_vat_evidence(
    session: AsyncSession, identity: BookYearIdentity, version: int,
) -> list[BookCloseSubsequentVatEvidence]:
    evidence = BookCloseVatEvidenceRecord
    revision = BankClassificationRevision
    vat = BankClassificationVat
    rows = (await session.execute(
        select(evidence, revision, vat.reference)
        .join(revision, (revision.company_id == evidence.company_id)
              & (revision.entry_id == evidence.entry_id)
              & (revision.version == evidence.classification_version))
        .join(vat, (vat.company_id == revision.company_id)
              & (vat.entry_id == revision.entry_id) & (vat.version == revision.version))
        .where(evidence.book_year_id == identity.id, evidence.version == version),
    )).tuples()
    return [
        BookCloseSubsequentVatEvidence(
            id=row.id, kind="vat_classification", entry_id=row.entry_id,
            classification_version=row.classification_version,
            actor_id=event.actor_id, added_at=event.changed_at,
            reason=display_text(event.reason), reference=display_text(reference),
        )
        for row, event, reference in rows
    ]
