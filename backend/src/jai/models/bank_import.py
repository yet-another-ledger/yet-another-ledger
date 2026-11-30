"""Immutable bank statement originals and append-only review snapshots."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, ForeignKeyConstraint, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from jai.db import Base


class BankCsvMappingRevision(Base):
    """An owner-approved CSV interpretation for one bank source."""

    __tablename__ = "bank_csv_mapping_revision"
    __table_args__ = (
        ForeignKeyConstraint(
            ["company_id", "source_id"],
            ["bank_source.company_id", "bank_source.id"],
            name="fk_bank_csv_mapping_source",
            ondelete="RESTRICT",
        ),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    mapping: Mapped[dict[str, object]] = mapped_column(JSONB)
    approved_by: Mapped[UUID]
    approved_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class BankImport(Base):
    __tablename__ = "bank_import"
    __table_args__ = (
        UniqueConstraint("company_id", "id", name="uq_bank_import_company_id"),
        UniqueConstraint("company_id", "sha256", name="uq_bank_import_digest"),
        ForeignKeyConstraint(
            ["company_id", "source_id"],
            ["bank_source.company_id", "bank_source.id"],
            name="fk_bank_import_source",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    company_id: Mapped[UUID] = mapped_column(ForeignKey("company.id", ondelete="RESTRICT"))
    source_id: Mapped[UUID | None]
    sha256: Mapped[str] = mapped_column(Text)
    created_by: Mapped[UUID]
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class BankImportFile(Base):
    __tablename__ = "bank_import_file"
    __table_args__ = (
        ForeignKeyConstraint(
            ["company_id", "import_id"],
            ["bank_import.company_id", "bank_import.id"],
            name="fk_bank_import_file_import",
            ondelete="RESTRICT",
        ),
    )

    import_id: Mapped[UUID] = mapped_column(primary_key=True)
    company_id: Mapped[UUID]
    id: Mapped[UUID] = mapped_column(unique=True)
    filename: Mapped[str] = mapped_column(Text)
    format: Mapped[str] = mapped_column(Text)
    content_type: Mapped[str] = mapped_column(Text)
    size_bytes: Mapped[int]
    storage_key: Mapped[str] = mapped_column(Text, unique=True)


class BankImportRevision(Base):
    __tablename__ = "bank_import_revision"
    __table_args__ = (
        ForeignKeyConstraint(
            ["company_id", "import_id"],
            ["bank_import.company_id", "bank_import.id"],
            name="fk_bank_import_revision_import",
            ondelete="RESTRICT",
        ),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    import_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    statement_count: Mapped[int]
    operation: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    completeness: Mapped[str] = mapped_column(Text)
    diagnostics: Mapped[list[dict[str, object]]] = mapped_column(JSONB)
    pdf_preview: Mapped[dict[str, object] | None] = mapped_column(JSONB(none_as_null=True))
    reason: Mapped[str | None] = mapped_column(Text)
    actor_id: Mapped[UUID | None]
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class BankPdfPageAttempt(Base):
    __tablename__ = "bank_pdf_page_attempt"
    __table_args__ = (
        ForeignKeyConstraint(
            ["company_id", "import_id", "review_version"],
            [
                "bank_import_revision.company_id",
                "bank_import_revision.import_id",
                "bank_import_revision.version",
            ],
            name="fk_bank_pdf_page_attempt_review",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    company_id: Mapped[UUID]
    import_id: Mapped[UUID]
    review_version: Mapped[int]
    page_number: Mapped[int]
    trigger: Mapped[str] = mapped_column(Text)
    actor_id: Mapped[UUID]
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    outcome: Mapped[str | None] = mapped_column(Text)


class BankImportStatementRevision(Base):
    """One ordered statement snapshot with the candidate rows and original locations."""

    __tablename__ = "bank_import_statement_revision"
    __table_args__ = (
        UniqueConstraint(
            "company_id", "import_id", "version", "statement_id", "source_id",
            name="uq_bank_import_statement_review_source",
        ),
        UniqueConstraint(
            "company_id", "import_id", "version", "position", name="uq_bank_import_statement_order"
        ),
        ForeignKeyConstraint(
            ["company_id", "import_id", "version"],
            [
                "bank_import_revision.company_id",
                "bank_import_revision.import_id",
                "bank_import_revision.version",
            ],
            name="fk_bank_import_statement_revision",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["company_id", "source_id"],
            ["bank_source.company_id", "bank_source.id"],
            name="fk_bank_import_statement_source",
            ondelete="RESTRICT",
        ),
    )

    company_id: Mapped[UUID] = mapped_column(primary_key=True)
    import_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    statement_id: Mapped[UUID] = mapped_column(primary_key=True)
    position: Mapped[int]
    source_id: Mapped[UUID | None]
    observations: Mapped[dict[str, object]] = mapped_column(JSONB)
