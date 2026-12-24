"""tenant_setting_changes: append-only in the database itself, and every row names who made the change"""

from alembic import op

revision = "0010_history_append_only"
down_revision = "0009_prosody_option"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The service has not been deployed with this table yet, so there are no rows without a name.
    op.alter_column("tenant_setting_changes", "changed_by", nullable=False)
    op.execute("""
        CREATE FUNCTION tenant_setting_changes_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'tenant_setting_changes is append-only (% refused)', TG_OP;
        END $$
    """)
    # A statement trigger: it also refuses TRUNCATE, and an UPDATE or DELETE that matches no row.
    op.execute("""
        CREATE TRIGGER append_only BEFORE UPDATE OR DELETE OR TRUNCATE ON tenant_setting_changes
        FOR EACH STATEMENT EXECUTE FUNCTION tenant_setting_changes_append_only()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER append_only ON tenant_setting_changes")
    op.execute("DROP FUNCTION tenant_setting_changes_append_only()")
    op.alter_column("tenant_setting_changes", "changed_by", nullable=True)
