"""Immutable bank review revisions and evidence-only related entries."""

from datetime import date, datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKeyConstraint, Text
from sqlalchemy.orm import Mapped, mapped_column

from jai.db import Base


class BankEntryReviewRevision(Base):
    __tablename__ = "bank_entry_review_revision"
    __table_args__ = (
        ForeignKeyConstraint(
            ["company_id", "entry_id"], ["bank_posted_entry.company_id", "bank_posted_entry.id"],
            name="fk_bank_review_entry", ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["company_id", "entry_id", "previous_version"],
            [
                "bank_entry_review_revision.company_id", "bank_entry_review_revision.entry_id",
                "bank_entry_review_revision.version",
            ],
            name="fk_bank_review_previous", ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["company_id", "reversal_entry_id"],
            ["bank_posted_entry.company_id", "bank_posted_entry.id"],
            name="fk_bank_review_reversal", ondelete="RESTRICT",
        ),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    entry_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    previous_version: Mapped[int | None]
    action: Mapped[str] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(Text)
    actor_id: Mapped[UUID]
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    classification_version: Mapped[int]
    deferred: Mapped[bool]
    review_date: Mapped[date | None]
    document_follow_up: Mapped[bool]
    reversal_entry_id: Mapped[UUID | None]
    reversal_explanation: Mapped[str | None] = mapped_column(Text)


class BankEntryReviewDocumentEntry(Base):
    __tablename__ = "bank_entry_review_document_entry"
    __table_args__ = (
        ForeignKeyConstraint(
            ["company_id", "entry_id", "version"],
            [
                "bank_entry_review_revision.company_id", "bank_entry_review_revision.entry_id",
                "bank_entry_review_revision.version",
            ],
            name="fk_bank_review_document_revision", ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["company_id", "related_entry_id"],
            ["bank_posted_entry.company_id", "bank_posted_entry.id"],
            name="fk_bank_review_document_entry", ondelete="RESTRICT",
        ),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    entry_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    related_entry_id: Mapped[UUID] = mapped_column(primary_key=True)
