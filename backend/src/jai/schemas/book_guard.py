"""Shared conflict contract for commands that affect closed books."""

from typing import Literal

from pydantic import BaseModel


class BookYearReopenResolution(BaseModel):
    kind: Literal["reopen_book_year"]
    year: int


class ClosedBookYearConflictDetail(BaseModel):
    code: Literal["BOOK_YEAR_CLOSED"]
    affected_years: list[int]
    resolution: BookYearReopenResolution


class ClosedBookYearConflictResponse(BaseModel):
    detail: ClosedBookYearConflictDetail


class StatusConflictResponse(BaseModel):
    """Existing status conflict with a human-readable detail string."""

    detail: str
