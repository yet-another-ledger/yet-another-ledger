"""M22 Step 10 individually reviewed VAT bank decisions.

Revision ID: 0081
Revises: 0080
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0081"
down_revision = "0080"
branch_labels = None
depends_on = None

_PARENT = "bank_classification_revision"
_TABLE = "bank_classification_vat"
_EVIDENCE = "book_close_vat_evidence"
_CATEGORY = "bank_classification_revision_classification_check"
_PREVIOUS = (
    "'UNCLASSIFIED', 'OWNER_CONTRIBUTION', 'OWNER_DRAWING', 'BUSINESS_PAYMENT', "
    "'PLATFORM_SETTLEMENT', 'PRIVATE_REIMBURSEMENT', 'INTERNAL_TRANSFER', 'REIMBURSEMENT_RETURN'"
)


def upgrade() -> None:
    op.drop_constraint(_CATEGORY, _PARENT, type_="check")
    op.create_check_constraint(
        _CATEGORY, _PARENT, f"classification IN ({_PREVIOUS}, 'VAT_PAYMENT', 'VAT_REFUND')",
    )
    op.create_table(
        _TABLE,
        sa.Column("company_id", postgresql.UUID(), primary_key=True),
        sa.Column("entry_id", postgresql.UUID(), primary_key=True),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("tax_year", sa.Integer(), nullable=False),
        sa.Column("quarter", sa.Integer(), nullable=False),
        sa.Column("reference", sa.Text()),
        sa.CheckConstraint(
            "tax_year BETWEEN 2000 AND 2100 AND quarter BETWEEN 1 AND 4",
            name="ck_bank_classification_vat_period",
        ),
        sa.CheckConstraint(
            "reference IS NULL OR char_length(btrim(reference)) BETWEEN 1 AND 400",
            name="ck_bank_classification_vat_reference",
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "entry_id", "version"],
            [f"{_PARENT}.company_id", f"{_PARENT}.entry_id", f"{_PARENT}.version"],
            ondelete="RESTRICT",
            name="fk_bank_classification_vat_revision",
        ),
    )
    op.execute(f"ALTER TABLE {_TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(f"""
        CREATE POLICY {_TABLE}_company_isolation ON {_TABLE}
        USING (company_id = NULLIF(current_setting('jai.company_id', true), '')::uuid)
        WITH CHECK (company_id = NULLIF(current_setting('jai.company_id', true), '')::uuid)
    """)
    op.execute(f"""
        CREATE TRIGGER trg_{_TABLE}_immutable BEFORE UPDATE OR DELETE ON {_TABLE}
        FOR EACH ROW EXECUTE FUNCTION jai_bank_record_immutable()
    """)
    op.execute(f"""
        CREATE TRIGGER trg_{_TABLE}_no_truncate BEFORE TRUNCATE ON {_TABLE}
        FOR EACH STATEMENT EXECUTE FUNCTION jai_bank_record_immutable()
    """)
    op.execute("""
        CREATE FUNCTION jai_bank_vat_require_classification() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM public.bank_classification_revision AS revision
                WHERE revision.company_id = NEW.company_id
                    AND revision.entry_id = NEW.entry_id
                    AND revision.version = NEW.version
                    AND revision.classification IN ('VAT_PAYMENT', 'VAT_REFUND')
            ) THEN
                RAISE EXCEPTION 'VAT detail requires a VAT classification'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER trg_bank_vat_require_classification BEFORE INSERT ON bank_classification_vat
        FOR EACH ROW EXECUTE FUNCTION jai_bank_vat_require_classification()
    """)
    op.execute("""
        CREATE FUNCTION jai_bank_classification_require_vat() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM public.bank_classification_vat AS detail
                WHERE detail.company_id = NEW.company_id
                    AND detail.entry_id = NEW.entry_id AND detail.version = NEW.version
            ) THEN
                RAISE EXCEPTION 'VAT classification requires period detail'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER trg_bank_classification_require_vat
        AFTER INSERT ON bank_classification_revision DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW WHEN (NEW.classification IN ('VAT_PAYMENT', 'VAT_REFUND'))
        EXECUTE FUNCTION jai_bank_classification_require_vat()
    """)
    op.create_table(
        _EVIDENCE,
        sa.Column("company_id", postgresql.UUID(), primary_key=True),
        sa.Column("book_year_id", postgresql.UUID(), primary_key=True),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("id", postgresql.UUID(), primary_key=True),
        sa.Column("entry_id", postgresql.UUID(), nullable=False),
        sa.Column("classification_version", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["company_id", "book_year_id", "version"],
            ["book_close_version.company_id", "book_close_version.book_year_id",
             "book_close_version.version"],
            name="fk_book_close_vat_evidence_close", ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "entry_id", "classification_version"],
            [f"{_TABLE}.company_id", f"{_TABLE}.entry_id", f"{_TABLE}.version"],
            name="fk_book_close_vat_evidence_classification", ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "company_id", "entry_id", "classification_version",
            name="uq_book_close_vat_evidence_classification",
        ),
    )
    op.execute(f"ALTER TABLE {_EVIDENCE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_EVIDENCE} FORCE ROW LEVEL SECURITY")
    op.execute(f"""
        CREATE POLICY {_EVIDENCE}_company_isolation ON {_EVIDENCE}
        USING (company_id = NULLIF(current_setting('jai.company_id', true), '')::uuid)
        WITH CHECK (company_id = NULLIF(current_setting('jai.company_id', true), '')::uuid)
    """)
    op.execute(f"""
        CREATE TRIGGER trg_{_EVIDENCE}_immutable BEFORE UPDATE OR DELETE ON {_EVIDENCE}
        FOR EACH ROW EXECUTE FUNCTION jai_bank_record_immutable()
    """)
    op.execute(f"""
        CREATE TRIGGER trg_{_EVIDENCE}_no_truncate BEFORE TRUNCATE ON {_EVIDENCE}
        FOR EACH STATEMENT EXECUTE FUNCTION jai_bank_record_immutable()
    """)


def downgrade() -> None:
    # Validate the narrower CHECK before removing anything that carries audit data.
    op.drop_constraint(_CATEGORY, _PARENT, type_="check")
    op.create_check_constraint(_CATEGORY, _PARENT, f"classification IN ({_PREVIOUS})")
    op.execute("DROP TRIGGER trg_bank_classification_require_vat ON bank_classification_revision")
    op.drop_table(_EVIDENCE)
    op.drop_table(_TABLE)
    op.execute("DROP FUNCTION jai_bank_vat_require_classification()")
    op.execute("DROP FUNCTION jai_bank_classification_require_vat()")
