"""Durable batch commands and the classification revisions they appended."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, ForeignKeyConstraint, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from jai.db import Base


class BankBatchCommandRecord(Base):
    __tablename__ = "bank_batch_command"

    __table_args__ = (
        ForeignKeyConstraint(
            ["company_id", "original_batch_id"],
            ["bank_batch_command.company_id", "bank_batch_command.command_id"],
            name="fk_bank_batch_original", ondelete="RESTRICT",
        ),
    )

    original_batch_id: Mapped[UUID | None]
    company_id: Mapped[UUID] = mapped_column(
        ForeignKey("company.id", ondelete="RESTRICT"), primary_key=True,
    )
    command_id: Mapped[UUID] = mapped_column(primary_key=True)
    actor_id: Mapped[UUID]
    action: Mapped[str] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(Text)
    payload_digest: Mapped[str] = mapped_column(Text)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    receipt: Mapped[dict[str, object]] = mapped_column(JSONB)


class BankBatchItemRecord(Base):
    __tablename__ = "bank_batch_item"
    __table_args__ = (
        UniqueConstraint("company_id", "entry_id", "classification_version",
                         name="uq_bank_batch_classification"),
        ForeignKeyConstraint(
            ["company_id", "command_id"], ["bank_batch_command.company_id",
                                           "bank_batch_command.command_id"],
            name="fk_bank_batch_item_command", ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["company_id", "entry_id", "classification_version"],
            ["bank_classification_revision.company_id", "bank_classification_revision.entry_id",
             "bank_classification_revision.version"],
            name="fk_bank_batch_item_classification", ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["company_id", "entry_id", "link_revision_version"],
            ["bank_business_link_revision.company_id", "bank_business_link_revision.entry_id",
             "bank_business_link_revision.version"],
            name="fk_bank_batch_item_link", ondelete="RESTRICT",
        ),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    command_id: Mapped[UUID] = mapped_column(primary_key=True)
    entry_id: Mapped[UUID] = mapped_column(primary_key=True)
    classification_version: Mapped[int]
    link_revision_version: Mapped[int | None]
    basis_digest: Mapped[str] = mapped_column(Text)
