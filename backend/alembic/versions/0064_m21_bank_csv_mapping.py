"""M21 Step 4 append-only approved bank CSV mappings.

Revision ID: 0064
Revises: 0063
"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy.dialects.postgresql import dialect

from alembic import op
from jai.config import get_settings

revision: str = "0064"
down_revision: str | None = "0063"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
      CREATE TABLE bank_csv_mapping_revision (
        company_id UUID NOT NULL,
        source_id UUID NOT NULL,
        version INTEGER NOT NULL CHECK (version > 0),
        mapping JSONB NOT NULL CHECK (jsonb_typeof(mapping) = 'object'),
        approved_by UUID NOT NULL,
        approved_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (company_id, source_id, version),
        CONSTRAINT fk_bank_csv_mapping_source FOREIGN KEY (company_id, source_id)
          REFERENCES bank_source(company_id, id) ON DELETE RESTRICT
      )
    """)
    app_user = get_settings().postgres_app_user
    if not app_user:
        raise ValueError("POSTGRES_APP_USER must be configured")
    role = dialect().identifier_preparer.quote_identifier(app_user)
    op.execute("ALTER TABLE bank_csv_mapping_revision ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE bank_csv_mapping_revision FORCE ROW LEVEL SECURITY")
    op.execute("""
      CREATE POLICY bank_csv_mapping_revision_company_isolation ON bank_csv_mapping_revision
        USING (company_id = NULLIF(current_setting('jai.company_id', true), '')::uuid)
        WITH CHECK (company_id = NULLIF(current_setting('jai.company_id', true), '')::uuid)
    """)
    op.execute(f"REVOKE UPDATE, DELETE ON bank_csv_mapping_revision FROM {role}")
    op.execute(f"GRANT SELECT, INSERT ON bank_csv_mapping_revision TO {role}")
    op.execute("""
      CREATE TRIGGER trg_bank_csv_mapping_revision_immutable
      BEFORE UPDATE OR DELETE ON bank_csv_mapping_revision
      FOR EACH ROW EXECUTE FUNCTION jai_bank_record_immutable()
    """)


def downgrade() -> None:
    op.drop_table("bank_csv_mapping_revision")
