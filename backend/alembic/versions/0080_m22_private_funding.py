"""M22 Step 8 versioned private funding resolutions.

Revision ID: 0080
Revises: 0079
"""

from alembic import op

revision = "0080"
down_revision = "0079"
branch_labels = None
depends_on = None

_TABLES = ("private_funding_resolution", "private_funding_coverage")
_KEY = "company_id, expense_id, target_kind, target_id, version"


def upgrade() -> None:
    # The source IDs are audit snapshots. In particular there is no FK to
    # either the expense or its mileage projection.
    op.execute(f"""
        CREATE TABLE private_funding_resolution (
            company_id UUID NOT NULL REFERENCES company(id) ON DELETE RESTRICT,
            expense_id UUID NOT NULL,
            target_kind TEXT NOT NULL
                CHECK (target_kind IN ('BANK', 'MANUAL', 'SUPPLEMENT', 'BANK_PAYMENT')),
            target_id UUID NOT NULL,
            version INTEGER NOT NULL,
            previous_version INTEGER,
            year INTEGER NOT NULL CHECK (year BETWEEN 2000 AND 2100),
            action TEXT NOT NULL CHECK (action IN ('already_recorded', 'separate_events')),
            reason TEXT NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 1000),
            actor_id UUID NOT NULL,
            changed_at TIMESTAMPTZ NOT NULL,
            basis TEXT NOT NULL CHECK (basis ~ '^[0-9a-f]{{64}}$'),
            source_snapshot JSONB NOT NULL,
            target_snapshot JSONB NOT NULL,
            PRIMARY KEY ({_KEY}),
            FOREIGN KEY (company_id, expense_id, target_kind, target_id, previous_version)
                REFERENCES private_funding_resolution ({_KEY}) ON DELETE RESTRICT,
            CHECK ((version = 1 AND previous_version IS NULL) OR
                   (version > 1 AND previous_version IS NOT NULL
                    AND previous_version = version - 1))
        )
    """)
    op.execute(f"""
        CREATE TABLE private_funding_coverage (
            company_id UUID NOT NULL,
            expense_id UUID NOT NULL,
            target_kind TEXT NOT NULL,
            target_id UUID NOT NULL,
            version INTEGER NOT NULL,
            amount NUMERIC(18, 3) NOT NULL CHECK (amount > 0),
            PRIMARY KEY ({_KEY}),
            FOREIGN KEY ({_KEY}) REFERENCES private_funding_resolution ({_KEY}) ON DELETE RESTRICT
        )
    """)
    op.execute("""
        CREATE FUNCTION jai_private_funding_new_coverage() RETURNS TRIGGER
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM public.private_funding_resolution AS resolution
                WHERE resolution.company_id = NEW.company_id
                    AND resolution.expense_id = NEW.expense_id
                    AND resolution.target_kind = NEW.target_kind
                    AND resolution.target_id = NEW.target_id
                    AND resolution.version = NEW.version
                    AND resolution.action = 'already_recorded'
                    AND resolution.xmin = pg_current_xact_id()::xid
            ) THEN
                RAISE EXCEPTION 'coverage requires a new private funding resolution'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER trg_private_funding_coverage_new
        BEFORE INSERT ON private_funding_coverage
        FOR EACH ROW EXECUTE FUNCTION jai_private_funding_new_coverage()
    """)
    op.execute("""
        CREATE TRIGGER trg_private_funding_resolution_actor
        BEFORE INSERT ON private_funding_resolution
        FOR EACH ROW EXECUTE FUNCTION jai_book_close_require_company_actor()
    """)
    # Deployment can re-grant table privileges. Triggers preserve immutability.
    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_company_isolation ON {table} USING "
            "(company_id = NULLIF(current_setting('jai.company_id', true), '')::uuid) "
            "WITH CHECK (company_id = NULLIF(current_setting('jai.company_id', true), '')::uuid)"
        )
        op.execute(
            f"CREATE TRIGGER trg_{table}_immutable BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION jai_bank_record_immutable()"
        )
        op.execute(
            f"CREATE TRIGGER trg_{table}_no_truncate BEFORE TRUNCATE ON {table} "
            "FOR EACH STATEMENT EXECUTE FUNCTION jai_bank_record_immutable()"
        )


def downgrade() -> None:
    # Match the ledger's other audit migrations by rejecting a destructive downgrade.
    op.execute("ALTER TABLE private_funding_resolution NO FORCE ROW LEVEL SECURITY")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM private_funding_resolution) THEN
                RAISE EXCEPTION 'private funding audit revisions exist';
            END IF;
        END $$
    """)
    for table in reversed(_TABLES):
        op.drop_table(table)
    op.execute("DROP FUNCTION jai_private_funding_new_coverage()")
