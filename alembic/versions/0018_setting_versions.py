"""setting_versions: what the panel changed, one row per change, append-only"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0018_setting_versions"
down_revision = "0017_provider_pause"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "setting_versions",
        sa.Column("version", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("changed_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("changed_by", sa.String(128), nullable=False),
        sa.Column("changes", JSONB(), nullable=False),
        sa.Column("overrides", JSONB(), nullable=False),
        sa.CheckConstraint("version > 0", name="ck_setting_version_positive"),
    )
    op.execute("""
        CREATE TRIGGER append_only BEFORE UPDATE OR DELETE OR TRUNCATE ON setting_versions
        FOR EACH STATEMENT EXECUTE FUNCTION refuse_rewrite()
    """)


def downgrade() -> None:
    raise RuntimeError("setting_versions is the history of the settings: it is never dropped")
