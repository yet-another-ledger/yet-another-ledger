"""Company calendar books and their append-only input revisions."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from jai.db import Base

_YEAR_KEY = ["company_id", "book_year_id"]
_REVISION_KEY = [*_YEAR_KEY, "version"]
_DECISION_KEY = [*_REVISION_KEY, "row_id", "position"]


class BookYear(Base):
    __tablename__ = "book_year"
    __table_args__ = (
        UniqueConstraint("company_id", "year", name="uq_book_year_company_year"),
        ForeignKeyConstraint(
            ["company_id", "id", "active_close_version"],
            ["book_close_version.company_id", "book_close_version.book_year_id",
             "book_close_version.version"],
            name="fk_book_year_active_close",
            use_alter=True,
            ondelete="RESTRICT",
        ),
    )

    company_id: Mapped[UUID] = mapped_column(
        ForeignKey("company.id", ondelete="RESTRICT"), primary_key=True,
    )
    id: Mapped[UUID] = mapped_column(primary_key=True)
    year: Mapped[int]
    currency: Mapped[str | None] = mapped_column(String(3))
    active_close_version: Mapped[int | None]
    close_version_counter: Mapped[int] = mapped_column(server_default=text("0"))


class BookSupplementRevisionRecord(Base):
    __tablename__ = "book_supplement_revision"
    __table_args__ = (
        ForeignKeyConstraint(
            _YEAR_KEY, ["book_year.company_id", "book_year.id"], ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            [*_YEAR_KEY, "previous_version"],
            [f"book_supplement_revision.{column}" for column in _REVISION_KEY],
            ondelete="RESTRICT",
        ),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    book_year_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    previous_version: Mapped[int | None]
    basis_version: Mapped[str] = mapped_column(String(64))
    opening_provenance: Mapped[dict[str, object]] = mapped_column(JSONB)
    default_vat_reconciliation_reason: Mapped[bool | None]
    reason: Mapped[str] = mapped_column(Text)
    actor_id: Mapped[UUID]
    saved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class BookSupplementDecisionRecord(Base):
    __tablename__ = "book_supplement_decision"
    __table_args__ = (
        ForeignKeyConstraint(
            _REVISION_KEY,
            [f"book_supplement_revision.{column}" for column in _REVISION_KEY],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["company_id", "previous_book_year_id", "previous_revision_version",
             "row_id", "previous_revision_position"],
            [f"book_supplement_decision.{column}" for column in _DECISION_KEY],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["company_id", "effective_book_year_id", "effective_revision_version",
             "row_id", "effective_revision_position"],
            [f"book_supplement_decision.{column}" for column in _DECISION_KEY],
            ondelete="RESTRICT",
        ),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    book_year_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    row_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    position: Mapped[str] = mapped_column(String(8), primary_key=True)
    previous_vat_reconciliation_basis: Mapped[bool | None]
    vat_reconciliation_basis: Mapped[bool | None]
    previous_kind: Mapped[str | None] = mapped_column(String(16))
    previous_mode: Mapped[str | None] = mapped_column(String(20))
    previous_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 3))
    previous_basis: Mapped[str | None] = mapped_column(Text)
    previous_source_reference: Mapped[str | None] = mapped_column(Text)
    previous_value: Mapped[Decimal | None] = mapped_column(Numeric)
    previous_book_year_id: Mapped[UUID | None]
    previous_revision_version: Mapped[int | None]
    previous_revision_position: Mapped[str | None] = mapped_column(String(8))
    kind: Mapped[str | None] = mapped_column(String(16))
    mode: Mapped[str | None] = mapped_column(String(20))
    amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 3))
    basis: Mapped[str | None] = mapped_column(Text)
    source_reference: Mapped[str | None] = mapped_column(Text)
    effective_value: Mapped[Decimal | None] = mapped_column(Numeric)
    effective_book_year_id: Mapped[UUID | None]
    effective_revision_version: Mapped[int | None]
    effective_revision_position: Mapped[str | None] = mapped_column(String(8))
    bank_allocations: Mapped[list[BookSupplementBankAllocationRecord]] = relationship(
        order_by="BookSupplementBankAllocationRecord.source_id", lazy="raise",
    )


class BookSupplementBankAllocationRecord(Base):
    __tablename__ = "book_supplement_bank_allocation"
    __table_args__ = (
        ForeignKeyConstraint(
            _DECISION_KEY,
            [f"book_supplement_decision.{column}" for column in _DECISION_KEY],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["company_id", "source_id"], ["bank_source.company_id", "bank_source.id"],
            name="fk_book_supplement_bank_allocation_source", ondelete="RESTRICT",
        ),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    book_year_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    row_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    position: Mapped[str] = mapped_column(String(8), primary_key=True)
    is_previous: Mapped[bool] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 3))


class BookCloseVersionRecord(Base):
    __tablename__ = "book_close_version"
    __table_args__ = (
        ForeignKeyConstraint(
            _YEAR_KEY, ["book_year.company_id", "book_year.id"],
            name="fk_book_close_year", ondelete="RESTRICT",
        ),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    book_year_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    id: Mapped[UUID] = mapped_column(unique=True)
    actor_id: Mapped[UUID]
    closed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    basis_version: Mapped[str] = mapped_column(String(64))
    country_code: Mapped[str | None] = mapped_column(String(2))
    availability: Mapped[str] = mapped_column(String(32))
    availability_key: Mapped[str] = mapped_column(Text)
    edition_version: Mapped[str | None] = mapped_column(String(64))
    payload: Mapped[dict[str, object]] = mapped_column(JSONB)


class BookCloseCommandRecord(Base):
    """The accepted request for a close or reopen of one immutable version."""

    __tablename__ = "book_close_command"
    __table_args__ = (
        ForeignKeyConstraint(
            _REVISION_KEY,
            [f"book_close_version.{column}" for column in _REVISION_KEY],
            name="fk_book_close_command_version", ondelete="RESTRICT",
        ),
        UniqueConstraint(
            *_REVISION_KEY, "kind", name="uq_book_close_command_version_kind",
        ),
        CheckConstraint(
            "(kind = 'close' AND reason IS NULL) OR "
            "(kind = 'reopen' AND reason IS NOT NULL AND length(reason) <= 4000 "
            "AND reason ~ '[^[:space:]]')",
            name="ck_book_close_command_kind_reason",
        ),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    command_id: Mapped[UUID] = mapped_column(primary_key=True)
    book_year_id: Mapped[UUID]
    version: Mapped[int]
    kind: Mapped[str] = mapped_column(String(6))
    actor_id: Mapped[UUID]
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    reason: Mapped[str | None] = mapped_column(Text)


class BookCloseEvidenceRecord(Base):
    __tablename__ = "book_close_evidence"
    __table_args__ = (
        ForeignKeyConstraint(
            _REVISION_KEY,
            [f"book_close_version.{column}" for column in _REVISION_KEY],
            name="fk_book_close_evidence_version", ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["company_id", "import_id", "import_revision"],
            ["bank_import_revision.company_id", "bank_import_revision.import_id",
             "bank_import_revision.version"],
            name="fk_book_close_evidence_import_revision", ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["company_id", "entry_id", "link_revision"],
            ["bank_business_link_revision.company_id", "bank_business_link_revision.entry_id",
             "bank_business_link_revision.version"],
            name="fk_book_close_evidence_link_revision", ondelete="RESTRICT",
        ),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    book_year_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))
    actor_id: Mapped[UUID]
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    reference: Mapped[str] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(Text)
    import_id: Mapped[UUID | None]
    import_revision: Mapped[int | None]
    entry_id: Mapped[UUID | None]
    link_revision: Mapped[int | None]


class BookCloseVatEvidenceRecord(Base):
    """Associate one immutable VAT classification revision with its active close."""

    __tablename__ = "book_close_vat_evidence"
    __table_args__ = (
        ForeignKeyConstraint(
            _REVISION_KEY,
            [f"book_close_version.{column}" for column in _REVISION_KEY],
            name="fk_book_close_vat_evidence_close", ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["company_id", "entry_id", "classification_version"],
            ["bank_classification_vat.company_id", "bank_classification_vat.entry_id",
             "bank_classification_vat.version"],
            name="fk_book_close_vat_evidence_classification", ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "company_id", "entry_id", "classification_version",
            name="uq_book_close_vat_evidence_classification",
        ),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    book_year_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    entry_id: Mapped[UUID]
    classification_version: Mapped[int]


class BookCloseExpenseAttachmentRecord(Base):
    """Keep the original file reachable even after its live receipt or expense is deleted."""

    __tablename__ = "book_close_expense_attachment"
    __table_args__ = (
        ForeignKeyConstraint(
            _REVISION_KEY,
            [f"book_close_version.{column}" for column in _REVISION_KEY],
            name="fk_book_close_expense_attachment_version", ondelete="RESTRICT",
        ),
        CheckConstraint(
            "captured_at_close OR (actor_id IS NOT NULL AND receipt_inbox_id IS NULL)",
            name="ck_book_close_expense_attachment_supplement",
        ),
        Index("ix_book_close_expense_attachment_storage", "company_id", "storage_key"),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    book_year_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    attachment_id: Mapped[UUID] = mapped_column(primary_key=True)
    captured_at_close: Mapped[bool]
    expense_id: Mapped[UUID]
    receipt_inbox_id: Mapped[UUID | None]
    storage_key: Mapped[str] = mapped_column(Text)
    filename: Mapped[str | None] = mapped_column(Text)
    mime_type: Mapped[str] = mapped_column(Text)
    byte_size: Mapped[int]
    actor_id: Mapped[UUID | None]
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
