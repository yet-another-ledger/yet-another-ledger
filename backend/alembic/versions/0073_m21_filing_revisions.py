"""M21 Step 12 tax-only filing revisions for draft and closed books.

Revision ID: 0073
Revises: 0072
"""

from collections.abc import Sequence

from sqlalchemy.dialects.postgresql import dialect

from alembic import op
from jai.config import get_settings

revision: str = "0073"
down_revision: str | None = "0072"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE income_tax_filing_revision (
            company_id UUID NOT NULL,
            book_year_id UUID NOT NULL,
            version INTEGER NOT NULL CHECK (version > 0),
            previous_version INTEGER,
            close_version INTEGER,
            mode VARCHAR(6) NOT NULL CHECK (mode IN ('draft', 'revise')),
            basis JSONB NOT NULL CHECK (jsonb_typeof(basis) = 'object'),
            previous_basis JSONB CHECK (jsonb_typeof(previous_basis) = 'object'),
            after_inputs JSONB NOT NULL CHECK (jsonb_typeof(after_inputs) = 'array'),
            snapshot JSONB NOT NULL CHECK (jsonb_typeof(snapshot) = 'object'),
            reason TEXT NOT NULL CHECK (length(reason) <= 4000 AND reason ~ '[^[:space:]]'),
            actor_id UUID NOT NULL,
            saved_at TIMESTAMPTZ NOT NULL,
            CONSTRAINT pk_income_tax_filing_revision
                PRIMARY KEY (company_id, book_year_id, version),
            CONSTRAINT fk_filing_book_year FOREIGN KEY (company_id, book_year_id)
                REFERENCES book_year (company_id, id) ON DELETE RESTRICT,
            CONSTRAINT fk_filing_predecessor
                FOREIGN KEY (company_id, book_year_id, previous_version)
                REFERENCES income_tax_filing_revision (company_id, book_year_id, version)
                ON DELETE RESTRICT,
            CONSTRAINT fk_filing_closed_book FOREIGN KEY (company_id, book_year_id, close_version)
                REFERENCES book_close_version (company_id, book_year_id, version)
                ON DELETE RESTRICT,
            CHECK (previous_version IS NOT DISTINCT FROM NULLIF(version - 1, 0)),
            CHECK ((previous_version IS NULL) = (previous_basis IS NULL)),
            CHECK ((close_version IS NULL) = (mode = 'draft')),
            CHECK ((basis ->> 'work_state') IS NOT DISTINCT FROM
                (CASE WHEN mode = 'draft' THEN 'open' ELSE 'closed' END)),
            CHECK ((basis #>> '{book_version,version}') IS NOT DISTINCT FROM close_version::text)
        )
    """)
    op.execute("""
        CREATE FUNCTION jai_require_filing_audit_basis() RETURNS TRIGGER
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM public."user" AS actor
                WHERE actor.id = NEW.actor_id AND actor.company_id = NEW.company_id
            ) THEN
                RAISE EXCEPTION 'filing revision requires a same-company actor'
                    USING ERRCODE = '23514';
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM public.book_year AS books
                WHERE (books.company_id, books.id) = (NEW.company_id, NEW.book_year_id)
                    AND (books.company_id::text, books.id::text, books.year::text) =
                        (NEW.basis #>> '{book_year,company_id}',
                         NEW.basis #>> '{book_year,id}', NEW.basis #>> '{book_year,year}')
                    AND books.year::text = NEW.basis #>> '{edition,year}'
                    AND books.active_close_version IS NOT DISTINCT FROM NEW.close_version
            ) THEN
                RAISE EXCEPTION 'filing revision requires its active book basis and tax year'
                    USING ERRCODE = '23514';
            END IF;
            IF NEW.close_version IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM public.book_close_version AS closed
                WHERE (closed.company_id, closed.book_year_id, closed.version) =
                      (NEW.company_id, NEW.book_year_id, NEW.close_version)
                    AND closed.id::text = NEW.basis #>> '{book_version,id}'
                    AND closed.country_code = NEW.basis #>> '{edition,country_code}'
                    AND closed.edition_version = NEW.basis #>> '{edition,version}'
            ) THEN
                RAISE EXCEPTION 'filing revision requires the captured book and edition'
                    USING ERRCODE = '23514';
            END IF;
            IF NEW.previous_version IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM public.income_tax_filing_revision AS previous
                WHERE (previous.company_id, previous.book_year_id, previous.version) =
                    (NEW.company_id, NEW.book_year_id, NEW.previous_version)
                    AND previous.basis = NEW.previous_basis
                    AND previous.after_inputs = NEW.snapshot -> 'before_inputs'
            ) THEN
                RAISE EXCEPTION 'filing revision must retain preceding basis and decisions'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER trg_filing_audit_basis BEFORE INSERT ON income_tax_filing_revision
            FOR EACH ROW EXECUTE FUNCTION jai_require_filing_audit_basis()
    """)
    op.execute("ALTER TABLE income_tax_filing_revision ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE income_tax_filing_revision FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY income_tax_filing_revision_company_isolation ON income_tax_filing_revision
            USING (company_id = NULLIF(current_setting('jai.company_id', true), '')::uuid)
            WITH CHECK (company_id = NULLIF(current_setting('jai.company_id', true), '')::uuid)
    """)
    app_user = get_settings().postgres_app_user
    if not app_user:
        raise ValueError("POSTGRES_APP_USER must be configured")
    role = dialect().identifier_preparer.quote_identifier(app_user)
    op.execute(f"REVOKE UPDATE, DELETE ON income_tax_filing_revision FROM {role}")
    op.execute(f"GRANT SELECT, INSERT ON income_tax_filing_revision TO {role}")
    op.execute("""
        CREATE TRIGGER trg_filing_revision_immutable
            BEFORE UPDATE OR DELETE ON income_tax_filing_revision
            FOR EACH ROW EXECUTE FUNCTION jai_bank_record_immutable()
    """)


def downgrade() -> None:
    op.drop_table("income_tax_filing_revision")
    op.execute("DROP FUNCTION jai_require_filing_audit_basis()")
