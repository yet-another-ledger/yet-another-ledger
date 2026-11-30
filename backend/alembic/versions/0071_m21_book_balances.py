"""M21 Step 10 company book years and append-only book balance inputs.

Revision ID: 0071
Revises: 0070
"""

from collections.abc import Sequence

from sqlalchemy.dialects.postgresql import dialect

from alembic import op
from jai.config import get_settings

revision: str = "0071"
down_revision: str | None = "0070"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = (
    "book_year", "book_supplement_revision", "book_supplement_decision",
    "book_supplement_bank_allocation",
)


def _decision_shape(prefix: str = "") -> str:
    kind, mode, amount, basis, source = (
        f"{prefix}{field}" for field in (
            "kind", "mode", "amount", "basis", "source_reference"
        )
    )
    return f"""
        (
            ({kind} IS NULL AND {mode} IS NULL AND {amount} IS NULL
                AND {basis} IS NULL AND {source} IS NULL)
            OR (
                {kind} IS NOT NULL AND {basis} IS NOT NULL AND {source} IS NOT NULL
                AND length(trim({basis})) BETWEEN 1 AND 4000
                AND length(trim({source})) BETWEEN 1 AND 4000
                AND (
                    ({kind} = 'not_applicable' AND {mode} IS NULL AND {amount} IS NULL)
                    OR (
                        {kind} = 'amount' AND {mode} IS NOT NULL
                        AND {mode} IN ('additional', 'documented_balance')
                        AND {amount} IS NOT NULL AND {amount} <> 'NaN'
                        AND {amount} = trunc({amount}, 2)
                    )
                )
            )
        )
    """


