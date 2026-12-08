"""Notify a deployment's job dispatcher in each commit that gives it work."""

from alembic import op

revision = "e83b5d0c7f14"
down_revision = "c7e1a94f20d8"
branch_labels = None
depends_on = None

#: The dispatcher clears a time it delivered, so only setting one is work.
LOOK = "NEW.look_at IS NOT NULL AND NEW.look_at IS DISTINCT FROM OLD.look_at"
#: Not a past time: its owner writes it back on each wake while a Batch cancel pends.
DUE = "NEW.due_at >= now() AND NEW.due_at IS DISTINCT FROM OLD.due_at"
#: A run that starts to hold gives up its VM slot.
HELD = "OLD.placement_held_at IS NULL AND NEW.placement_held_at IS NOT NULL"


def _changed(*columns: str) -> str:
    """The condition that any of *columns* changed."""
    old = ", ".join(f"OLD.{column}" for column in columns)
    new = ", ".join(f"NEW.{column}" for column in columns)
    return f"({old}) IS DISTINCT FROM ({new})"


# Review: "a cancel or a new retry time sends no notice" was shown invalid: the
# `job_submissions_look_at` trigger sets `look_at` on either, so `LOOK` covers it.
#: Each table the dispatcher serves, with the changes to a row that are its work.
JOB = (_changed("status", "terminal_status", "workflow_run_id"), LOOK, DUE, HELD)
RUN = (_changed("status", "execution", "deployment"), LOOK)
WORK = {
    "job_submissions": JOB,
    "analyses": RUN,
    "task_qa_sessions": RUN,
    "trace_groups": RUN,
}


def upgrade() -> None:
    """Cover every writer: ORM, Core, a trigger, another process or deployment."""
    # A row no deployment owns yet wakes every one: its payload ends at the prefix.
    op.execute("""
        CREATE FUNCTION wake_dispatcher() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_notify(
                'ge_worker_queues',
                'queue:dispatcher:' || coalesce(NEW.deployment, '')
            );
            RETURN NULL;
        END;
        $$
    """)
    for table, changes in WORK.items():
        work = " OR ".join(f"({change})" for change in changes)
        # bounded: DDL only; defines a trigger and touches no rows.
        op.execute(
            f"CREATE TRIGGER {table}_dispatcher_insert AFTER INSERT ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION wake_dispatcher()"
        )
        # No column list: `UPDATE OF look_at` misses a look a BEFORE trigger set.
        # bounded: DDL only; defines a trigger and touches no rows.
        op.execute(
            f"CREATE TRIGGER {table}_dispatcher_update AFTER UPDATE ON {table} "
            f"FOR EACH ROW WHEN ({work}) EXECUTE FUNCTION wake_dispatcher()"
        )


def downgrade() -> None:
    """Drop the triggers and their function; the rows keep the work."""
    for table in WORK:
        op.execute(f"DROP TRIGGER {table}_dispatcher_update ON {table}")
        op.execute(f"DROP TRIGGER {table}_dispatcher_insert ON {table}")
    op.execute("DROP FUNCTION wake_dispatcher()")
