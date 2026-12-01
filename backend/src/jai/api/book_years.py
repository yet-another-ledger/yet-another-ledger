"""Owner-only pre-close and book history reads."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession

from jai.api.reports import IncomeTaxVersion, IncomeTaxYear, _income_tax_actor
from jai.db import get_session
from jai.schemas.book_year import (
    BookCloseAttachmentError,
    BookCloseAttachmentErrorDetail,
    BookCloseVersionDetail,
    BookCloseVersionError,
    BookCloseVersionErrorDetail,
    BookCloseVersionHistory,
    BookYearPreview,
)
from jai.services.pdf import build_content_disposition
from jai.services.reporting import book_close
from jai.services.storage import MIME_TO_EXT, get_storage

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


@router.get(
    "/{year}/versions/{version}/attachments/{attachment_id}/content",
    response_class=Response,
    responses={
        200: {
            "content": {
                mime: {"schema": {"type": "string", "format": "binary"}} for mime in MIME_TO_EXT
            },
        },
        404: {"model": BookCloseAttachmentError},
    },
)
async def download_book_close_attachment(
    year: IncomeTaxYear, version: IncomeTaxVersion, attachment_id: UUID,
    actor: Actor, session: Session,
) -> Response:
    """Download the original expense attachment retained by this exact close version."""
    try:
        content, mime_type, filename = await book_close.read_version_attachment(
            session, actor[0], year, version, attachment_id, get_storage(),
        )
    except (LookupError, FileNotFoundError) as exc:
        detail = BookCloseAttachmentErrorDetail(
            code="book_close_attachment_not_found", year=year, version=version,
            attachment_id=attachment_id,
        )
        raise HTTPException(404, detail=detail.model_dump(mode="json")) from exc
    return Response(
        content=content, media_type=mime_type,
        headers={
            "Content-Disposition": build_content_disposition(filename),
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
