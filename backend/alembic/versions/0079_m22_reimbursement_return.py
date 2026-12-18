"""M22 Step 7 return of excess reimbursement.

Revision ID: 0079
Revises: 0078
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0079"
down_revision = "0078"
branch_labels = None
depends_on = None

_TABLE = "bank_classification_revision"
_CATEGORY = "bank_classification_revision_classification_check"
_PREVIOUS = (
    "'UNCLASSIFIED', 'OWNER_CONTRIBUTION', 'OWNER_DRAWING', 'BUSINESS_PAYMENT', "
    "'PLATFORM_SETTLEMENT', 'PRIVATE_REIMBURSEMENT', 'INTERNAL_TRANSFER'"
)


def upgrade() -> None:
    op.drop_constraint(_CATEGORY, _TABLE, type_="check")
    op.create_check_constraint(
        _CATEGORY, _TABLE, f"classification IN ({_PREVIOUS}, 'REIMBURSEMENT_RETURN')",
    )
    op.add_column(_TABLE, sa.Column("reimbursement_entry_id", postgresql.UUID()))
    op.add_column(_TABLE, sa.Column("reimbursement_version", sa.Integer()))
    op.create_check_constraint(
        "ck_bank_classification_reimbursement", _TABLE,
        "(reimbursement_entry_id IS NULL AND reimbursement_version IS NULL) OR "
        "(reimbursement_entry_id IS NOT NULL AND reimbursement_version IS NOT NULL "
        "AND reimbursement_entry_id <> entry_id AND classification = 'REIMBURSEMENT_RETURN')",
    )
    op.create_foreign_key(
        "fk_bank_classification_reimbursement", _TABLE, _TABLE,
        ["company_id", "reimbursement_entry_id", "reimbursement_version"],
        ["company_id", "entry_id", "version"], ondelete="RESTRICT",
    )
    op.create_index(
        "ix_bank_classification_reimbursement", _TABLE, ["company_id", "reimbursement_entry_id"],
        postgresql_where=sa.text("reimbursement_entry_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_constraint(_CATEGORY, _TABLE, type_="check")
    # Reject rollback once a return exists, including historical revisions.
    # Dropping or rewriting those decisions would lose accounting evidence.
    op.create_check_constraint(_CATEGORY, _TABLE, f"classification IN ({_PREVIOUS})")
    op.drop_index("ix_bank_classification_reimbursement", table_name=_TABLE)
    op.drop_constraint("fk_bank_classification_reimbursement", _TABLE, type_="foreignkey")
    op.drop_constraint("ck_bank_classification_reimbursement", _TABLE, type_="check")
    op.drop_column(_TABLE, "reimbursement_version")
    op.drop_column(_TABLE, "reimbursement_entry_id")
