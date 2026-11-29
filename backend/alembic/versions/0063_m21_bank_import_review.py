"""M21 Step 2 bank statement originals and append-only review.

Revision ID: 0063
Revises: 0062
"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy.dialects.postgresql import dialect

from alembic import op
from jai.config import get_settings

revision: str = "0063"
down_revision: str | None = "0062"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = (
    "bank_import",
    "bank_import_file",
    "bank_import_revision",
    "bank_import_statement_revision",
)


def upgrade() -> None:
    op.execute("""
      CREATE TABLE bank_import (
        id UUID PRIMARY KEY,
        company_id UUID NOT NULL REFERENCES company(id) ON DELETE RESTRICT,
        source_id UUID,
        sha256 TEXT NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
        created_by UUID NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT uq_bank_import_company_id UNIQUE (company_id, id),
        CONSTRAINT uq_bank_import_digest UNIQUE (company_id, sha256),
        CONSTRAINT fk_bank_import_source FOREIGN KEY (company_id, source_id)
          REFERENCES bank_source(company_id, id) ON DELETE RESTRICT
      )
    """)
    op.execute("""
      CREATE TABLE bank_import_file (
        import_id UUID PRIMARY KEY,
        company_id UUID NOT NULL,
        id UUID NOT NULL UNIQUE,
        filename TEXT NOT NULL,
        format TEXT NOT NULL CHECK (format IN ('CAMT','CSV','PDF')),
        content_type TEXT NOT NULL,
        size_bytes INTEGER NOT NULL CHECK (size_bytes > 0),
        storage_key TEXT NOT NULL UNIQUE,
        CONSTRAINT fk_bank_import_file_import FOREIGN KEY (company_id, import_id)
          REFERENCES bank_import(company_id, id) ON DELETE RESTRICT
      )
    """)
    op.execute("""
      CREATE TABLE bank_import_revision (
        company_id UUID NOT NULL,
        import_id UUID NOT NULL,
        version INTEGER NOT NULL CHECK (version > 0),
        statement_count INTEGER NOT NULL CHECK (statement_count >= 0),
        operation TEXT NOT NULL CHECK (operation IN
          ('UPLOAD','EXTRACTION','OWNER_REVISION','DISCARD')),
        status TEXT NOT NULL CHECK (status IN
          ('PENDING_EXTRACTION','NEEDS_REVIEW','READY','CONFIRMED','DISCARDED')),
        completeness TEXT NOT NULL CHECK (completeness IN ('PENDING','INCOMPLETE','COMPLETE')),
        diagnostics JSONB NOT NULL CHECK (jsonb_typeof(diagnostics) = 'array'),
        reason TEXT CHECK (length(trim(reason)) > 0),
        actor_id UUID,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (company_id, import_id, version),
        CONSTRAINT fk_bank_import_revision_import FOREIGN KEY (company_id, import_id)
          REFERENCES bank_import(company_id, id) ON DELETE RESTRICT
      )
    """)
    op.execute("""
      CREATE TABLE bank_import_statement_revision (
        company_id UUID NOT NULL,
        import_id UUID NOT NULL,
        version INTEGER NOT NULL,
        statement_id UUID NOT NULL,
        position INTEGER NOT NULL CHECK (position >= 0),
        source_id UUID,
        observations JSONB NOT NULL CHECK (jsonb_typeof(observations) = 'object'),
        PRIMARY KEY (company_id, import_id, version, statement_id),
        CONSTRAINT uq_bank_import_statement_order
          UNIQUE (company_id, import_id, version, position),
        CONSTRAINT fk_bank_import_statement_revision FOREIGN KEY (company_id, import_id, version)
          REFERENCES bank_import_revision(company_id, import_id, version) ON DELETE RESTRICT,
        CONSTRAINT fk_bank_import_statement_source FOREIGN KEY (company_id, source_id)
          REFERENCES bank_source(company_id, id) ON DELETE RESTRICT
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

    # The import is a lock target for serializing review revisions. The trigger
    # still rejects an UPDATE even when the role has column privileges.
    op.execute(f"GRANT UPDATE (id) ON bank_import TO {role}")

    # Unique positions in [0, statement_count) fill every slot once the
    # deferred count check succeeds. A later insert has no free position.
    op.execute("""
      CREATE FUNCTION jai_bank_import_check_statement_position() RETURNS trigger
      LANGUAGE plpgsql
      SET search_path TO pg_catalog, pg_temp
      AS $$
      BEGIN
        IF NOT EXISTS (
          SELECT 1 FROM public.bank_import_revision
          WHERE company_id = NEW.company_id AND import_id = NEW.import_id
            AND version = NEW.version AND NEW.position < statement_count
        ) THEN
          RAISE EXCEPTION 'bank import statement position exceeds declared count'
            USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
      END;
      $$
    """)
    op.execute("""
      CREATE TRIGGER trg_bank_import_check_statement_position
      AFTER INSERT ON bank_import_statement_revision
      FOR EACH ROW EXECUTE FUNCTION jai_bank_import_check_statement_position()
    """)
    # The active tenant can change after INSERT. Use the triggering row's
    # tenant for this check, with the caller's setting restored on return.
    op.execute("""
      CREATE FUNCTION jai_bank_import_check_statement_count() RETURNS trigger
      LANGUAGE plpgsql
      SET search_path TO pg_catalog, pg_temp
      AS $$
      DECLARE
        previous_company TEXT := current_setting('jai.company_id', true);
        actual_count BIGINT;
      BEGIN
        PERFORM set_config('jai.company_id', NEW.company_id::text, true);
        SELECT count(*) INTO actual_count
          FROM public.bank_import_statement_revision
          WHERE company_id = NEW.company_id AND import_id = NEW.import_id
            AND version = NEW.version;
        PERFORM set_config('jai.company_id', coalesce(previous_company, ''), true);
        IF NEW.statement_count <> actual_count THEN
          RAISE EXCEPTION 'bank import revision must contain its declared statement count'
            USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
      END;
      $$
    """)
    op.execute("""
      CREATE CONSTRAINT TRIGGER trg_bank_import_check_statement_count
      AFTER INSERT ON bank_import_revision
      DEFERRABLE INITIALLY DEFERRED
      FOR EACH ROW EXECUTE FUNCTION jai_bank_import_check_statement_count()
    """)


def downgrade() -> None:
    for table in reversed(_TABLES):
        op.drop_table(table)
    op.execute("DROP FUNCTION jai_bank_import_check_statement_count()")
    op.execute("DROP FUNCTION jai_bank_import_check_statement_position()")
