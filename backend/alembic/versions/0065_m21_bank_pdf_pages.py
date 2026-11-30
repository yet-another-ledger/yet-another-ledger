"""M21 Step 5 bank PDF page snapshots and fallback attempts.

Revision ID: 0065
Revises: 0064
"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy.dialects.postgresql import dialect

from alembic import op
from jai.config import get_settings

revision: str = "0065"
down_revision: str | None = "0064"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
      ALTER TABLE bank_import_revision ADD COLUMN pdf_preview JSONB
        CHECK (jsonb_typeof(pdf_preview) = 'object')
    """)
    op.execute("""
      CREATE TABLE bank_pdf_page_attempt (
        id UUID PRIMARY KEY,
        company_id UUID NOT NULL,
        import_id UUID NOT NULL,
        review_version INTEGER NOT NULL,
        page_number INTEGER NOT NULL CHECK (page_number > 0),
        trigger TEXT NOT NULL CHECK (trigger IN ('AUTOMATIC', 'RETRY')),
        actor_id UUID NOT NULL,
        started_at TIMESTAMPTZ NOT NULL,
        finished_at TIMESTAMPTZ,
        outcome TEXT CHECK (outcome IN (
          'SUMMARY_ONLY', 'EMPTY', 'SUGGESTED', 'PROVIDER_UNAVAILABLE', 'TIMEOUT', 'PROVIDER_ERROR',
          'INVALID_SUGGESTION', 'PAGE_UNREADABLE', 'FALLBACK_DISABLED', 'STALE', 'ABANDONED'
        )),
        CHECK ((finished_at IS NULL) = (outcome IS NULL)),
        CHECK (finished_at IS NULL OR finished_at >= started_at),
        CONSTRAINT fk_bank_pdf_page_attempt_review
          FOREIGN KEY (company_id, import_id, review_version)
          REFERENCES bank_import_revision(company_id, import_id, version) ON DELETE RESTRICT
      )
    """)
    op.execute("""
      CREATE UNIQUE INDEX uq_bank_pdf_page_attempt_active
      ON bank_pdf_page_attempt(company_id, import_id, review_version, page_number)
      WHERE finished_at IS NULL
    """)
    app_user = get_settings().postgres_app_user
    if not app_user:
        raise ValueError("POSTGRES_APP_USER must be configured")
    role = dialect().identifier_preparer.quote_identifier(app_user)
    op.execute("ALTER TABLE bank_pdf_page_attempt ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE bank_pdf_page_attempt FORCE ROW LEVEL SECURITY")
    op.execute("""
      CREATE POLICY bank_pdf_page_attempt_company_isolation ON bank_pdf_page_attempt
        USING (company_id = NULLIF(current_setting('jai.company_id', true), '')::uuid)
        WITH CHECK (company_id = NULLIF(current_setting('jai.company_id', true), '')::uuid)
    """)
    op.execute(f"REVOKE UPDATE, DELETE ON bank_pdf_page_attempt FROM {role}")
    op.execute(
        f"GRANT SELECT, INSERT, UPDATE (finished_at, outcome) ON bank_pdf_page_attempt TO {role}"
    )
    op.execute("""
      CREATE FUNCTION jai_bank_pdf_finish_attempt() RETURNS trigger
      LANGUAGE plpgsql
      SET search_path TO pg_catalog, pg_temp
      AS $$
      BEGIN
        IF TG_OP = 'DELETE' THEN
          RAISE EXCEPTION 'bank PDF attempt cannot be deleted'
            USING ERRCODE = '23514';
        END IF;
        IF ROW(NEW.id, NEW.company_id, NEW.import_id, NEW.review_version, NEW.page_number,
               NEW.trigger, NEW.actor_id, NEW.started_at)
           IS DISTINCT FROM
           ROW(OLD.id, OLD.company_id, OLD.import_id, OLD.review_version, OLD.page_number,
               OLD.trigger, OLD.actor_id, OLD.started_at) THEN
          RAISE EXCEPTION 'bank PDF attempt identity cannot be changed'
            USING ERRCODE = '23514';
        END IF;
        IF OLD.finished_at IS NOT NULL OR NEW.finished_at IS NULL THEN
          RAISE EXCEPTION 'bank PDF attempt can be finalized once'
            USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
      END;
      $$
    """)
    op.execute("""
      CREATE TRIGGER trg_bank_pdf_finish_attempt BEFORE UPDATE OR DELETE ON bank_pdf_page_attempt
      FOR EACH ROW EXECUTE FUNCTION jai_bank_pdf_finish_attempt()
    """)


def downgrade() -> None:
    op.drop_table("bank_pdf_page_attempt")
    op.execute("DROP FUNCTION jai_bank_pdf_finish_attempt()")
    op.drop_column("bank_import_revision", "pdf_preview")
