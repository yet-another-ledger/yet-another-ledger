"""Append-only owner movements and decisions about immutable bank entries."""

from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, ForeignKeyConstraint, Numeric, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from jai.db import Base


class BankOwnerMovement(Base):
    __tablename__ = "bank_owner_movement"
    __table_args__ = (
        UniqueConstraint("company_id", "client_submission_id", name="uq_bank_owner_submission"),
    )

    company_id: Mapped[UUID] = mapped_column(
        ForeignKey("company.id", ondelete="RESTRICT"), primary_key=True,
    )
    id: Mapped[UUID] = mapped_column(primary_key=True)
    client_submission_id: Mapped[UUID | None]


class BankOwnerMovementRevision(Base):
    __tablename__ = "bank_owner_movement_revision"
    __table_args__ = (
        ForeignKeyConstraint(
            ["company_id", "movement_id"],
            ["bank_owner_movement.company_id", "bank_owner_movement.id"],
            name="fk_bank_owner_revision_movement",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["company_id", "movement_id", "previous_version"],
            [
                "bank_owner_movement_revision.company_id",
                "bank_owner_movement_revision.movement_id",
                "bank_owner_movement_revision.version",
            ],
            name="fk_bank_owner_revision_previous",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["company_id", "bank_entry_id"],
            ["bank_posted_entry.company_id", "bank_posted_entry.id"],
            name="fk_bank_owner_revision_entry",
            ondelete="RESTRICT",
        ),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    movement_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    previous_version: Mapped[int | None]
    movement_date: Mapped[date]
    direction: Mapped[str] = mapped_column(Text)
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 3))
    explanation: Mapped[str] = mapped_column(Text)
    evidence: Mapped[str | None] = mapped_column(Text)
    is_void: Mapped[bool]
    bank_entry_id: Mapped[UUID | None]
    bank_effect: Mapped[str | None] = mapped_column(Text)
    action: Mapped[str] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(Text)
    actor_id: Mapped[UUID]
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class BankClassificationRevision(Base):
    __tablename__ = "bank_classification_revision"
    __table_args__ = (
        ForeignKeyConstraint(
            ["company_id", "entry_id"],
            ["bank_posted_entry.company_id", "bank_posted_entry.id"],
            name="fk_bank_classification_entry",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["company_id", "entry_id", "previous_version"],
            [
                "bank_classification_revision.company_id",
                "bank_classification_revision.entry_id",
                "bank_classification_revision.version",
            ],
            name="fk_bank_classification_previous",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["company_id", "manual_movement_id"],
            ["bank_owner_movement.company_id", "bank_owner_movement.id"],
            name="fk_bank_classification_movement",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["company_id", "counterpart_entry_id"],
            ["bank_posted_entry.company_id", "bank_posted_entry.id"],
            name="fk_bank_classification_counterpart",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["company_id", "reimbursement_entry_id", "reimbursement_version"],
            [
                "bank_classification_revision.company_id",
                "bank_classification_revision.entry_id",
                "bank_classification_revision.version",
            ],
            name="fk_bank_classification_reimbursement",
            ondelete="RESTRICT",
        ),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    entry_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    previous_version: Mapped[int | None]
    classification: Mapped[str] = mapped_column(Text)
    manual_movement_id: Mapped[UUID | None]
    counterpart_entry_id: Mapped[UUID | None]
    reimbursement_entry_id: Mapped[UUID | None]
    reimbursement_version: Mapped[int | None]
    recognized_date: Mapped[date | None]
    opening_version: Mapped[int | None]
    action: Mapped[str] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(Text)
    actor_id: Mapped[UUID]
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class BankClassificationVat(Base):
    __tablename__ = "bank_classification_vat"
    __table_args__ = (
        ForeignKeyConstraint(
            ["company_id", "entry_id", "version"],
            [
                "bank_classification_revision.company_id",
                "bank_classification_revision.entry_id",
                "bank_classification_revision.version",
            ],
            name="fk_bank_classification_vat_revision",
            ondelete="RESTRICT",
        ),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    entry_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    tax_year: Mapped[int]
    quarter: Mapped[int]
    reference: Mapped[str | None] = mapped_column(Text)
