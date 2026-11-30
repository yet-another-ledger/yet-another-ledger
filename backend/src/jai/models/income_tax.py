"""Append-only source splits and book supplements for annual worksheet revisions."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, ForeignKeyConstraint, Numeric, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from jai.db import Base

_REVISION_KEY = ["company_id", "tax_year", "country_code", "edition_version", "version"]
_CHANGE_KEY = [*_REVISION_KEY, "source_id"]


class IncomeTaxAllocationRevisionRecord(Base):
    __tablename__ = "income_tax_allocation_revision"
    __table_args__ = (
        ForeignKeyConstraint(
            [*_REVISION_KEY[:-1], "previous_version"],
            [f"income_tax_allocation_revision.{column}" for column in _REVISION_KEY],
            name="fk_income_tax_allocation_previous",
            ondelete="RESTRICT",
        ),
    )

    company_id: Mapped[UUID] = mapped_column(
        ForeignKey("company.id", ondelete="RESTRICT"), primary_key=True
    )
    tax_year: Mapped[int] = mapped_column(primary_key=True)
    country_code: Mapped[str] = mapped_column(String(2), primary_key=True)
    edition_version: Mapped[str] = mapped_column(String(64), primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    previous_version: Mapped[int | None]
    basis_version: Mapped[str] = mapped_column(String(64))
    reason: Mapped[str] = mapped_column(Text)
    actor_id: Mapped[UUID]
    saved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class IncomeTaxAllocationSourceRecord(Base):
    __tablename__ = "income_tax_allocation_source"
    __table_args__ = (
        ForeignKeyConstraint(
            _REVISION_KEY,
            [f"income_tax_allocation_revision.{column}" for column in _REVISION_KEY],
            name="fk_income_tax_allocation_revision",
            ondelete="RESTRICT",
        ),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    tax_year: Mapped[int] = mapped_column(primary_key=True)
    country_code: Mapped[str] = mapped_column(String(2), primary_key=True)
    edition_version: Mapped[str] = mapped_column(String(64), primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[str] = mapped_column(String(130), primary_key=True)
    recognized_amount: Mapped[Decimal] = mapped_column(Numeric(18, 3))
    source_basis: Mapped[str] = mapped_column(String(64))
    previous_mode: Mapped[str] = mapped_column(Text)
    previous_can_restore_automatic: Mapped[bool]
    # Evidence snapshots survive updates to or deletion of live source records.
    source_snapshot: Mapped[dict[str, object]] = mapped_column(JSONB)


class IncomeTaxAllocationSplitRecord(Base):
    __tablename__ = "income_tax_allocation_split"
    __table_args__ = (
        ForeignKeyConstraint(
            _CHANGE_KEY,
            [f"income_tax_allocation_source.{column}" for column in _CHANGE_KEY],
            name="fk_income_tax_allocation_source",
            ondelete="RESTRICT",
        ),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    tax_year: Mapped[int] = mapped_column(primary_key=True)
    country_code: Mapped[str] = mapped_column(String(2), primary_key=True)
    edition_version: Mapped[str] = mapped_column(String(64), primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[str] = mapped_column(String(130), primary_key=True)
    is_previous: Mapped[bool] = mapped_column(primary_key=True)
    row_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 3))


class IncomeTaxSupplementRecord(Base):
    __tablename__ = "income_tax_supplement"
    __table_args__ = (
        ForeignKeyConstraint(
            _REVISION_KEY,
            [f"income_tax_allocation_revision.{column}" for column in _REVISION_KEY],
            name="fk_income_tax_supplement_revision",
            ondelete="RESTRICT",
        ),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    tax_year: Mapped[int] = mapped_column(primary_key=True)
    country_code: Mapped[str] = mapped_column(String(2), primary_key=True)
    edition_version: Mapped[str] = mapped_column(String(64), primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    row_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    previous_kind: Mapped[str | None] = mapped_column(String(20))
    previous_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 3))
    previous_source_reference: Mapped[str | None] = mapped_column(Text)
    kind: Mapped[str | None] = mapped_column(String(20))
    amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 3))
    source_reference: Mapped[str | None] = mapped_column(Text)
