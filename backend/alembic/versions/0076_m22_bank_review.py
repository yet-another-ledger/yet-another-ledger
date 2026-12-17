"""M22 Step 3 immutable bank review queue revisions.

Revision ID: 0076
Revises: 0075
"""

from collections.abc import Sequence

from sqlalchemy.dialects.postgresql import dialect

from alembic import op
from jai.config import get_settings

revision: str = "0076"
down_revision: str | None = "0075"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_REVISION = "bank_entry_review_revision"
_DOCUMENT = "bank_entry_review_document_entry"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE bank_entry_review_revision (
            company_id UUID NOT NULL,
            entry_id UUID NOT NULL,
            version INTEGER NOT NULL CHECK (version > 0),
            previous_version INTEGER,
            action TEXT NOT NULL CHECK (action IN (
                'defer', 'resume', 'record_reversal', 'require_document', 'resolve_document',
                'classified'
            )),
            reason TEXT NOT NULL CHECK (length(trim(reason)) > 0),
            actor_id UUID NOT NULL,
            changed_at TIMESTAMPTZ NOT NULL,
            classification_version INTEGER NOT NULL CHECK (classification_version >= 0),
            deferred BOOLEAN NOT NULL,
            review_date DATE,
            document_follow_up BOOLEAN NOT NULL,
            reversal_entry_id UUID,
            reversal_explanation TEXT,
            PRIMARY KEY (company_id, entry_id, version),
            CHECK (
                (version = 1 AND previous_version IS NULL)
                OR (version > 1 AND previous_version IS NOT NULL AND previous_version = version - 1)
            ),
            CHECK (deferred OR review_date IS NULL),
            CHECK (reversal_entry_id IS DISTINCT FROM entry_id),
            CHECK ((reversal_entry_id IS NULL) = (reversal_explanation IS NULL)),
            CONSTRAINT fk_bank_review_entry FOREIGN KEY (company_id, entry_id)
                REFERENCES bank_posted_entry(company_id, id) ON DELETE RESTRICT,
            CONSTRAINT fk_bank_review_previous FOREIGN KEY (company_id, entry_id, previous_version)
                REFERENCES bank_entry_review_revision(company_id, entry_id, version)
                ON DELETE RESTRICT,
            CONSTRAINT fk_bank_review_reversal FOREIGN KEY (company_id, reversal_entry_id)
                REFERENCES bank_posted_entry(company_id, id) ON DELETE RESTRICT
        )
    """)
    op.execute("""
        CREATE TABLE bank_entry_review_document_entry (
            company_id UUID NOT NULL,
            entry_id UUID NOT NULL,
            version INTEGER NOT NULL,
            related_entry_id UUID NOT NULL,
            PRIMARY KEY (company_id, entry_id, version, related_entry_id),
            CHECK (entry_id != related_entry_id),
            CONSTRAINT fk_bank_review_document_revision FOREIGN KEY (company_id, entry_id, version)
                REFERENCES bank_entry_review_revision(company_id, entry_id, version)
                ON DELETE RESTRICT,
            CONSTRAINT fk_bank_review_document_entry FOREIGN KEY (company_id, related_entry_id)
                REFERENCES bank_posted_entry(company_id, id) ON DELETE RESTRICT
        )
    """)
    app_user = get_settings().postgres_app_user
    if not app_user:
        raise ValueError("POSTGRES_APP_USER must be configured")
    role = dialect().identifier_preparer.quote_identifier(app_user)
    for table in (_REVISION, _DOCUMENT):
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
    op.execute(
        f"CREATE TRIGGER trg_{_REVISION}_company_actor BEFORE INSERT ON {_REVISION} "
        "FOR EACH ROW EXECUTE FUNCTION jai_book_close_require_company_actor()"
    )


    op.execute("""
        CREATE FUNCTION jai_bank_review_require_new_revision() RETURNS TRIGGER
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM public.bank_entry_review_revision AS revision
                WHERE revision.company_id = NEW.company_id
                    AND revision.entry_id = NEW.entry_id
                    AND revision.version = NEW.version
                    AND revision.xmin = pg_current_xact_id()::xid
            ) THEN
                RAISE EXCEPTION 'bank review evidence requires a new revision'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute(
        f"CREATE TRIGGER trg_{_DOCUMENT}_new_revision BEFORE INSERT ON {_DOCUMENT} "
        "FOR EACH ROW EXECUTE FUNCTION jai_bank_review_require_new_revision()"
    )


def downgrade() -> None:
    op.drop_table(_DOCUMENT)
    op.execute("DROP FUNCTION jai_bank_review_require_new_revision()")
    op.drop_table(_REVISION)
