"""M21 Step 9 append-only worksheet allocation and book supplement revisions.

Revision ID: 0070
Revises: 0069
"""

from collections.abc import Sequence

from sqlalchemy.dialects.postgresql import dialect

from alembic import op
from jai.config import get_settings

revision: str = "0070"
down_revision: str | None = "0069"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = (
    "income_tax_allocation_revision",
    "income_tax_allocation_source",
    "income_tax_allocation_split",
    "income_tax_supplement",
)


def upgrade() -> None:
    op.execute("""
        CREATE TABLE income_tax_allocation_revision (
            company_id UUID NOT NULL REFERENCES company(id) ON DELETE RESTRICT,
            tax_year INTEGER NOT NULL CHECK (tax_year BETWEEN 2000 AND 2100),
            country_code VARCHAR(2) NOT NULL CHECK (country_code ~ '^[A-Z]{2}$'),
            edition_version VARCHAR(64) NOT NULL CHECK (length(edition_version) > 0),
            version INTEGER NOT NULL CHECK (version > 0),
            previous_version INTEGER,
            basis_version VARCHAR(64) NOT NULL CHECK (basis_version ~ '^[0-9a-f]{64}$'),
            reason TEXT NOT NULL CHECK (length(trim(reason)) > 0),
            actor_id UUID NOT NULL,
            saved_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (company_id, tax_year, country_code, edition_version, version),
            CONSTRAINT fk_income_tax_allocation_previous
                FOREIGN KEY (company_id, tax_year, country_code, edition_version, previous_version)
                REFERENCES income_tax_allocation_revision
                    (company_id, tax_year, country_code, edition_version, version)
                ON DELETE RESTRICT,
            CHECK (
                (version = 1 AND previous_version IS NULL)
                OR (version > 1 AND previous_version IS NOT NULL AND previous_version = version - 1)
            )
        )
    """)
    op.execute("""
        CREATE TABLE income_tax_allocation_source (
            company_id UUID NOT NULL,
            tax_year INTEGER NOT NULL,
            country_code VARCHAR(2) NOT NULL,
            edition_version VARCHAR(64) NOT NULL,
            version INTEGER NOT NULL,
            source_id VARCHAR(130) NOT NULL,
            recognized_amount NUMERIC(18,3) NOT NULL CHECK (
                recognized_amount <> 'NaN' AND recognized_amount = trunc(recognized_amount, 2)
            ),
            source_basis VARCHAR(64) NOT NULL CHECK (source_basis ~ '^[0-9a-f]{64}$'),
            previous_mode TEXT NOT NULL CHECK (
                previous_mode IN ('automatic', 'manual', 'unassigned')
            ),
            previous_can_restore_automatic BOOLEAN NOT NULL,
            source_snapshot JSONB NOT NULL CHECK (
                jsonb_typeof(source_snapshot) = 'object'
                AND source_snapshot ? 'id' AND source_snapshot->>'id' = source_id
            ),
            PRIMARY KEY (company_id, tax_year, country_code, edition_version, version, source_id),
            CONSTRAINT fk_income_tax_allocation_revision
                FOREIGN KEY (company_id, tax_year, country_code, edition_version, version)
                REFERENCES income_tax_allocation_revision
                    (company_id, tax_year, country_code, edition_version, version)
                ON DELETE RESTRICT
        )
    """)
    op.execute("""
        CREATE INDEX ix_income_tax_allocation_latest_source ON income_tax_allocation_source
            (company_id, tax_year, country_code, edition_version, source_id, version DESC)
    """)
    op.execute("""
        CREATE TABLE income_tax_allocation_split (
            company_id UUID NOT NULL,
            tax_year INTEGER NOT NULL,
            country_code VARCHAR(2) NOT NULL,
            edition_version VARCHAR(64) NOT NULL,
            version INTEGER NOT NULL,
            source_id VARCHAR(130) NOT NULL,
            is_previous BOOLEAN NOT NULL,
            row_id VARCHAR(100) NOT NULL,
            amount NUMERIC(18,3) NOT NULL CHECK (amount <> 'NaN' AND amount = trunc(amount, 2)),
            PRIMARY KEY
                (company_id, tax_year, country_code, edition_version, version, source_id,
                 is_previous, row_id),
            CONSTRAINT fk_income_tax_allocation_source
                FOREIGN KEY (company_id, tax_year, country_code, edition_version, version,
                             source_id)
                REFERENCES income_tax_allocation_source
                    (company_id, tax_year, country_code, edition_version, version, source_id)
                ON DELETE RESTRICT
        )
    """)
    op.execute("""
        CREATE TABLE income_tax_supplement (
            company_id UUID NOT NULL,
            tax_year INTEGER NOT NULL,
            country_code VARCHAR(2) NOT NULL,
            edition_version VARCHAR(64) NOT NULL,
            version INTEGER NOT NULL,
            row_id VARCHAR(100) NOT NULL,
            previous_kind VARCHAR(20),
            previous_amount NUMERIC(18,3),
            previous_source_reference TEXT,
            kind VARCHAR(20),
            amount NUMERIC(18,3),
            source_reference TEXT,
            CHECK (
                (previous_kind IS NULL AND previous_source_reference IS NULL
                 AND previous_amount IS NULL)
                OR (
                    previous_kind IS NOT NULL AND previous_source_reference IS NOT NULL
                    AND length(trim(previous_source_reference)) > 0
                    AND (
                        (previous_kind = 'not_applicable' AND previous_amount IS NULL)
                        OR (
                            previous_kind = 'amount' AND previous_amount IS NOT NULL
                            AND previous_amount <> 'NaN'
                            AND previous_amount = trunc(previous_amount, 2)
                        )
                    )
                )
            ),
            CHECK (
                (kind IS NULL AND source_reference IS NULL AND amount IS NULL)
                OR (
                    kind IS NOT NULL AND source_reference IS NOT NULL
                    AND length(trim(source_reference)) > 0
                    AND (
                        (kind = 'not_applicable' AND amount IS NULL)
                        OR (
                            kind = 'amount' AND amount IS NOT NULL
                            AND amount <> 'NaN' AND amount = trunc(amount, 2)
                        )
                    )
                )
            ),
            CHECK (ROW(previous_kind, previous_amount, previous_source_reference)
                   IS DISTINCT FROM ROW(kind, amount, source_reference)),
            PRIMARY KEY (company_id, tax_year, country_code, edition_version, version, row_id),
            CONSTRAINT fk_income_tax_supplement_revision
                FOREIGN KEY (company_id, tax_year, country_code, edition_version, version)
                REFERENCES income_tax_allocation_revision
                    (company_id, tax_year, country_code, edition_version, version)
                ON DELETE RESTRICT
        )
    """)
    op.execute("""
        CREATE INDEX ix_income_tax_supplement_latest ON income_tax_supplement
            (company_id, tax_year, country_code, edition_version, row_id, version DESC)
    """)

    app_user = get_settings().postgres_app_user
    if not app_user:
        raise ValueError("POSTGRES_APP_USER must be configured")
    role = dialect().identifier_preparer.quote_identifier(app_user)
    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_company_isolation ON {table} USING "
            "(company_id = NULLIF(current_setting('jai.company_id', true), '')::uuid) "
            "WITH CHECK (company_id = NULLIF(current_setting('jai.company_id', true), '')::uuid)"
        )
        op.execute(f"REVOKE UPDATE, DELETE ON {table} FROM {role}")
        op.execute(f"GRANT SELECT, INSERT ON {table} TO {role}")
        op.execute(
            f"CREATE TRIGGER trg_{table}_immutable BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION jai_bank_record_immutable()"
        )


def downgrade() -> None:
    for table in reversed(_TABLES):
        op.drop_table(table)
