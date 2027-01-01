"""provider_balances: what each provider said our prepaid balance was, append-only"""

import sqlalchemy as sa

from alembic import op

revision = "0012_provider_balances"
down_revision = "0011_ledger_append_only"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "provider_balances",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("total", sa.String(32), nullable=False),
        sa.Column("granted", sa.String(32), nullable=False),
        sa.Column("topped_up", sa.String(32), nullable=False),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_provider_balances_latest", "provider_balances", ["provider", "read_at"])
    op.execute("""
        CREATE TRIGGER append_only BEFORE UPDATE OR DELETE OR TRUNCATE ON provider_balances
        FOR EACH STATEMENT EXECUTE FUNCTION refuse_rewrite()
    """)


def downgrade() -> None:
    raise RuntimeError("the providers' balances are never dropped")
