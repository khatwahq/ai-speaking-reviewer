"""pronunciation_references: a teacher's recordings; usage_ledger: a row of kind "reference" belongs to no student"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0021_references"
down_revision = "0020_assessment_waiting"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "pronunciation_references",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("reference_id", sa.String(128), nullable=False),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("reference_text", sa.Text(), nullable=False),
        sa.Column("locale", sa.String(16), nullable=False),
        sa.Column("audio_path", sa.String(300), nullable=False),
        sa.Column("audio_bytes", sa.BigInteger(), nullable=False),
        sa.Column("audio_sha256", sa.String(64), nullable=False),
        sa.Column("audio_ms", sa.BigInteger(), nullable=False),
        sa.Column("runs", sa.Integer(), nullable=False),
        sa.Column("free_runs", sa.Integer(), server_default="0", nullable=False),
        sa.Column("waiting", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("next_run_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("locked_at", sa.DateTime(timezone=True)),
        sa.Column("result", JSONB()),
        sa.Column("error", sa.String(500), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("tenant_id", "reference_id"),
    )
    op.create_index("ix_reference_queue", "pronunciation_references", ["status", "next_run_at"])
    # Every row so far is an attempt: the default says so without rewriting the append-only ledger.
    op.add_column("usage_ledger", sa.Column("kind", sa.String(16), server_default="attempt", nullable=False))
    op.alter_column("usage_ledger", "student_ref", nullable=True)
    op.create_check_constraint(
        "ck_ledger_kind",
        "usage_ledger",
        "kind IN ('attempt', 'reference') AND (kind = 'reference') = (student_ref IS NULL)",
    )


def downgrade() -> None:
    raise RuntimeError("the teachers' recordings and what they cost are never dropped")
