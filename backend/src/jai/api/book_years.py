"""Owner-only pre-close and book history reads."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from jai.api.reports import IncomeTaxVersion, IncomeTaxYear, _income_tax_actor
from jai.db import get_session
from jai.schemas.book_year import (
    BookCloseVersionDetail,
    BookCloseVersionError,
    BookCloseVersionErrorDetail,
    BookCloseVersionHistory,
    BookYearPreview,
)
from jai.services.reporting import book_close

router = APIRouter(prefix="/api/v1/book-years", tags=["book-years"])
Actor = Annotated[tuple[UUID, UUID], Depends(_income_tax_actor)]
Session = Annotated[AsyncSession, Depends(get_session)]


def book_close_clock() -> datetime:
    return book_close.current_close_time()


@router.get("/{year}/preview")
async def get_book_year_preview(
    year: IncomeTaxYear,
    actor: Actor,
    session: Session,
    now: Annotated[datetime, Depends(book_close_clock)],
) -> BookYearPreview:
    """Check readiness on the current book facts without writing or posting."""
    return await book_close.read_preview(session, actor[0], year, now=now)


@router.get("/{year}/versions")
async def get_book_close_versions(
    year: IncomeTaxYear, actor: Actor, session: Session,
) -> BookCloseVersionHistory:
    """Read immutable book close versions for the requested year, newest first."""
    return await book_close.read_version_history(session, actor[0], year)


@router.get("/{year}/versions/{version}", responses={404: {"model": BookCloseVersionError}})
async def get_book_close_version(
    year: IncomeTaxYear, version: IncomeTaxVersion, actor: Actor, session: Session,
) -> BookCloseVersionDetail:
    """Read frozen book figures, rule edition and evidence for a close version."""
    try:
        return await book_close.read_version_detail(session, actor[0], year, version)
    except book_close.BookCloseNotFound as exc:
        detail = BookCloseVersionErrorDetail(
            code="book_close_version_not_found", year=year, version=version,
        )
        raise HTTPException(404, detail=detail.model_dump(mode="json")) from exc
