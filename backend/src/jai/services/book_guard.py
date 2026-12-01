"""Serialize company book writes and resolve a versioned closed-year conflict."""

from collections.abc import Collection
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from jai.db import set_rls_company
from jai.models.book_year import BookCloseVersionRecord, BookYear
from jai.schemas.book_guard import BookYearReopenResolution, ClosedBookYearConflictDetail

_COMPANY_WRITE_LOCK = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))")


class BookYearWriteConflict(Exception):
    def __init__(self, detail: ClosedBookYearConflictDetail) -> None:
        self.detail = detail
        super().__init__(detail.code)


def current_time() -> datetime:
    return datetime.now(UTC)


async def begin_write(session: AsyncSession, company_id: UUID) -> None:
    """Take the same exclusive transaction lock before any book or resource locks.

    The lock's SELECT may start before another owner commits while we wait.
    READ COMMITTED gives subsequent statements a fresh snapshot after that wait,
    also when the first writer created the year row. Read-only projections can
    still use REPEATABLE READ on a separate transaction.
    """
    isolation = await session.scalar(text("SHOW transaction_isolation"))
    if isolation != "read committed":
        raise RuntimeError("Company book writes require a READ COMMITTED transaction.")
    await session.execute(_COMPANY_WRITE_LOCK, {"key": f"book-write:{company_id}"})
    await set_rls_company(session, company_id)


async def closed_years(session: AsyncSession) -> dict[int, int]:
    """Read the current close version per year under the tenant context."""
    rows = (await session.execute(select(BookYear.year, BookYear.active_close_version).where(
        BookYear.active_close_version.is_not(None),
    ))).tuples()
    return {year: version for year, version in rows if version is not None}


def conflict(
    closed: dict[int, int], affected_years: Collection[int],
) -> ClosedBookYearConflictDetail | None:
    affected = sorted(closed.keys() & affected_years)
    if not affected:
        return None
    return ClosedBookYearConflictDetail(
        code="BOOK_YEAR_CLOSED", affected_years=affected,
        resolution=BookYearReopenResolution(kind="reopen_book_year", year=max(closed)),
    )


def require_open(closed: dict[int, int], affected_years: Collection[int]) -> None:
    if detail := conflict(closed, affected_years):
        raise BookYearWriteConflict(detail)


async def guard_years(
    session: AsyncSession, *affected_years: int, new_history_year: int | None = None,
    new_predecessor_year: int | None = None,
) -> None:
    closed = await closed_years(session)
    affected = set(affected_years)
    new_opening_inputs = []
    if new_history_year is not None and any(year > new_history_year for year in closed):
        new_opening_inputs.append(BookYear.year > new_history_year)
    if new_predecessor_year is not None and new_predecessor_year + 1 in closed:
        new_opening_inputs.append(BookYear.year == new_predecessor_year + 1)
    if new_opening_inputs:
        # A first-year close relied on there being no prior books. A newly
        # recognized earlier fact changes that opening conclusion.
        close = BookCloseVersionRecord
        opening_kind = close.payload["worksheet"]["balance_sheet"]["opening_basis"]["kind"]
        first_years = await session.scalars(
            select(BookYear.year)
            .join(close, (close.company_id == BookYear.company_id)
                  & (close.book_year_id == BookYear.id)
                  & (close.version == BookYear.active_close_version))
            .where(or_(*new_opening_inputs), opening_kind.astext == "documented"),
        )
        affected.update(first_years)
    require_open(closed, affected)
