"""provider_cost_reports (append-only), when each reading is next due, and no negative cost in the ledger"""

import sqlalchemy as sa

from alembic import op

revision = "0015_provider_cost_reports"
down_revision = "0014_azure_free_usage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "provider_cost_reports",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("month", sa.Date(), nullable=False),
        sa.Column("amount_cents", sa.String(32), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("data_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_provider_cost_reports_latest", "provider_cost_reports", ["provider", "month", "read_at"])
    op.execute("""
        CREATE TRIGGER append_only BEFORE UPDATE OR DELETE OR TRUNCATE ON provider_cost_reports
        FOR EACH STATEMENT EXECUTE FUNCTION refuse_rewrite()
    """)


    op.create_table(  # a schedule, not a record: overwritten on purpose
        "provider_readings",
        sa.Column("name", sa.String(32), primary_key=True),
        sa.Column("next_try_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_check_constraint("ck_ledger_cost_not_negative", "usage_ledger", "cost_micro_usd >= 0")


def downgrade() -> None:
    op.drop_constraint("ck_ledger_cost_not_negative", "usage_ledger")
    op.drop_table("provider_readings")
    op.drop_table("provider_cost_reports")
