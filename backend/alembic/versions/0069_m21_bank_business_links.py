"""M21 Step 8 optional bank links and immutable confirmation history.

Revision ID: 0069
Revises: 0068
"""

from collections.abc import Sequence

from sqlalchemy.dialects.postgresql import dialect

from alembic import op
from jai.config import get_settings

revision: str = "0069"
down_revision: str | None = "0068"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_REVISION = "bank_business_link_revision"
_TARGET = "bank_business_link_target"


def upgrade() -> None:
    op.create_unique_constraint("uq_invoice_company_id", "invoice", ["company_id", "id"])
    op.create_unique_constraint(
        "uq_payment_company_id_direction", "payment", ["company_id", "id", "direction"],
    )
    op.execute("""
        CREATE TABLE bank_business_link_revision (
            company_id UUID NOT NULL,
            entry_id UUID NOT NULL,
            version INTEGER NOT NULL CHECK (version > 0),
            previous_version INTEGER,
            action TEXT NOT NULL CHECK (action IN ('CONFIRM', 'REMOVE')),
            reason TEXT NOT NULL CHECK (length(trim(reason)) > 0),
            actor_id UUID NOT NULL,
            changed_at TIMESTAMPTZ NOT NULL,
            link JSONB NOT NULL CHECK (jsonb_typeof(link) = 'object'),
            PRIMARY KEY (company_id, entry_id, version),
            CHECK (
                (version = 1 AND previous_version IS NULL)
                OR (version > 1 AND previous_version IS NOT NULL AND previous_version = version - 1)
            ),
            CHECK ((version % 2 = 1) = (action = 'CONFIRM')),
            CONSTRAINT fk_bank_business_link_entry FOREIGN KEY (company_id, entry_id)
                REFERENCES bank_posted_entry(company_id, id) ON DELETE RESTRICT,
            CONSTRAINT fk_bank_business_link_previous
                FOREIGN KEY (company_id, entry_id, previous_version)
                REFERENCES bank_business_link_revision(company_id, entry_id, version)
                ON DELETE RESTRICT
        )
    """)
    # A live target can disappear through the established delete workflow. Its
    # amount, identity and allocation survive in the immutable action snapshot.
    op.execute("""
        CREATE TABLE bank_business_link_target (
            company_id UUID NOT NULL,
            entry_id UUID NOT NULL,
            version INTEGER NOT NULL CHECK (version > 0 AND version % 2 = 1),
            position INTEGER NOT NULL CHECK (position BETWEEN 1 AND 50),
            kind TEXT NOT NULL,
            invoice_id UUID,
            payment_id UUID,
            purchase_id UUID,
            payment_direction paymentdirection GENERATED ALWAYS AS (
                CASE kind
                    WHEN 'PAYMENT' THEN 'INCOMING'::paymentdirection
                    WHEN 'REFUND' THEN 'REFUND'::paymentdirection
                END
            ) STORED,
            PRIMARY KEY (company_id, entry_id, version, position),
            CHECK (
                (kind = 'INVOICE' AND invoice_id IS NOT NULL AND payment_id IS NULL
                    AND purchase_id IS NULL)
                OR (kind IN ('PAYMENT', 'REFUND') AND payment_id IS NOT NULL
                    AND invoice_id IS NULL AND purchase_id IS NULL)
                OR (kind = 'PURCHASE' AND purchase_id IS NOT NULL AND invoice_id IS NULL
                    AND payment_id IS NULL)
            ),
            CONSTRAINT fk_bank_business_link_confirmation
                FOREIGN KEY (company_id, entry_id, version)
                REFERENCES bank_business_link_revision(company_id, entry_id, version)
                ON DELETE RESTRICT,
            CONSTRAINT fk_bank_business_link_invoice FOREIGN KEY (company_id, invoice_id)
                REFERENCES invoice(company_id, id) ON DELETE CASCADE,
            CONSTRAINT fk_bank_business_link_payment
                FOREIGN KEY (company_id, payment_id, payment_direction)
                REFERENCES payment(company_id, id, direction) ON DELETE CASCADE,
            CONSTRAINT fk_bank_business_link_purchase FOREIGN KEY (company_id, purchase_id)
                REFERENCES expense(company_id, id) ON DELETE CASCADE
        )
    """)
    for target_type in ("invoice", "payment", "purchase"):
        key = f"{target_type}_id"
        op.execute(f"""
            CREATE UNIQUE INDEX ix_bank_business_link_{target_type}
            ON {_TARGET}(company_id, {key}, entry_id, version) WHERE {key} IS NOT NULL
        """)

    app_user = get_settings().postgres_app_user
    if not app_user:
        raise ValueError("POSTGRES_APP_USER must be configured")
    role = dialect().identifier_preparer.quote_identifier(app_user)
    for table in (_REVISION, _TARGET):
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
        f"CREATE TRIGGER trg_{_REVISION}_immutable BEFORE UPDATE OR DELETE ON {_REVISION} "
        "FOR EACH ROW EXECUTE FUNCTION jai_bank_record_immutable()"
    )


def downgrade() -> None:
    op.drop_table(_TARGET)
    op.drop_table(_REVISION)
    op.drop_constraint("uq_payment_company_id_direction", "payment", type_="unique")
    op.drop_constraint("uq_invoice_company_id", "invoice", type_="unique")
