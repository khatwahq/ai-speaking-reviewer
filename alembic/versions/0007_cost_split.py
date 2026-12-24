"""usage_ledger: the speech and feedback parts of the cost (additive, nullable; existing rows stay NULL = unknown)"""

import sqlalchemy as sa
from alembic import op

revision = "0007_cost_split"
down_revision = "0006_feedback_provider"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("usage_ledger", sa.Column("speech_cost_micro_usd", sa.BigInteger(), nullable=True))
    op.add_column("usage_ledger", sa.Column("feedback_cost_micro_usd", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column("usage_ledger", "feedback_cost_micro_usd")
    op.drop_column("usage_ledger", "speech_cost_micro_usd")
