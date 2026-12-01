"""Owner-only close, reopen and book history."""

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
    BookCloseCommand,
    BookCloseVersionComparison,
    BookCloseVersionDetail,
    BookCloseVersionError,
    BookCloseVersionErrorDetail,
    BookCloseVersionHistory,
    BookCloseVersionSummary,
    BookReopenCommand,
    BookReopenResult,
    BookYearAccessError,
    BookYearPreview,
    BookYearTransitionConflict,
)
from jai.services.book_guard import begin_write
from jai.services.pdf import build_content_disposition
from jai.services.reporting import book_close
from jai.services.storage import MIME_TO_EXT, get_storage

router = APIRouter(prefix="/api/v1/book-years", tags=["book-years"])
Actor = Annotated[tuple[UUID, UUID], Depends(_income_tax_actor)]
Session = Annotated[AsyncSession, Depends(get_session)]
_ACCESS_ERRORS: dict[int | str, dict[str, object]] = {
    400: {"model": BookYearAccessError},
    401: {"model": BookYearAccessError},
    403: {"model": BookYearAccessError},
}
_TRANSITION_ERRORS: dict[int | str, dict[str, object]] = {
    **_ACCESS_ERRORS, 409: {"model": BookYearTransitionConflict},
}


def book_close_clock() -> datetime:
    return book_close.current_close_time()


async def _book_year_writer(actor: Actor, session: Session) -> None:
    await begin_write(session, actor[0])


def _transition_clock(
    _locked: Annotated[None, Depends(_book_year_writer)],
    now: Annotated[datetime, Depends(book_close_clock)],
) -> datetime:
    """Sample the booking clock only after the company lock has been acquired."""
    return now


@router.get("/{year}/preview")
async def get_book_year_preview(
    year: IncomeTaxYear,
    actor: Actor,
    session: Session,
    now: Annotated[datetime, Depends(book_close_clock)],
) -> BookYearPreview:
    """Check readiness on the current book facts without writing or posting."""
    return await book_close.read_preview(session, actor[0], year, now=now)


@router.post("/{year}/close", responses=_TRANSITION_ERRORS)
async def close_book_year(
    year: IncomeTaxYear, command: BookCloseCommand, actor: Actor, session: Session,
    now: Annotated[datetime, Depends(_transition_clock)],
) -> BookCloseVersionSummary:
    """Confirm and freeze the reviewed book-year basis."""
    try:
        result = await book_close.close_book_year_on_snapshot(
            session, *actor, year, command, now=now,
        )
    except book_close.BookYearTransitionRejected as exc:
        raise HTTPException(409, detail=exc.detail.model_dump(mode="json")) from exc
    await session.commit()
    return result


@router.post("/{year}/reopen", responses=_TRANSITION_ERRORS)
async def reopen_book_year(
    year: IncomeTaxYear, command: BookReopenCommand, actor: Actor, session: Session,
    now: Annotated[datetime, Depends(_transition_clock)],
) -> BookReopenResult:
    """Open the expected closed book version for correction and retain its audit history."""
    try:
        result = await book_close.reopen_book_year_on_snapshot(
            session, *actor, year, command, now=now,
        )
    except book_close.BookYearTransitionRejected as exc:
        raise HTTPException(409, detail=exc.detail.model_dump(mode="json")) from exc
    await session.commit()
    return result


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
    "/{year}/versions/{version}/compare/{previous_version}",
    responses={**_ACCESS_ERRORS, 404: {"model": BookCloseVersionError}},
)
async def get_book_close_version_comparison(
    year: IncomeTaxYear, version: IncomeTaxVersion, previous_version: IncomeTaxVersion,
    actor: Actor, session: Session,
) -> BookCloseVersionComparison:
    """Compare two saved snapshots with server-calculated amount differences."""
    try:
        return await book_close.compare_versions(session, actor[0], year, version, previous_version)
    except book_close.BookCloseNotFound as exc:
        detail = BookCloseVersionErrorDetail(
            code="book_close_version_not_found", year=year, version=exc.version,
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
