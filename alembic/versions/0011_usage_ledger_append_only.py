"""usage_ledger: append-only in the database itself (owner's rule: usage data is never edited or deleted)"""

from alembic import op

revision = "0011_ledger_append_only"
down_revision = "0010_history_append_only"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION refuse_rewrite() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '% is append-only (% refused)', TG_TABLE_NAME, TG_OP;
        END $$
    """)
    # A statement trigger: it also refuses TRUNCATE (also by CASCADE from tenants). Adding a column still works.
    op.execute("""
        CREATE TRIGGER append_only BEFORE UPDATE OR DELETE OR TRUNCATE ON usage_ledger
        FOR EACH STATEMENT EXECUTE FUNCTION refuse_rewrite()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER append_only ON usage_ledger")
    op.execute("DROP FUNCTION refuse_rewrite()")
