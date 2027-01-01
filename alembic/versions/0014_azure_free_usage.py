"""azure_free_usage: minutes used of Azure's free tier (F0), append-only"""

import sqlalchemy as sa

from alembic import op

revision = "0014_azure_free_usage"
down_revision = "0013_uncharged_spend"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "azure_free_usage",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("ms", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_azure_free_usage_created_at", "azure_free_usage", ["created_at"])
    op.execute("""
        CREATE TRIGGER append_only BEFORE UPDATE OR DELETE OR TRUNCATE ON azure_free_usage
        FOR EACH STATEMENT EXECUTE FUNCTION refuse_rewrite()
    """)


def downgrade() -> None:
    raise RuntimeError("the free tier's used minutes are never dropped")
