"""Wake active worker waits when an owner's suspension changes."""

from alembic import op

revision = "6b8e2a41c9f0"
down_revision = "738f52e4241a"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Notify the existing user subject when the owner's active flag commits."""
    op.execute("""
        CREATE FUNCTION live_change_users() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_notify('ge_live_changes', 'user:' || NEW.user_id);
            RETURN NULL;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER live_change_update AFTER UPDATE ON users
        FOR EACH ROW WHEN (OLD.is_active IS DISTINCT FROM NEW.is_active)
        EXECUTE FUNCTION live_change_users()
    """)



def downgrade() -> None:
    """Remove the owner-change trigger and its notification function."""
    op.execute("DROP TRIGGER live_change_update ON users")
    op.execute("DROP FUNCTION live_change_users()")
