"""Typed bank business references and immutable audit snapshots."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import Computed, DateTime, ForeignKeyConstraint, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from jai.db import Base
from jai.models._enums import PaymentDirection


class BankBusinessLinkRevision(Base):
    __tablename__ = "bank_business_link_revision"
    __table_args__ = (
        ForeignKeyConstraint(
            ["company_id", "entry_id"],
            ["bank_posted_entry.company_id", "bank_posted_entry.id"],
            name="fk_bank_business_link_entry",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["company_id", "entry_id", "previous_version"],
            [
                "bank_business_link_revision.company_id", "bank_business_link_revision.entry_id",
                "bank_business_link_revision.version",
            ],
            name="fk_bank_business_link_previous",
            ondelete="RESTRICT",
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
    link: Mapped[dict[str, object]] = mapped_column(JSONB)


class BankBusinessLinkTarget(Base):
    __tablename__ = "bank_business_link_target"
    __table_args__ = (
        ForeignKeyConstraint(
            ["company_id", "entry_id", "version"],
            [
                "bank_business_link_revision.company_id", "bank_business_link_revision.entry_id",
                "bank_business_link_revision.version",
            ],
            name="fk_bank_business_link_confirmation",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["company_id", "invoice_id"], ["invoice.company_id", "invoice.id"],
            name="fk_bank_business_link_invoice", ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["company_id", "payment_id", "payment_direction"],
            ["payment.company_id", "payment.id", "payment.direction"],
            name="fk_bank_business_link_payment", ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["company_id", "purchase_id"], ["expense.company_id", "expense.id"],
            name="fk_bank_business_link_purchase", ondelete="CASCADE",
        ),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    entry_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    position: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(Text)
    invoice_id: Mapped[UUID | None]
    payment_id: Mapped[UUID | None]
    purchase_id: Mapped[UUID | None]
    payment_direction: Mapped[PaymentDirection | None] = mapped_column(Computed(
        "CASE kind WHEN 'PAYMENT' THEN 'INCOMING'::paymentdirection "
        "WHEN 'REFUND' THEN 'REFUND'::paymentdirection END", persisted=True,
    ))
