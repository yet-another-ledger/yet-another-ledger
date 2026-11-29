"""M21 Step 1 company bank sources and append-only openings.

Revision ID: 0062
Revises: 0061
"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy.dialects.postgresql import dialect

from alembic import op
from jai.config import get_settings

revision: str = "0062"
down_revision: str | None = "0061"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("bank_source", "bank_opening", "bank_opening_revision")


def upgrade() -> None:
    op.execute("""
      CREATE TABLE bank_source (
        id UUID PRIMARY KEY,
        company_id UUID NOT NULL REFERENCES company(id) ON DELETE RESTRICT,
        label TEXT NOT NULL CHECK (length(trim(label)) > 0),
        iban TEXT NOT NULL CHECK (iban ~ '^[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}$'),
        currency TEXT NOT NULL CHECK (currency = 'EUR'),
        replaces_source_id UUID CHECK (replaces_source_id <> id),
        created_by UUID NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT uq_bank_source_company_id UNIQUE (company_id, id),
        CONSTRAINT uq_bank_source_iban UNIQUE (company_id, iban),
        CONSTRAINT fk_bank_source_predecessor FOREIGN KEY (company_id, replaces_source_id)
          REFERENCES bank_source(company_id, id) ON DELETE RESTRICT
      )
    """)
    op.execute("""
      CREATE TABLE bank_opening (
        company_id UUID NOT NULL,
        source_id UUID NOT NULL,
        opening_date DATE NOT NULL,
        balance NUMERIC(18,3) NOT NULL CHECK (balance <> 'NaN' AND balance = trunc(balance, 2)),
        reason TEXT CHECK (length(trim(reason)) > 0),
        confirmed_by UUID NOT NULL,
        confirmed_at TIMESTAMPTZ NOT NULL,
        PRIMARY KEY (company_id, source_id),
        CONSTRAINT fk_bank_opening_source FOREIGN KEY (company_id, source_id)
          REFERENCES bank_source(company_id, id) ON DELETE RESTRICT
      )
    """)
    op.execute("""
      CREATE TABLE bank_opening_revision (
        company_id UUID NOT NULL,
        source_id UUID NOT NULL,
        version INTEGER NOT NULL CHECK (version > 1),
        opening_date DATE NOT NULL,
        balance NUMERIC(18,3) NOT NULL CHECK (balance <> 'NaN' AND balance = trunc(balance, 2)),
        reason TEXT NOT NULL CHECK (length(trim(reason)) > 0),
        confirmed_by UUID NOT NULL,
        confirmed_at TIMESTAMPTZ NOT NULL,
        PRIMARY KEY (company_id, source_id, version),
        CONSTRAINT fk_bank_opening_revision_opening FOREIGN KEY (company_id, source_id)
          REFERENCES bank_opening(company_id, source_id) ON DELETE RESTRICT
      )
    """)
    op.execute("""
      CREATE FUNCTION jai_bank_record_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN
        RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
      END $$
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

    # PostgreSQL requires UPDATE on a column for SELECT FOR UPDATE. The trigger still
    # rejects every mutation, including after role reprovisioning grants table privileges.
    op.execute(f"GRANT UPDATE (id) ON bank_source TO {role}")


def downgrade() -> None:
    for table in reversed(_TABLES):
        op.drop_table(table)
    op.execute("DROP FUNCTION jai_bank_record_immutable()")
