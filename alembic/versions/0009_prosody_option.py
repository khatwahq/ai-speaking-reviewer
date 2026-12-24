"""prosody as a per-tenant option (additive): the setting, the choice per attempt, its use in the ledger, its history"""

import sqlalchemy as sa
from alembic import op

revision = "0009_prosody_option"
down_revision = "0008_provider_health"
branch_labels = None
depends_on = None

COLUMNS = (("tenants", "prosody_enabled"), ("assessments", "prosody"), ("usage_ledger", "prosody_used"))


def upgrade() -> None:
    for table, name in COLUMNS:
        op.add_column(table, sa.Column(name, sa.Boolean(), server_default=sa.false(), nullable=False))
    op.create_table(
        "tenant_setting_changes",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("setting", sa.String(length=64), nullable=False),
        sa.Column("old_value", sa.String(length=200), nullable=False),
        sa.Column("new_value", sa.String(length=200), nullable=False),
        sa.Column("changed_by", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_tenant_setting_changes_tenant_id", "tenant_setting_changes", ["tenant_id"])


def downgrade() -> None:
    op.drop_table("tenant_setting_changes")
    for table, name in reversed(COLUMNS):
        op.drop_column(table, name)
