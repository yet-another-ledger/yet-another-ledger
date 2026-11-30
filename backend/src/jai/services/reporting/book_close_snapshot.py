"""Shared access to an immutable book close on the caller's accounting snapshot."""

from typing import cast

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from jai.models.book_year import BookCloseVersionRecord
from jai.schemas.book_year import BookCloseBankCoverage, BookCloseEvidence, BookCloseVersionSummary
from jai.schemas.income_tax import (
    AnnualIncomeTaxWorksheet,
    BookYearIdentity,
    IncomeTaxAvailability,
    IncomeTaxEdition,
)


class BookCloseNotFound(LookupError):
    """No close version exists for the selected company and year."""


class FrozenBooks(BaseModel):
    worksheet: AnnualIncomeTaxWorksheet
    coverage: list[BookCloseBankCoverage]
    at_close_evidence: BookCloseEvidence


async def read_version_record(
    session: AsyncSession, identity: BookYearIdentity, version: int,
) -> BookCloseVersionRecord:
    record = await session.scalar(select(BookCloseVersionRecord).where(
        BookCloseVersionRecord.book_year_id == identity.id,
        BookCloseVersionRecord.version == version,
    ))
    if record is None:
        raise BookCloseNotFound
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
