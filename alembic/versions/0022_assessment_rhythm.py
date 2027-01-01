"""assessments: the teacher's marks that came with a recording"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0022_assessment_rhythm"
down_revision = "0021_references"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("assessments", sa.Column("rhythm", JSONB(none_as_null=True)))


def downgrade() -> None:
    raise RuntimeError("the marks that a result was judged against are never dropped")
