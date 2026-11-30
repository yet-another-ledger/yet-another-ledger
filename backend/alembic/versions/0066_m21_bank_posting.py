"""M21 Step 6 atomic bank confirmations and canonical evidence.

Revision ID: 0066
Revises: 0065
"""

from collections.abc import Sequence

from sqlalchemy.dialects.postgresql import dialect

from alembic import op
from jai.config import get_settings

revision: str = "0066"
down_revision: str | None = "0065"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = (
    "bank_import_confirmation",
    "bank_posted_statement",
    "bank_posted_entry",
    "bank_posted_observation",
    "bank_entry_identity",
)


def upgrade() -> None:
    op.execute("""
        ALTER TABLE bank_import_statement_revision
        ADD CONSTRAINT uq_bank_import_statement_review_source
        UNIQUE (company_id, import_id, version, statement_id, source_id)
    """)
    op.execute("""
        CREATE TABLE bank_import_confirmation (
            company_id UUID NOT NULL,
            import_id UUID NOT NULL,
            id UUID NOT NULL UNIQUE,
            review_version INTEGER NOT NULL,
            actor_id UUID NOT NULL,
            confirmed_at TIMESTAMPTZ NOT NULL,
            decisions JSONB NOT NULL CHECK (jsonb_typeof(decisions) = 'array'),
            result JSONB NOT NULL CHECK (jsonb_typeof(result) = 'object'),
            PRIMARY KEY (company_id, import_id),
            UNIQUE (company_id, import_id, review_version),
            CONSTRAINT fk_bank_confirmation_review
                FOREIGN KEY (company_id, import_id, review_version)
                REFERENCES bank_import_revision(company_id, import_id, version) ON DELETE RESTRICT
        )
    """)
    op.execute("""
        CREATE TABLE bank_posted_statement (
            company_id UUID NOT NULL,
            import_id UUID NOT NULL,
            statement_id UUID NOT NULL,
            review_version INTEGER NOT NULL,
            source_id UUID NOT NULL,
            coverage_start DATE NOT NULL,
            coverage_end DATE NOT NULL CHECK (coverage_end >= coverage_start),
            opening_balance NUMERIC(18,3) NOT NULL,
            closing_balance NUMERIC(18,3) NOT NULL,
            PRIMARY KEY (company_id, import_id, statement_id),
            UNIQUE (company_id, import_id, statement_id, source_id),
            CONSTRAINT fk_bank_posted_statement_confirmation
                FOREIGN KEY (company_id, import_id, review_version)
                REFERENCES bank_import_confirmation(company_id, import_id, review_version)
                ON DELETE RESTRICT,
            CONSTRAINT fk_bank_posted_statement_review
                FOREIGN KEY (company_id, import_id, review_version, statement_id, source_id)
                REFERENCES bank_import_statement_revision
                   (company_id, import_id, version, statement_id, source_id) ON DELETE RESTRICT
        )
    """)
    op.execute("""
        CREATE INDEX ix_bank_posted_statement_coverage
        ON bank_posted_statement(company_id, source_id, coverage_start)
    """)
    op.execute("""
        CREATE TABLE bank_posted_entry (
            id UUID PRIMARY KEY,
            company_id UUID NOT NULL,
            source_id UUID NOT NULL,
            amount NUMERIC(18,3) NOT NULL,
            UNIQUE (company_id, source_id, id),
            CONSTRAINT fk_bank_posted_entry_source FOREIGN KEY (company_id, source_id)
                REFERENCES bank_source(company_id, id) ON DELETE RESTRICT
        )
    """)
    op.execute("""
        CREATE TABLE bank_posted_observation (
            company_id UUID NOT NULL,
            import_id UUID NOT NULL,
            statement_id UUID NOT NULL,
            candidate_id UUID NOT NULL,
            source_id UUID NOT NULL,
            entry_id UUID NOT NULL,
            action TEXT NOT NULL CHECK (action IN ('CREATE','MATCH','KEEP_BOTH','LINK_EXISTING')),
            reason TEXT,
            reversal BOOLEAN,
            PRIMARY KEY (company_id, import_id, statement_id, candidate_id),
            UNIQUE (company_id, import_id, statement_id, entry_id),
            CHECK ((action IN ('KEEP_BOTH','LINK_EXISTING')) = (reason IS NOT NULL)),
            CHECK (length(trim(reason)) > 0),
            CONSTRAINT fk_bank_posted_observation_statement
                FOREIGN KEY (company_id, import_id, statement_id, source_id)
                REFERENCES bank_posted_statement(company_id, import_id, statement_id, source_id)
                ON DELETE RESTRICT,
            CONSTRAINT fk_bank_posted_observation_entry
                FOREIGN KEY (company_id, source_id, entry_id)
                REFERENCES bank_posted_entry(company_id, source_id, id) ON DELETE RESTRICT
        )
    """)
    op.execute("""
        CREATE INDEX ix_bank_posted_observation_entry
        ON bank_posted_observation(company_id, source_id, entry_id)
    """)
    op.execute("""
        CREATE TABLE bank_entry_identity (
            company_id UUID NOT NULL,
            source_id UUID NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('ACCT_SVCR_REF','NTRY_REF','TX_ID')),
            value TEXT NOT NULL CHECK (length(value) > 0),
            reversal BOOLEAN NOT NULL,
            entry_id UUID NOT NULL,
            PRIMARY KEY (company_id, source_id, kind, value, reversal),
            UNIQUE (company_id, source_id, entry_id, kind, reversal),
            CONSTRAINT fk_bank_entry_identity_entry
                FOREIGN KEY (company_id, source_id, entry_id)
                REFERENCES bank_posted_entry(company_id, source_id, id) ON DELETE RESTRICT
        )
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
    op.execute("""
        ALTER TABLE bank_import_statement_revision
        DROP CONSTRAINT uq_bank_import_statement_review_source
    """)
