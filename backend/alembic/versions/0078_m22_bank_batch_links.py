"""M22 Step 6 joint bank decisions and batch corrections.

Revision ID: 0078
Revises: 0077
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0078"
down_revision: str | None = "0077"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE bank_batch_command
            DROP CONSTRAINT bank_batch_command_action_check,
            ADD COLUMN original_batch_id UUID,
            ADD CONSTRAINT bank_batch_command_action_check
                CHECK (action IN ('classify_only', 'confirm_matches',
                                  'correct', 'confirm_reviewed')),
            ADD CONSTRAINT ck_bank_batch_original
                CHECK ((action = 'correct') = (original_batch_id IS NOT NULL)
                       AND original_batch_id IS DISTINCT FROM command_id),
            ADD CONSTRAINT fk_bank_batch_original FOREIGN KEY (company_id, original_batch_id)
                REFERENCES bank_batch_command(company_id, command_id) ON DELETE RESTRICT
    """)
    op.execute("""
        ALTER TABLE bank_batch_item
            ADD COLUMN link_revision_version INTEGER,
            ADD CONSTRAINT fk_bank_batch_item_link
                FOREIGN KEY (company_id, entry_id, link_revision_version)
                REFERENCES bank_business_link_revision(company_id, entry_id, version)
                ON DELETE RESTRICT
    """)


def downgrade() -> None:
    # The earlier binary cannot read joint or inverse receipts. Keep audit
    # history immutable and let the restored constraints reject a lossy downgrade.
    op.execute("""
        ALTER TABLE bank_batch_command
            DROP CONSTRAINT bank_batch_command_action_check,
            ADD CONSTRAINT bank_batch_command_action_check CHECK (action = 'classify_only'),
            DROP CONSTRAINT fk_bank_batch_original,
            DROP CONSTRAINT ck_bank_batch_original,
            DROP COLUMN original_batch_id
    """)
    op.execute("""
        ALTER TABLE bank_batch_item
            DROP CONSTRAINT fk_bank_batch_item_link,
            DROP COLUMN link_revision_version
    """)
