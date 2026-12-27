"""provider_health: one shared pause while a provider answers 429"""

import sqlalchemy as sa

from alembic import op

revision = "0017_provider_pause"
down_revision = "0016_ledger_parts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for name in ("throttled_since", "paused_until", "throttle_alerted_at"):
        op.add_column("provider_health", sa.Column(name, sa.DateTime(timezone=True)))


def downgrade() -> None:
    for name in ("throttle_alerted_at", "paused_until", "throttled_since"):
        op.drop_column("provider_health", name)
