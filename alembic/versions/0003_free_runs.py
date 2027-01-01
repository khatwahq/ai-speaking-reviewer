"""assessments.free_runs: claims that do not count towards MAX_RUNS"""
import sqlalchemy as sa
from alembic import op

revision = '0003_free_runs'
down_revision = '0002'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('assessments', sa.Column('free_runs', sa.Integer(), server_default='0', nullable=False))


def downgrade() -> None:
    raise RuntimeError("the counts of free runs are never dropped")
