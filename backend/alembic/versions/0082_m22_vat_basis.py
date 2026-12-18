"""Append annual VAT basis revisions without rewriting book history.

Revision ID: 0082
Revises: 0081
"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "0082"
down_revision = "0081"
branch_labels = None
depends_on = None

_PARENT = "annual_vat_basis"
_KEY = ["company_id", "book_year_id", "version"]
_CHILDREN = (
    "annual_vat_cell",
    "annual_vat_period",
    "annual_vat_opening",
    "annual_vat_settlement",
    "annual_vat_command",
)


def _identity() -> list[sa.Column]:
    return [
        sa.Column("company_id", UUID(), primary_key=True),
        sa.Column("book_year_id", UUID(), primary_key=True),
        sa.Column("version", sa.Integer(), primary_key=True),
    ]


def _basis_fk() -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        _KEY,
        [f"{_PARENT}.{name}" for name in _KEY],
        ondelete="RESTRICT",
    )


_SUPPLEMENT_TEXT_PROVENANCE = (
    ("book_supplement_revision", "default_vat_reconciliation_reason"),
    ("book_supplement_decision", "vat_reconciliation_basis"),
    ("book_supplement_decision", "previous_vat_reconciliation_basis"),
)


def upgrade() -> None:
    for table, column in _SUPPLEMENT_TEXT_PROVENANCE:
        op.add_column(table, sa.Column(column, sa.Boolean(), nullable=True))
    op.create_table(
        _PARENT,
        *_identity(),
        sa.Column("previous_version", sa.Integer()),
        sa.Column("book_version", sa.Integer()),
        sa.Column("close_version", sa.Integer()),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column("actor_id", UUID(), nullable=False),
        sa.Column("saved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.CheckConstraint("length(btrim(reason)) BETWEEN 1 AND 4000", name="ck_annual_vat_reason"),
        sa.ForeignKeyConstraint(
            _KEY[:2], ["book_year.company_id", "book_year.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            [*_KEY[:2], "previous_version"],
            [f"{_PARENT}.{name}" for name in _KEY],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            [*_KEY[:2], "book_version"],
            [f"book_supplement_revision.{name}" for name in _KEY],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            [*_KEY[:2], "close_version"],
            [f"book_close_version.{name}" for name in _KEY],
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "(version = 1 AND previous_version IS NULL) OR "
            "(version > 1 AND previous_version IS NOT NULL AND previous_version = version - 1)",
            name="ck_annual_vat_predecessor",
        ),
    )
    op.create_table(
        _CHILDREN[0],
        *_identity(),
        sa.Column("row_id", sa.String(32), primary_key=True),
        sa.Column("detail_id", UUID(), nullable=False),
        sa.Column("supplement_version", sa.Integer()),
        sa.Column("amount", sa.Numeric(18, 3), nullable=False),
        sa.Column("position", sa.String(8), nullable=False, server_default="closing"),
        _basis_fk(),
        sa.ForeignKeyConstraint(
            [*_KEY[:2], "supplement_version", "row_id", "position"],
            [f"book_supplement_decision.{name}" for name in [*_KEY, "row_id", "position"]],
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "row_id IN ('vat_payable', 'vat_receivable') AND position = 'closing' AND amount >= 0",
            name="ck_annual_vat_cell",
        ),
    )
    op.create_table(
        _CHILDREN[1],
        *_identity(),
        sa.Column("quarter", sa.Integer(), primary_key=True),
        sa.Column("payload", JSONB(), nullable=False),
        _basis_fk(),
        sa.CheckConstraint("quarter BETWEEN 1 AND 4", name="ck_annual_vat_period"),
    )
    op.create_table(
        _CHILDREN[2],
        *_identity(),
        sa.Column("tax_year", sa.Integer(), primary_key=True),
        sa.Column("quarter", sa.Integer(), primary_key=True),
        sa.Column("source_book_year_id", UUID()),
        sa.Column("source_close_version", sa.Integer()),
        sa.Column("payload", JSONB(), nullable=False),
        _basis_fk(),
        sa.ForeignKeyConstraint(
            ["company_id", "source_book_year_id", "source_close_version"],
            [f"book_close_version.{name}" for name in _KEY],
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "(source_book_year_id IS NULL) = (source_close_version IS NULL)",
            name="ck_annual_vat_opening_source",
        ),
        sa.CheckConstraint(
            "tax_year BETWEEN 2000 AND 2100 AND quarter BETWEEN 1 AND 4",
            name="ck_annual_vat_opening_period",
        ),
    )
    op.create_table(
        _CHILDREN[3],
        *_identity(),
        sa.Column("entry_id", UUID(), primary_key=True),
        sa.Column("classification_version", sa.Integer(), nullable=False),
        _basis_fk(),
        sa.ForeignKeyConstraint(
            ["company_id", "entry_id", "classification_version"],
            [
                "bank_classification_vat.company_id",
                "bank_classification_vat.entry_id",
                "bank_classification_vat.version",
            ],
            ondelete="RESTRICT",
        ),
    )
    op.create_table(
        _CHILDREN[4],
        sa.Column("company_id", UUID(), primary_key=True),
        sa.Column("command_id", UUID(), primary_key=True),
        sa.Column("book_year_id", UUID(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("command_digest", sa.String(64), nullable=False),
        _basis_fk(),
    )
    op.execute(f"""
        CREATE TRIGGER trg_{_PARENT}_company_actor BEFORE INSERT ON {_PARENT}
        FOR EACH ROW EXECUTE FUNCTION jai_book_close_require_company_actor()
    """)
    for table in (_PARENT, *_CHILDREN):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"""
            CREATE POLICY {table}_company_isolation ON {table}
            USING (company_id = NULLIF(current_setting('jai.company_id', true), '')::uuid)
            WITH CHECK (company_id = NULLIF(current_setting('jai.company_id', true), '')::uuid)
        """)
        op.execute(f"""
            CREATE TRIGGER trg_{table}_immutable BEFORE UPDATE OR DELETE ON {table}
            FOR EACH ROW EXECUTE FUNCTION jai_bank_record_immutable()
        """)
        op.execute(f"""
            CREATE TRIGGER trg_{table}_no_truncate BEFORE TRUNCATE ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION jai_bank_record_immutable()
        """)


def downgrade() -> None:
    op.execute(f"LOCK TABLE {_PARENT} IN ACCESS EXCLUSIVE MODE")
    op.execute(f"ALTER TABLE {_PARENT} NO FORCE ROW LEVEL SECURITY")
    op.execute(f"""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM {_PARENT}) THEN
                RAISE EXCEPTION 'annual VAT basis audit revisions exist';
            END IF;
        END $$
    """)
    for table in reversed((_PARENT, *_CHILDREN)):
        op.drop_table(table)
    for table, column in reversed(_SUPPLEMENT_TEXT_PROVENANCE):
        op.drop_column(table, column)
