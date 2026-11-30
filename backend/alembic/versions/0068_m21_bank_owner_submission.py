"""M21 Step 7 durable manual owner movement submission IDs.

Revision ID: 0068
Revises: 0067
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0068"
down_revision: str | None = "0067"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("bank_owner_movement", sa.Column("client_submission_id", sa.Uuid()))
    op.create_unique_constraint(
        "uq_bank_owner_submission", "bank_owner_movement", ["company_id", "client_submission_id"],
    )


def downgrade() -> None:
    op.drop_constraint("uq_bank_owner_submission", "bank_owner_movement", type_="unique")
    op.drop_column("bank_owner_movement", "client_submission_id")
