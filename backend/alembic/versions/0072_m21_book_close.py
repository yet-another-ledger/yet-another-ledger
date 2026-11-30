"""M21 Step 11 immutable calendar book versions and later evidence.

Revision ID: 0072
Revises: 0071
"""

from collections.abc import Sequence

from sqlalchemy.dialects.postgresql import dialect

from alembic import op
from jai.config import get_settings

revision: str = "0072"
down_revision: str | None = "0071"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _app_role() -> str:
    app_user = get_settings().postgres_app_user
    if not app_user:
        raise ValueError("POSTGRES_APP_USER must be configured")
    return dialect().identifier_preparer.quote_identifier(app_user)


def upgrade() -> None:
    for table in ("bank_opening", "bank_opening_revision"):
        op.execute(f"""
            ALTER TABLE {table}
            ADD COLUMN account_closed_on DATE,
            ADD COLUMN account_closure_reference TEXT,
            ADD CONSTRAINT ck_{table}_account_closure CHECK (
                (account_closed_on IS NULL AND account_closure_reference IS NULL)
                OR (account_closed_on IS NOT NULL AND account_closed_on >= opening_date
                    AND account_closure_reference IS NOT NULL
                    AND account_closure_reference ~ '[^[:space:]]')
            )
        """)
    op.execute("""
        CREATE TABLE book_close_version (
            company_id UUID NOT NULL,
            book_year_id UUID NOT NULL,
            version INTEGER NOT NULL CHECK (version > 0),
            id UUID NOT NULL UNIQUE,
            actor_id UUID NOT NULL,
            closed_at TIMESTAMPTZ NOT NULL,
            basis_version VARCHAR(64) NOT NULL CHECK (basis_version ~ '^[0-9a-f]{64}$'),
            country_code VARCHAR(2) CHECK (country_code ~ '^[A-Z]{2}$'),
            availability VARCHAR(32) NOT NULL CHECK (
                availability IN ('supported', 'missing_country', 'unsupported_country',
                                 'unavailable_year')
            ),
            availability_key TEXT NOT NULL,
            edition_version VARCHAR(64),
            payload JSONB NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
            PRIMARY KEY (company_id, book_year_id, version),
            CONSTRAINT fk_book_close_year FOREIGN KEY (company_id, book_year_id)
                REFERENCES book_year (company_id, id) ON DELETE RESTRICT,
            CHECK ((availability = 'supported') = (edition_version IS NOT NULL)),
            CHECK ((availability = 'missing_country') = (country_code IS NULL))
        )
    """)
    op.execute("""
        ALTER TABLE book_year
        ADD COLUMN active_close_version INTEGER,
        ADD COLUMN close_version_counter INTEGER NOT NULL DEFAULT 0
            CHECK (close_version_counter >= 0),
        ADD CHECK (active_close_version IS NULL OR active_close_version = close_version_counter),
        ADD CONSTRAINT fk_book_year_active_close
            FOREIGN KEY (company_id, id, active_close_version)
            REFERENCES book_close_version (company_id, book_year_id, version) ON DELETE RESTRICT
    """)
    op.execute("""
        CREATE TABLE book_close_evidence (
            company_id UUID NOT NULL,
            book_year_id UUID NOT NULL,
            version INTEGER NOT NULL,
            id UUID NOT NULL,
            kind VARCHAR(16) NOT NULL,
            actor_id UUID NOT NULL,
            added_at TIMESTAMPTZ NOT NULL,
            reference TEXT NOT NULL CHECK (length(trim(reference)) BETWEEN 1 AND 4000),
            reason TEXT NOT NULL CHECK (length(trim(reason)) BETWEEN 1 AND 4000),
            import_id UUID,
            import_revision INTEGER,
            entry_id UUID,
            link_revision INTEGER,
            PRIMARY KEY (company_id, book_year_id, version, id),
            CONSTRAINT fk_book_close_evidence_version
                FOREIGN KEY (company_id, book_year_id, version)
                REFERENCES book_close_version (company_id, book_year_id, version)
                ON DELETE RESTRICT,
            CONSTRAINT fk_book_close_evidence_import_revision
                FOREIGN KEY (company_id, import_id, import_revision)
                REFERENCES bank_import_revision (company_id, import_id, version)
                ON DELETE RESTRICT,
            CONSTRAINT fk_book_close_evidence_link_revision
                FOREIGN KEY (company_id, entry_id, link_revision)
                REFERENCES bank_business_link_revision (company_id, entry_id, version)
                ON DELETE RESTRICT,
            CHECK (
                (kind = 'original' AND import_id IS NOT NULL AND import_revision IS NOT NULL
                    AND entry_id IS NULL AND link_revision IS NULL)
                OR
                (kind = 'trace_link' AND import_id IS NULL AND import_revision IS NULL
                    AND entry_id IS NOT NULL AND link_revision IS NOT NULL)
            )
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX uq_book_close_evidence_original ON book_close_evidence
            (company_id, book_year_id, version, import_id)
            WHERE kind = 'original'
    """)
    op.execute("""
        CREATE UNIQUE INDEX uq_book_close_evidence_trace ON book_close_evidence
            (company_id, book_year_id, version, entry_id, link_revision)
            WHERE kind = 'trace_link'
    """)
    op.execute("""
        CREATE FUNCTION jai_book_close_require_company_actor() RETURNS TRIGGER
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM public."user" AS actor
                WHERE actor.id = NEW.actor_id AND actor.company_id = NEW.company_id
            ) THEN
                RAISE EXCEPTION 'book close audit requires a same-company actor'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER trg_book_close_version_company_actor
            BEFORE INSERT ON book_close_version FOR EACH ROW
            EXECUTE FUNCTION jai_book_close_require_company_actor()
    """)
    op.execute("""
        CREATE TRIGGER trg_book_close_evidence_company_actor
            BEFORE INSERT ON book_close_evidence FOR EACH ROW
            EXECUTE FUNCTION jai_book_close_require_company_actor()
    """)
    op.execute("""
        CREATE FUNCTION jai_book_close_require_later_evidence() RETURNS TRIGGER
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM public.book_close_version AS closed
                WHERE (closed.company_id, closed.book_year_id, closed.version) =
                      (NEW.company_id, NEW.book_year_id, NEW.version)
                    AND closed.closed_at < NEW.added_at
            ) THEN
                RAISE EXCEPTION 'supplemental evidence must follow its close version'
                    USING ERRCODE = '23514';
            END IF;
            IF NEW.kind = 'trace_link' AND NOT EXISTS (
                SELECT 1 FROM public.book_close_version AS closed
                CROSS JOIN LATERAL jsonb_array_elements(
                    closed.payload #> '{at_close_evidence,bank_entries}'
                ) AS entry(fact)
                WHERE (closed.company_id, closed.book_year_id, closed.version) =
                      (NEW.company_id, NEW.book_year_id, NEW.version)
                    AND entry.fact ->> 'entry_id' = NEW.entry_id::text
                    AND NEW.link_revision > COALESCE((entry.fact ->> 'link_version')::integer, 0)
            ) THEN
                RAISE EXCEPTION 'supplemental trace link requires a captured bank entry'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER trg_book_close_evidence_after_close
            BEFORE INSERT ON book_close_evidence FOR EACH ROW
            EXECUTE FUNCTION jai_book_close_require_later_evidence()
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION jai_book_year_lock_currency()
        RETURNS TRIGGER LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'UPDATE'
                AND (OLD.company_id, OLD.id, OLD.year) = (NEW.company_id, NEW.id, NEW.year)
                AND (
                    OLD.currency IS NOT DISTINCT FROM NEW.currency
                    OR (OLD.currency IS NULL AND NEW.currency IS NOT NULL)
                )
                AND NEW.close_version_counter BETWEEN OLD.close_version_counter
                    AND OLD.close_version_counter + 1 THEN
                RETURN NEW;
            END IF;
            RAISE EXCEPTION 'book_year identity and established currency are immutable';
        END;
        $$
    """)
    role = _app_role()
    op.execute(f"GRANT UPDATE (active_close_version, close_version_counter) ON book_year TO {role}")
    for table in ("book_close_version", "book_close_evidence"):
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
    role = _app_role()
    op.execute(
        f"REVOKE UPDATE (active_close_version, close_version_counter) ON book_year FROM {role}"
    )
    op.execute(
        "ALTER TABLE book_year DROP COLUMN active_close_version, DROP COLUMN close_version_counter"
    )
    op.drop_table("book_close_evidence")
    op.drop_table("book_close_version")
    op.execute("DROP FUNCTION jai_book_close_require_later_evidence()")
    op.execute("DROP FUNCTION jai_book_close_require_company_actor()")
    for table in ("bank_opening_revision", "bank_opening"):
        op.execute(f"""
            ALTER TABLE {table}
            DROP COLUMN account_closed_on,
            DROP COLUMN account_closure_reference
        """)
    op.execute("""
        CREATE OR REPLACE FUNCTION jai_book_year_lock_currency()
        RETURNS TRIGGER LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'UPDATE' AND OLD.currency IS NULL AND NEW.currency IS NOT NULL
                AND (OLD.company_id, OLD.id, OLD.year) = (NEW.company_id, NEW.id, NEW.year) THEN
                RETURN NEW;
            END IF;
            RAISE EXCEPTION 'book_year is immutable once its currency is established';
        END;
        $$
    """)