def upgrade() -> None:
    for table in ("bank_opening", "bank_opening_revision"):
        op.execute(f"ALTER TABLE {table} ADD COLUMN account_opened_on DATE")
        op.execute(f"ALTER TABLE {table} ADD CHECK (account_opened_on <= opening_date)")
    op.execute("""
        CREATE TABLE book_year (
            company_id UUID NOT NULL REFERENCES company(id) ON DELETE RESTRICT,
            id UUID NOT NULL,
            year INTEGER NOT NULL CHECK (year BETWEEN 2000 AND 2100),
            currency VARCHAR(3) CHECK (currency ~ '^[A-Z]{3}$'),
            PRIMARY KEY (company_id, id),
            CONSTRAINT uq_book_year_company_year UNIQUE (company_id, year)
        )
    """)
    op.execute("""
        CREATE TABLE book_supplement_revision (
            company_id UUID NOT NULL,
            book_year_id UUID NOT NULL,
            version INTEGER NOT NULL CHECK (version > 0),
            previous_version INTEGER,
            basis_version VARCHAR(64) NOT NULL CHECK (basis_version ~ '^[0-9a-f]{64}$'),
            opening_provenance JSONB NOT NULL CHECK (jsonb_typeof(opening_provenance) = 'object'),
            reason TEXT NOT NULL CHECK (length(trim(reason)) > 0),
            actor_id UUID NOT NULL,
            saved_at TIMESTAMPTZ NOT NULL,
            creation_transaction xid8 NOT NULL,
            creation_transaction_started_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (company_id, book_year_id, version),
            FOREIGN KEY (company_id, book_year_id) REFERENCES book_year (company_id, id)
                ON DELETE RESTRICT,
            FOREIGN KEY (company_id, book_year_id, previous_version)
                REFERENCES book_supplement_revision (company_id, book_year_id, version)
                ON DELETE RESTRICT,
            CHECK (
                (version = 1 AND previous_version IS NULL)
                OR (version > 1 AND previous_version IS NOT NULL AND previous_version = version - 1)
            )
        )
    """)
    op.execute(f"""
        CREATE TABLE book_supplement_decision (
            company_id UUID NOT NULL,
            book_year_id UUID NOT NULL,
            version INTEGER NOT NULL,
            row_id VARCHAR(32) NOT NULL,
            position VARCHAR(8) NOT NULL,
            previous_kind VARCHAR(16),
            previous_mode VARCHAR(20),
            previous_amount NUMERIC(18,3),
            previous_basis TEXT,
            previous_source_reference TEXT,
            previous_value NUMERIC,
            previous_book_year_id UUID,
            previous_revision_version INTEGER,
            previous_revision_position VARCHAR(8),
            kind VARCHAR(16),
            mode VARCHAR(20),
            amount NUMERIC(18,3),
            basis TEXT,
            source_reference TEXT,
            effective_value NUMERIC,
            effective_book_year_id UUID,
            effective_revision_version INTEGER,
            effective_revision_position VARCHAR(8),
            PRIMARY KEY (company_id, book_year_id, version, row_id, position),
            FOREIGN KEY (company_id, book_year_id, version)
                REFERENCES book_supplement_revision (company_id, book_year_id, version)
                ON DELETE RESTRICT,
            FOREIGN KEY (company_id, previous_book_year_id, previous_revision_version,
                         row_id, previous_revision_position)
                REFERENCES book_supplement_decision
                    (company_id, book_year_id, version, row_id, position) ON DELETE RESTRICT,
            FOREIGN KEY (company_id, effective_book_year_id, effective_revision_version,
                         row_id, effective_revision_position)
                REFERENCES book_supplement_decision
                    (company_id, book_year_id, version, row_id, position) ON DELETE RESTRICT,
            CHECK ({_decision_shape("previous_")}),
            CHECK ({_decision_shape()}),
            CHECK (num_nonnulls(previous_book_year_id, previous_revision_version,
                                previous_revision_position) IN (0, 3)),
            CHECK (num_nonnulls(effective_book_year_id, effective_revision_version,
                                effective_revision_position) IN (0, 3)),
            CHECK (
                (position = 'period' AND row_id IN ('owner_contributions', 'owner_drawings'))
                OR (position IN ('opening', 'closing') AND row_id IN (
                    'intangibles', 'equipment', 'financial_assets', 'inventory',
                    'work_in_progress', 'trade_debtors', 'vat_receivable', 'other_receivables',
                    'securities', 'bank', 'cash', 'psp_in_transit', 'capital', 'reserves',
                    'provisions', 'long_term_debt', 'trade_creditors', 'vat_payable',
                    'other_current_debt'
                ))
            )
        )
    """)
    op.execute("""
        CREATE INDEX ix_book_supplement_latest ON book_supplement_decision
            (company_id, book_year_id, position, row_id, version DESC)
    """)
    op.execute("""
        CREATE TABLE book_supplement_bank_allocation (
            company_id UUID NOT NULL,
            book_year_id UUID NOT NULL,
            version INTEGER NOT NULL,
            row_id VARCHAR(32) NOT NULL CHECK (row_id = 'bank'),
            position VARCHAR(8) NOT NULL,
            is_previous BOOLEAN NOT NULL,
            source_id UUID NOT NULL,
            amount NUMERIC(18,3) NOT NULL CHECK (amount <> 'NaN' AND amount = trunc(amount, 2)),
            PRIMARY KEY (
                company_id, book_year_id, version, row_id, position, is_previous, source_id
            ),
            FOREIGN KEY (company_id, book_year_id, version, row_id, position)
                REFERENCES book_supplement_decision
                    (company_id, book_year_id, version, row_id, position) ON DELETE RESTRICT,
            CONSTRAINT fk_book_supplement_bank_allocation_source
                FOREIGN KEY (company_id, source_id)
                REFERENCES bank_source (company_id, id) ON DELETE RESTRICT
        )
    """)
    op.execute("""
        CREATE INDEX ix_book_supplement_bank_allocation_source
            ON book_supplement_bank_allocation (company_id, source_id)
    """)
    op.execute("""
        CREATE FUNCTION jai_book_revision_stamp_transaction() RETURNS TRIGGER
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            NEW.creation_transaction := pg_current_xact_id();
            NEW.creation_transaction_started_at := transaction_timestamp();
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER trg_book_supplement_revision_creation_transaction
            BEFORE INSERT ON book_supplement_revision FOR EACH ROW
            EXECUTE FUNCTION jai_book_revision_stamp_transaction()
    """)
    op.execute("""
        CREATE FUNCTION jai_book_decision_require_new_revision() RETURNS TRIGGER
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            -- The start time distinguishes reused transaction IDs after a logical restore.
            IF NOT EXISTS (
                SELECT 1 FROM public.book_supplement_revision revision
                WHERE (revision.company_id, revision.book_year_id, revision.version) =
                      (NEW.company_id, NEW.book_year_id, NEW.version)
                    AND (revision.creation_transaction, revision.creation_transaction_started_at) =
                        (pg_current_xact_id(), transaction_timestamp())
            ) THEN
                RAISE EXCEPTION 'book decision requires a new supplement revision'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER trg_book_supplement_decision_new_revision
            BEFORE INSERT ON book_supplement_decision FOR EACH ROW
            EXECUTE FUNCTION jai_book_decision_require_new_revision()
    """)
    op.execute("""
        CREATE FUNCTION jai_book_allocation_require_new_decision() RETURNS TRIGGER
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM public.book_supplement_decision decision
                JOIN public.book_supplement_revision revision
                    USING (company_id, book_year_id, version)
                WHERE (decision.company_id, decision.book_year_id, decision.version,
                       decision.row_id, decision.position) =
                      (NEW.company_id, NEW.book_year_id, NEW.version, NEW.row_id, NEW.position)
                    AND (revision.creation_transaction, revision.creation_transaction_started_at) =
                        (pg_current_xact_id(), transaction_timestamp())
                    AND (CASE WHEN NEW.is_previous THEN decision.previous_kind
                              ELSE decision.kind END) = 'amount'
            ) THEN
                RAISE EXCEPTION 'bank allocation requires a new amount decision'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER trg_book_supplement_bank_allocation_new_decision
            BEFORE INSERT ON book_supplement_bank_allocation FOR EACH ROW
            EXECUTE FUNCTION jai_book_allocation_require_new_decision()
    """)
    app_user = get_settings().postgres_app_user
    if not app_user:
        raise ValueError("POSTGRES_APP_USER must be configured")
    role = dialect().identifier_preparer.quote_identifier(app_user)
    op.execute("""
        CREATE FUNCTION jai_book_year_lock_currency() RETURNS TRIGGER LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'UPDATE' AND OLD.currency IS NULL AND NEW.currency IS NOT NULL
                AND (OLD.company_id, OLD.id, OLD.year) = (NEW.company_id, NEW.id, NEW.year) THEN
                RETURN NEW;
            END IF;
            RAISE EXCEPTION 'book_year is immutable once its currency is established';
        END;
        $$
    """)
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
        if table == "book_year":
            op.execute(f"GRANT UPDATE (currency) ON book_year TO {role}")
        statement = (
            "jai_book_year_lock_currency" if table == "book_year" else "jai_bank_record_immutable"
        )
        op.execute(
            f"CREATE TRIGGER trg_{table}_immutable BEFORE UPDATE OR DELETE ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION {statement}()"
        )


def downgrade() -> None:
    for table in reversed(_TABLES):
        op.drop_table(table)
    op.execute("DROP FUNCTION jai_book_year_lock_currency()")
    op.execute("DROP FUNCTION jai_book_allocation_require_new_decision()")
    op.execute("DROP FUNCTION jai_book_decision_require_new_revision()")
    op.execute("DROP FUNCTION jai_book_revision_stamp_transaction()")
    for table in ("bank_opening_revision", "bank_opening"):
        op.execute(f"ALTER TABLE {table} DROP COLUMN account_opened_on")
