"""Wake the caller's deletion status when its durable request changes."""

from alembic import op

revision = "b9a7d4e2c851"
down_revision = "dc9fc99339b8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Notify the owner at commit, including a worker settlement or later requeue."""
    op.execute("""
        CREATE FUNCTION live_change_gateway_call_deletions() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE r gateway_call_deletions%ROWTYPE;
        BEGIN
            IF TG_OP = 'DELETE' THEN r := OLD; ELSE r := NEW; END IF;
            PERFORM pg_notify('ge_live_changes', 'gateway_call_deletion:' || r.user_id);
            RETURN NULL;
        END; $$;
        CREATE TRIGGER live_change_write AFTER INSERT OR DELETE
            ON gateway_call_deletions
            FOR EACH ROW EXECUTE FUNCTION live_change_gateway_call_deletions();
        CREATE TRIGGER live_change_update AFTER UPDATE ON gateway_call_deletions
            FOR EACH ROW WHEN (OLD.generation IS DISTINCT FROM NEW.generation)
            EXECUTE FUNCTION live_change_gateway_call_deletions();
    """)


def downgrade() -> None:
    """Remove the fallback wake without changing deletion requests."""
    op.execute("DROP TRIGGER live_change_update ON gateway_call_deletions")
    op.execute("DROP TRIGGER live_change_write ON gateway_call_deletions")
    op.execute("DROP FUNCTION live_change_gateway_call_deletions()")
