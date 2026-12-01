"""M21 Step 16 accepted book close and reopen commands.

Revision ID: 0075
Revises: 0074
"""

from collections.abc import Sequence

from sqlalchemy.dialects.postgresql import dialect

from alembic import op
from jai.config import get_settings

revision: str = "0075"
down_revision: str | None = "0074"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE book_close_command (
            company_id UUID NOT NULL,
            command_id UUID NOT NULL,
            book_year_id UUID NOT NULL,
            version INTEGER NOT NULL,
            kind VARCHAR(6) NOT NULL,
            actor_id UUID NOT NULL,
            recorded_at TIMESTAMPTZ NOT NULL,
            reason TEXT,
            PRIMARY KEY (company_id, command_id),
            CONSTRAINT fk_book_close_command_version
                FOREIGN KEY (company_id, book_year_id, version)
                REFERENCES book_close_version (company_id, book_year_id, version)
                ON DELETE RESTRICT,
            CONSTRAINT uq_book_close_command_version_kind
                UNIQUE (company_id, book_year_id, version, kind),
            CONSTRAINT ck_book_close_command_kind_reason CHECK (
                (kind = 'close' AND reason IS NULL)
                OR (kind = 'reopen' AND reason IS NOT NULL AND length(reason) <= 4000
                    AND reason ~ '[^[:space:]]')
            )
        )
    """)
    op.execute("ALTER TABLE book_close_command ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE book_close_command FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY book_close_command_company_isolation ON book_close_command
        USING (company_id = NULLIF(current_setting('jai.company_id', true), '')::uuid)
        WITH CHECK (company_id = NULLIF(current_setting('jai.company_id', true), '')::uuid)
    """)
    app_user = get_settings().postgres_app_user
    if not app_user:
        raise ValueError("POSTGRES_APP_USER must be configured")
    role = dialect().identifier_preparer.quote_identifier(app_user)
    op.execute(f"REVOKE UPDATE, DELETE ON book_close_command FROM {role}")
    op.execute(f"GRANT SELECT, INSERT ON book_close_command TO {role}")
    op.execute("""
        CREATE TRIGGER trg_book_close_command_immutable
        BEFORE UPDATE OR DELETE ON book_close_command
        FOR EACH ROW EXECUTE FUNCTION jai_bank_record_immutable()
    """)
    op.execute("""
        CREATE TRIGGER trg_book_close_command_company_actor BEFORE INSERT ON book_close_command
        FOR EACH ROW EXECUTE FUNCTION jai_book_close_require_company_actor()
    """)


def downgrade() -> None:
    op.drop_table("book_close_command")
