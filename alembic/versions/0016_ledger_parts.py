"""no negative part of a cost, and no negative token count, in the ledger (NULL parts of old rows are allowed)"""

from alembic import op

revision = "0016_ledger_parts"
down_revision = "0015_provider_cost_reports"
branch_labels = None
depends_on = None

NAME = "ck_ledger_parts_not_negative"


def upgrade() -> None:
    op.create_check_constraint(
        NAME,
        "usage_ledger",
        "speech_cost_micro_usd >= 0 AND feedback_cost_micro_usd >= 0 AND deepseek_tokens_cached >= 0 "
        "AND deepseek_tokens_uncached >= 0 AND deepseek_tokens_out >= 0 AND feedback_tokens_in >= 0 "
        "AND feedback_tokens_cached >= 0 AND feedback_tokens_out >= 0",
    )


def downgrade() -> None:
    op.drop_constraint(NAME, "usage_ledger")
