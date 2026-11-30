"""M21 Step 7 owner movements and bank classification history.

Revision ID: 0067
Revises: 0066
"""

from collections.abc import Sequence

from sqlalchemy.dialects.postgresql import dialect

from alembic import op
from jai.config import get_settings

revision: str = "0067"
down_revision: str | None = "0066"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = (
    "bank_owner_movement",
    "bank_owner_movement_revision",
    "bank_classification_revision",
)


def upgrade() -> None:
    op.execute("""
        ALTER TABLE bank_posted_entry ADD CONSTRAINT uq_bank_posted_entry_company_id
            UNIQUE (company_id, id)
    """)
    op.execute("""
        CREATE TABLE bank_owner_movement (
            company_id UUID NOT NULL REFERENCES company(id) ON DELETE RESTRICT,
            id UUID NOT NULL,
            PRIMARY KEY (company_id, id)
        )
    """)
    op.execute("""
        CREATE TABLE bank_owner_movement_revision (
            company_id UUID NOT NULL,
            movement_id UUID NOT NULL,
            version INTEGER NOT NULL CHECK (version > 0),
            previous_version INTEGER,
            movement_date DATE NOT NULL,
            direction TEXT NOT NULL CHECK (direction IN ('CONTRIBUTION', 'DRAWING')),
            amount NUMERIC(18,3) NOT NULL CHECK (amount > 0 AND amount = trunc(amount, 2)),
            explanation TEXT NOT NULL CHECK (length(trim(explanation)) > 0),
            evidence TEXT CHECK (length(trim(evidence)) > 0),
            is_void BOOLEAN NOT NULL,
            bank_entry_id UUID,
            bank_effect TEXT CHECK (bank_effect IN ('PRE_OPENING', 'BOOKED')),
            action TEXT NOT NULL CHECK (action IN ('CREATE', 'REVISE', 'VOID', 'LINK', 'UNLINK')),
            reason TEXT NOT NULL CHECK (length(trim(reason)) > 0),
            actor_id UUID NOT NULL,
            changed_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (company_id, movement_id, version),
            CHECK (
                (version = 1 AND previous_version IS NULL)
                OR (version > 1 AND previous_version IS NOT NULL AND previous_version = version - 1)
            ),
            CHECK ((version = 1) = (action = 'CREATE')),
            CHECK (is_void = (action = 'VOID')),
            CHECK ((bank_entry_id IS NOT NULL) = (action = 'LINK')),
            CHECK ((bank_entry_id IS NULL) = (bank_effect IS NULL)),
            CONSTRAINT fk_bank_owner_revision_movement FOREIGN KEY (company_id, movement_id)
                REFERENCES bank_owner_movement(company_id, id) ON DELETE RESTRICT,
            CONSTRAINT fk_bank_owner_revision_previous
                FOREIGN KEY (company_id, movement_id, previous_version)
                REFERENCES bank_owner_movement_revision(company_id, movement_id, version)
                ON DELETE RESTRICT,
            CONSTRAINT fk_bank_owner_revision_entry FOREIGN KEY (company_id, bank_entry_id)
                REFERENCES bank_posted_entry(company_id, id) ON DELETE RESTRICT
        )
    """)
    op.execute("""
        CREATE TABLE bank_classification_revision (
            company_id UUID NOT NULL,
            entry_id UUID NOT NULL,
            version INTEGER NOT NULL CHECK (version > 0),
            previous_version INTEGER,
            classification TEXT NOT NULL CHECK (
                classification IN (
                    'UNCLASSIFIED', 'OWNER_CONTRIBUTION', 'OWNER_DRAWING', 'BUSINESS_PAYMENT',
                    'PLATFORM_SETTLEMENT', 'PRIVATE_REIMBURSEMENT', 'INTERNAL_TRANSFER'
                )
            ),
            manual_movement_id UUID,
            counterpart_entry_id UUID CHECK (counterpart_entry_id <> entry_id),
            recognized_date DATE,
            opening_version INTEGER CHECK (opening_version > 0),
            action TEXT NOT NULL CHECK (action IN ('CLASSIFY', 'LINK_MANUAL', 'UNLINK_MANUAL')),
            reason TEXT NOT NULL CHECK (length(trim(reason)) > 0),
            actor_id UUID NOT NULL,
            changed_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (company_id, entry_id, version),
            CHECK (
                (version = 1 AND previous_version IS NULL)
                OR (version > 1 AND previous_version IS NOT NULL AND previous_version = version - 1)
            ),
            CHECK ((classification IN ('OWNER_CONTRIBUTION', 'OWNER_DRAWING')) =
                   (recognized_date IS NOT NULL)),
            CHECK ((classification = 'INTERNAL_TRANSFER') = (counterpart_entry_id IS NOT NULL)),
            CHECK ((action = 'LINK_MANUAL') = (manual_movement_id IS NOT NULL)),
            CHECK (action <> 'LINK_MANUAL' OR recognized_date IS NOT NULL),
            CHECK (action <> 'UNLINK_MANUAL' OR classification = 'UNCLASSIFIED'),
            CONSTRAINT fk_bank_classification_entry FOREIGN KEY (company_id, entry_id)
                REFERENCES bank_posted_entry(company_id, id) ON DELETE RESTRICT,
            CONSTRAINT fk_bank_classification_previous
                FOREIGN KEY (company_id, entry_id, previous_version)
                REFERENCES bank_classification_revision(company_id, entry_id, version)
                ON DELETE RESTRICT,
            CONSTRAINT fk_bank_classification_movement FOREIGN KEY (company_id, manual_movement_id)
                REFERENCES bank_owner_movement(company_id, id) ON DELETE RESTRICT,
            CONSTRAINT fk_bank_classification_counterpart
                FOREIGN KEY (company_id, counterpart_entry_id)
                REFERENCES bank_posted_entry(company_id, id) ON DELETE RESTRICT
        )
    """)
    app_user = get_settings().postgres_app_user
    if not app_user:
        raise ValueError("POSTGRES_APP_USER must be configured")
    role = dialect().identifier_preparer.quote_identifier(app_user)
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
        op.execute(
            f"CREATE TRIGGER trg_{table}_immutable BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION jai_bank_record_immutable()"
        )


def downgrade() -> None:
    for table in reversed(_TABLES):
        op.drop_table(table)
    op.execute("ALTER TABLE bank_posted_entry DROP CONSTRAINT uq_bank_posted_entry_company_id")
