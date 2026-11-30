"""Append-only tax-filing inputs, scoped to a company and book year."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKeyConstraint, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from jai.db import Base


class FilingRevisionRecord(Base):
    __tablename__ = "income_tax_filing_revision"
    __table_args__ = (
        ForeignKeyConstraint(
            ["company_id", "book_year_id"], ["book_year.company_id", "book_year.id"],
            name="fk_filing_book_year", ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["company_id", "book_year_id", "previous_version"],
            ["income_tax_filing_revision.company_id", "income_tax_filing_revision.book_year_id",
             "income_tax_filing_revision.version"],
            name="fk_filing_predecessor", ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["company_id", "book_year_id", "close_version"],
            ["book_close_version.company_id", "book_close_version.book_year_id",
             "book_close_version.version"],
            name="fk_filing_closed_book", ondelete="RESTRICT",
        ),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    book_year_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    previous_version: Mapped[int | None]
    close_version: Mapped[int | None]
    mode: Mapped[str] = mapped_column(String(6))
    basis: Mapped[dict[str, object]] = mapped_column(JSONB)
    previous_basis: Mapped[dict[str, object] | None] = mapped_column(JSONB(none_as_null=True))
    after_inputs: Mapped[list[dict[str, object]]] = mapped_column(JSONB)
    snapshot: Mapped[dict[str, object]] = mapped_column(JSONB)
    reason: Mapped[str] = mapped_column(Text)
    actor_id: Mapped[UUID]
    saved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
