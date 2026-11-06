"""Wake display preparation consumers after committed queue changes."""

from alembic import op

revision = "5dc8b3a74e90"
down_revision = "6b8e2a41c9f0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Notify inserts, deletions and scheduling changes, including SQL enqueue paths."""
    op.execute("""
        CREATE FUNCTION wake_display_preparation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_notify('ge_live_changes', 'queue:display-preparation');
            RETURN NULL;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER display_preparation_insert_delete
        AFTER INSERT OR DELETE ON display_projection_jobs
        FOR EACH ROW EXECUTE FUNCTION wake_display_preparation()
    """)
    op.execute("""
        CREATE TRIGGER display_preparation_update
        AFTER UPDATE ON display_projection_jobs
        FOR EACH ROW WHEN (
            (OLD.available_at, OLD.generation, OLD.lease_id, OLD.attempts)
            IS DISTINCT FROM
            (NEW.available_at, NEW.generation, NEW.lease_id, NEW.attempts)
        ) EXECUTE FUNCTION wake_display_preparation()
    """)


def downgrade() -> None:
    """Remove display queue notifications without changing durable requests."""
    op.execute("DROP TRIGGER display_preparation_update ON display_projection_jobs")
    op.execute(
        "DROP TRIGGER display_preparation_insert_delete ON display_projection_jobs"
    )
    op.execute("DROP FUNCTION wake_display_preparation()")
