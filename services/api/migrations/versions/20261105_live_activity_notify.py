"""Live activity: a write that starts, ends or launches work notifies `activity`."""

from alembic import op

revision = "acc71bf3f720"
down_revision = "cbcb6d8445ff"
branch_labels = None
depends_on = None

#: The tables Settings > Activity counts, and the status it reads in flight, if any.
#: A later table gets its triggers in its own migration, held by test_live_changes.
ACTIVITY_TABLES: tuple[tuple[str, str | None], ...] = (
    ("job_submissions", "status"),
    ("analyses", "status"),
    ("task_qa_sessions", "status"),
    ("skill2env_generations", None),
)


def upgrade() -> None:
    """One shared notify function and a trigger per counted write; no row changes."""
    op.execute(
        """
CREATE FUNCTION live_activity() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('ge_live_changes', 'activity');
    RETURN NULL;
END;
$$;
"""
    )
    for table, column in ACTIVITY_TABLES:
        op.execute(
            f"""CREATE TRIGGER live_activity_write AFTER INSERT OR DELETE ON {table}
                FOR EACH ROW EXECUTE FUNCTION live_activity()"""
        )
        if column is not None:
            op.execute(
                f"""CREATE TRIGGER live_activity_update AFTER UPDATE ON {table}
                    FOR EACH ROW WHEN (OLD.{column} IS DISTINCT FROM NEW.{column})
                    EXECUTE FUNCTION live_activity()"""
            )


def downgrade() -> None:
    """Drop the triggers and the function; writes then notify nothing for activity."""
    for table, column in ACTIVITY_TABLES:
        if column is not None:
            op.execute(f"DROP TRIGGER live_activity_update ON {table}")
        op.execute(f"DROP TRIGGER live_activity_write ON {table}")
    op.execute("DROP FUNCTION live_activity()")
