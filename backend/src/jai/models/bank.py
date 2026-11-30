"""Company bank accounts and their immutable opening balance decisions."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Numeric,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from jai.db import Base


class BankSource(Base):
    __tablename__ = "bank_source"
    __table_args__ = (
        UniqueConstraint("company_id", "id", name="uq_bank_source_company_id"),
        UniqueConstraint("company_id", "iban", name="uq_bank_source_iban"),
        ForeignKeyConstraint(
            ["company_id", "replaces_source_id"],
            ["bank_source.company_id", "bank_source.id"],
            name="fk_bank_source_predecessor",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("company.id", ondelete="RESTRICT"))
    label: Mapped[str] = mapped_column(Text)
    iban: Mapped[str] = mapped_column(Text)
    currency: Mapped[str] = mapped_column(Text)
    replaces_source_id: Mapped[uuid.UUID | None]
    created_by: Mapped[uuid.UUID]
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class BankOpening(Base):
    """The initial confirmed opening, representing version 1."""

    __tablename__ = "bank_opening"
    __table_args__ = (
        ForeignKeyConstraint(
            ["company_id", "source_id"],
            ["bank_source.company_id", "bank_source.id"],
            name="fk_bank_opening_source",
            ondelete="RESTRICT",
        ),
    )

    company_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    source_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    opening_date: Mapped[date]
    account_opened_on: Mapped[date | None]
    account_closed_on: Mapped[date | None]
    account_closure_reference: Mapped[str | None] = mapped_column(Text)
    balance: Mapped[Decimal] = mapped_column(Numeric(18, 3))
    reason: Mapped[str | None] = mapped_column(Text)
    confirmed_by: Mapped[uuid.UUID]
    confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class BankOpeningRevision(Base):
    """An append-only correction whose predecessor is the previous version."""

    __tablename__ = "bank_opening_revision"
    __table_args__ = (
        ForeignKeyConstraint(
            ["company_id", "source_id"],
            ["bank_opening.company_id", "bank_opening.source_id"],
            name="fk_bank_opening_revision_opening",
            ondelete="RESTRICT",
        ),
    )

    company_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    source_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    opening_date: Mapped[date]
    account_opened_on: Mapped[date | None]
    account_closed_on: Mapped[date | None]
    account_closure_reference: Mapped[str | None] = mapped_column(Text)
    balance: Mapped[Decimal] = mapped_column(Numeric(18, 3))
    reason: Mapped[str] = mapped_column(Text)
    confirmed_by: Mapped[uuid.UUID]
    confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
