"""M22 Step 5 append-only bank classification batch audit.

Revision ID: 0077
Revises: 0076
"""

from collections.abc import Sequence

from sqlalchemy.dialects.postgresql import dialect

from alembic import op
from jai.config import get_settings

revision: str = "0077"
down_revision: str | None = "0076"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("bank_batch_command", "bank_batch_item")


def _runtime_role() -> str:
    return dialect().identifier_preparer.quote_identifier(get_settings().postgres_app_user)


def upgrade() -> None:
    op.execute("""
        CREATE TABLE bank_batch_command (
            company_id UUID NOT NULL REFERENCES company(id) ON DELETE RESTRICT,
            command_id UUID NOT NULL,
            actor_id UUID NOT NULL,
            action TEXT NOT NULL CHECK (action = 'classify_only'),
            reason TEXT NOT NULL CHECK (reason ~ '[^[:space:]]'),
            payload_digest TEXT NOT NULL CHECK (payload_digest ~ '^[0-9a-f]{64}$'),
            recorded_at TIMESTAMPTZ NOT NULL,
            receipt JSONB NOT NULL,
            PRIMARY KEY (company_id, command_id)
        )
    """)
    op.execute("""
        CREATE TABLE bank_batch_item (
            company_id UUID NOT NULL,
            command_id UUID NOT NULL,
            entry_id UUID NOT NULL,
            classification_version INTEGER NOT NULL,
            basis_digest TEXT NOT NULL CHECK (basis_digest ~ '^[0-9a-f]{64}$'),
            PRIMARY KEY (company_id, command_id, entry_id),
            CONSTRAINT uq_bank_batch_classification
                UNIQUE (company_id, entry_id, classification_version),
            CONSTRAINT fk_bank_batch_item_command FOREIGN KEY (company_id, command_id)
                REFERENCES bank_batch_command(company_id, command_id) ON DELETE RESTRICT,
            CONSTRAINT fk_bank_batch_item_classification
                FOREIGN KEY (company_id, entry_id, classification_version)
                REFERENCES bank_classification_revision(company_id, entry_id, version)
                ON DELETE RESTRICT
        )
    """)
    role = _runtime_role()
    # Row locks require UPDATE on at least one column. The existing immutable
    # trigger still rejects any change to an already posted row.
    op.execute(f"GRANT UPDATE (id) ON bank_posted_entry TO {role}")
    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_company_isolation ON {table} USING "
            "(company_id = NULLIF(current_setting('jai.company_id', true), '')::uuid) "
            "WITH CHECK (company_id = NULLIF(current_setting('jai.company_id', true), '')::uuid)"
        )
        op.execute(f"REVOKE UPDATE, DELETE, TRUNCATE ON {table} FROM {role}")
        op.execute(f"GRANT SELECT, INSERT ON {table} TO {role}")
        op.execute(
            f"CREATE TRIGGER trg_{table}_immutable BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION jai_bank_record_immutable()"
        )
        op.execute(
            f"CREATE TRIGGER trg_{table}_no_truncate BEFORE TRUNCATE ON {table} "
            "FOR EACH STATEMENT EXECUTE FUNCTION jai_bank_record_immutable()"
        )
    op.execute("""
        CREATE TRIGGER trg_bank_batch_command_actor BEFORE INSERT ON bank_batch_command
        FOR EACH ROW EXECUTE FUNCTION jai_book_close_require_company_actor()
    """)
    op.execute("""
        CREATE FUNCTION jai_bank_batch_require_new_command() RETURNS TRIGGER
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM public.bank_batch_command AS command
                WHERE command.company_id = NEW.company_id AND command.command_id = NEW.command_id
                    AND command.xmin = pg_current_xact_id()::xid
            ) THEN
                RAISE EXCEPTION 'bank batch item requires a new command' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER trg_bank_batch_item_new_command BEFORE INSERT ON bank_batch_item
        FOR EACH ROW EXECUTE FUNCTION jai_bank_batch_require_new_command()
    """)


def downgrade() -> None:
    for table in reversed(_TABLES):
        op.drop_table(table)
    op.execute("DROP FUNCTION jai_bank_batch_require_new_command()")
    op.execute(f"REVOKE UPDATE (id) ON bank_posted_entry FROM {_runtime_role()}")
