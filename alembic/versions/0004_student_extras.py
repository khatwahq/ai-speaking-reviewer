"""per-student extra minutes"""
import sqlalchemy as sa
from alembic import op

revision = '0004_student_extras'
down_revision = '0003_free_runs'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('student_extras',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('tenant_id', sa.Uuid(), nullable=False),
    sa.Column('student_ref', sa.String(length=128), nullable=False),
    sa.Column('cycle_start', sa.Date(), nullable=False),
    sa.Column('extra_ms', sa.BigInteger(), nullable=False),
    sa.CheckConstraint('extra_ms >= 0', name='ck_student_extra_not_negative'),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('tenant_id', 'student_ref', 'cycle_start')
    )


def downgrade() -> None:
    raise RuntimeError("the extra minutes given to students are never dropped")
