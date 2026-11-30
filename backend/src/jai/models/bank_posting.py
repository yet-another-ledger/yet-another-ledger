"""Immutable canonical bank movements, statement coverage and source evidence."""

from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import DateTime, ForeignKeyConstraint, Index, Numeric, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from jai.db import Base


class BankImportConfirmation(Base):
    __tablename__ = "bank_import_confirmation"
    __table_args__ = (
        UniqueConstraint("company_id", "import_id", "review_version"),
        ForeignKeyConstraint(
            ["company_id", "import_id", "review_version"],
            [
                "bank_import_revision.company_id",
                "bank_import_revision.import_id",
                "bank_import_revision.version",
            ],
            name="fk_bank_confirmation_review",
            ondelete="RESTRICT",
        ),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    import_id: Mapped[UUID] = mapped_column(primary_key=True)
    id: Mapped[UUID] = mapped_column(unique=True)
    review_version: Mapped[int]
    actor_id: Mapped[UUID]
    confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    decisions: Mapped[list[dict[str, object]]] = mapped_column(JSONB)
    result: Mapped[dict[str, object]] = mapped_column(JSONB)


class BankPostedStatement(Base):
    __tablename__ = "bank_posted_statement"
    __table_args__ = (
        UniqueConstraint("company_id", "import_id", "statement_id", "source_id"),
        ForeignKeyConstraint(
            ["company_id", "import_id", "review_version"],
            [
                "bank_import_confirmation.company_id",
                "bank_import_confirmation.import_id",
                "bank_import_confirmation.review_version",
            ],
            name="fk_bank_posted_statement_confirmation",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["company_id", "import_id", "review_version", "statement_id", "source_id"],
            [
                "bank_import_statement_revision.company_id",
                "bank_import_statement_revision.import_id",
                "bank_import_statement_revision.version",
                "bank_import_statement_revision.statement_id",
                "bank_import_statement_revision.source_id",
            ],
            name="fk_bank_posted_statement_review",
            ondelete="RESTRICT",
        ),
        Index("ix_bank_posted_statement_coverage", "company_id", "source_id", "coverage_start"),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    import_id: Mapped[UUID] = mapped_column(primary_key=True)
    statement_id: Mapped[UUID] = mapped_column(primary_key=True)
    review_version: Mapped[int]
    source_id: Mapped[UUID]
    coverage_start: Mapped[date]
    coverage_end: Mapped[date]
    opening_balance: Mapped[Decimal] = mapped_column(Numeric(18, 3))
    closing_balance: Mapped[Decimal] = mapped_column(Numeric(18, 3))


class BankPostedEntry(Base):
    __tablename__ = "bank_posted_entry"
    __table_args__ = (
        UniqueConstraint("company_id", "id", name="uq_bank_posted_entry_company_id"),
        UniqueConstraint("company_id", "source_id", "id"),
        ForeignKeyConstraint(
            ["company_id", "source_id"],
            ["bank_source.company_id", "bank_source.id"],
            name="fk_bank_posted_entry_source",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    company_id: Mapped[UUID]
    source_id: Mapped[UUID]
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 3))


class BankPostedObservation(Base):
    __tablename__ = "bank_posted_observation"
    __table_args__ = (
        UniqueConstraint("company_id", "import_id", "statement_id", "entry_id"),
        ForeignKeyConstraint(
            ["company_id", "import_id", "statement_id", "source_id"],
            [
                "bank_posted_statement.company_id",
                "bank_posted_statement.import_id",
                "bank_posted_statement.statement_id",
                "bank_posted_statement.source_id",
            ],
            name="fk_bank_posted_observation_statement",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["company_id", "source_id", "entry_id"],
            ["bank_posted_entry.company_id", "bank_posted_entry.source_id", "bank_posted_entry.id"],
            name="fk_bank_posted_observation_entry",
            ondelete="RESTRICT",
        ),
        Index("ix_bank_posted_observation_entry", "company_id", "source_id", "entry_id"),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    import_id: Mapped[UUID] = mapped_column(primary_key=True)
    statement_id: Mapped[UUID] = mapped_column(primary_key=True)
    candidate_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID]
    entry_id: Mapped[UUID]
    action: Mapped[str] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    reversal: Mapped[bool | None]


class BankEntryIdentity(Base):
    __tablename__ = "bank_entry_identity"
    __table_args__ = (
        UniqueConstraint("company_id", "source_id", "entry_id", "kind", "reversal"),
        ForeignKeyConstraint(
            ["company_id", "source_id", "entry_id"],
            ["bank_posted_entry.company_id", "bank_posted_entry.source_id", "bank_posted_entry.id"],
            name="fk_bank_entry_identity_entry",
            ondelete="RESTRICT",
        ),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[str] = mapped_column(Text, primary_key=True)
    reversal: Mapped[bool] = mapped_column(primary_key=True)
    entry_id: Mapped[UUID]
