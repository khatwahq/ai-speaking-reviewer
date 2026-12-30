"""assessments: is this recording waiting for Azure (its last try could not be taken)?"""

import sqlalchemy as sa

from alembic import op

revision = "0020_assessment_waiting"
down_revision = "0019_ledger_model"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("assessments", sa.Column("waiting", sa.Boolean(), server_default=sa.false(), nullable=False))


def downgrade() -> None:
    op.drop_column("assessments", "waiting")
