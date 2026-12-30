"""usage_ledger: which model wrote the feedback and which settings were in force; provider_health: model checks"""

import sqlalchemy as sa

from alembic import op

revision = "0019_ledger_model"
down_revision = "0018_setting_versions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # No default: NULL on the old rows means "not recorded then", and the append-only ledger is not rewritten.
    op.add_column("usage_ledger", sa.Column("feedback_model", sa.String(100)))
    op.add_column("usage_ledger", sa.Column("settings_version", sa.Integer()))
    op.add_column("provider_health", sa.Column("model_checks_from", sa.DateTime(timezone=True)))
    op.add_column("provider_health", sa.Column("model_checks", sa.Integer(), server_default="0", nullable=False))


def downgrade() -> None:
    raise RuntimeError("usage_ledger is append-only: its columns are never dropped")
