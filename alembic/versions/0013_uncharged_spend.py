"""uncharged_spend: provider calls we paid for and charged to no client, append-only"""

import sqlalchemy as sa

from alembic import op

revision = "0013_uncharged_spend"
down_revision = "0012_provider_balances"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "uncharged_spend",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("micro_usd", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("micro_usd > 0", name="ck_uncharged_positive"),
    )
    op.execute("""
        CREATE TRIGGER append_only BEFORE UPDATE OR DELETE OR TRUNCATE ON uncharged_spend
        FOR EACH STATEMENT EXECUTE FUNCTION refuse_rewrite()
    """)


def downgrade() -> None:
    raise RuntimeError("money spent without a charge is never dropped")
