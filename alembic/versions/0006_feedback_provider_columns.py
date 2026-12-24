"""usage_ledger: generic feedback provider + token columns (additive; the deepseek_* columns stay)"""

import sqlalchemy as sa
from alembic import op

revision = "0006_feedback_provider"
down_revision = "0005_admin_packs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "usage_ledger", sa.Column("feedback_provider", sa.String(length=32), server_default="", nullable=False)
    )
    for name in ("feedback_tokens_in", "feedback_tokens_cached", "feedback_tokens_out"):
        op.add_column("usage_ledger", sa.Column(name, sa.Integer(), server_default="0", nullable=False))


def downgrade() -> None:
    for name in ("feedback_tokens_out", "feedback_tokens_cached", "feedback_tokens_in", "feedback_provider"):
        op.drop_column("usage_ledger", name)
