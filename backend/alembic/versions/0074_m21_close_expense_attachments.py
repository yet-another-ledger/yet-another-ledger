"""M21 Step 15 retain expense receipts by book close version.

Revision ID: 0074
Revises: 0073
"""

from collections.abc import Sequence

from sqlalchemy.dialects.postgresql import dialect

from alembic import op
from jai.config import get_settings

revision: str = "0074"
down_revision: str | None = "0073"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE book_close_expense_attachment (
            company_id UUID NOT NULL,
            book_year_id UUID NOT NULL,
            version INTEGER NOT NULL,
            attachment_id UUID NOT NULL,
            captured_at_close BOOLEAN NOT NULL,
            expense_id UUID NOT NULL,
            receipt_inbox_id UUID,
            storage_key TEXT NOT NULL,
            filename TEXT,
            mime_type TEXT NOT NULL,
            byte_size INTEGER NOT NULL,
            actor_id UUID,
            added_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (company_id, book_year_id, version, attachment_id),
            CONSTRAINT fk_book_close_expense_attachment_version
                FOREIGN KEY (company_id, book_year_id, version)
                REFERENCES book_close_version (company_id, book_year_id, version)
                ON DELETE RESTRICT,
            CONSTRAINT ck_book_close_expense_attachment_supplement
                CHECK (captured_at_close OR (actor_id IS NOT NULL AND receipt_inbox_id IS NULL))
        )
    """)
    op.execute("""
        CREATE INDEX ix_book_close_expense_attachment_storage
        ON book_close_expense_attachment (company_id, storage_key)
    """)
    op.execute("ALTER TABLE book_close_expense_attachment ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE book_close_expense_attachment FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY book_close_expense_attachment_company_isolation
        ON book_close_expense_attachment
        USING (company_id = NULLIF(current_setting('jai.company_id', true), '')::uuid)
        WITH CHECK (company_id = NULLIF(current_setting('jai.company_id', true), '')::uuid)
    """)
    app_user = get_settings().postgres_app_user
    if not app_user:
        raise ValueError("POSTGRES_APP_USER must be configured")
    role = dialect().identifier_preparer.quote_identifier(app_user)
    op.execute(f"REVOKE UPDATE, DELETE ON book_close_expense_attachment FROM {role}")
    op.execute(f"GRANT SELECT, INSERT ON book_close_expense_attachment TO {role}")
    op.execute("""
        CREATE TRIGGER trg_book_close_expense_attachment_immutable
        BEFORE UPDATE OR DELETE ON book_close_expense_attachment
        FOR EACH ROW EXECUTE FUNCTION jai_bank_record_immutable()
    """)
    op.execute("""
        CREATE TRIGGER trg_book_close_expense_attachment_company_actor
        BEFORE INSERT ON book_close_expense_attachment
        FOR EACH ROW WHEN (NOT NEW.captured_at_close)
        EXECUTE FUNCTION jai_book_close_require_company_actor()
    """)


def downgrade() -> None:
    op.drop_table("book_close_expense_attachment")
