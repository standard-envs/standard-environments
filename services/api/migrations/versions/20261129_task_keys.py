"""Store each task's keys, rewritten by triggers in the writer's own transaction.

Revision ID: c7e1a94b3d26.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c7e1a94b3d26"
down_revision: str | Sequence[str] | None = "a4d2f6b81c37"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# A frozen copy of `services/task_keys.py`, which
# `test_the_database_holds_the_functions_and_triggers_this_module_states` holds equal.
SOURCES = (
    (
        "tasks",
        "SELECT r.task_id UNION ALL SELECT x.fork_task_id FROM task_run_returns x\n"
        "                WHERE x.parent_task_id = r.task_id",
        ("task_id", "contributor_id", "visibility", "state", "generated_origin"),
    ),
    ("task_shares", "SELECT r.task_id", ("task_id", "user_id")),
    ("custom_benchmark_tasks", "SELECT r.task_id", ("benchmark_id", "task_id")),
    (
        "custom_benchmarks",
        "SELECT m.task_id FROM custom_benchmark_tasks m\n"
        "                WHERE m.benchmark_id = r.benchmark_id",
        ("benchmark_id", "visibility", "archived_at", "deletion_started_at"),
    ),
    ("task_run_returns", "SELECT r.fork_task_id", ("fork_task_id", "parent_task_id")),
)
EVENTS = (
    ("INSERT", "NEW TABLE AS task_keys_new_rows"),
    ("DELETE", "OLD TABLE AS task_keys_old_rows"),
    (
        "UPDATE",
        "OLD TABLE AS task_keys_old_rows\n    NEW TABLE AS task_keys_new_rows",
    ),
)
APPROVED = "t.generated_origin IS DISTINCT FROM 'unapproved'"
KEYS = f"""SELECT t.task_id, held.key
    FROM tasks t
    CROSS JOIN LATERAL (SELECT
        t.visibility = 'benchmark'
        OR (t.visibility = 'listed' AND t.state = 'accepted')
        OR EXISTS (SELECT 1 FROM task_run_returns x
            JOIN tasks p ON p.task_id = x.parent_task_id
            WHERE x.fork_task_id = t.task_id AND p.visibility = 'benchmark')
        OR ({APPROVED} AND EXISTS (SELECT 1 FROM custom_benchmark_tasks m
            JOIN custom_benchmarks b ON b.benchmark_id = m.benchmark_id
            WHERE m.task_id = t.task_id AND b.visibility = 'public'
                AND b.archived_at IS NULL AND b.deletion_started_at IS NULL))
        AS signed_in) audience
    CROSS JOIN LATERAL (
        SELECT 'audience:evidence'
        UNION SELECT 'audience:signed_in' WHERE audience.signed_in
        UNION SELECT 'user:' || t.contributor_id WHERE NOT audience.signed_in
        UNION SELECT 'user:' || s.user_id FROM task_shares s
            WHERE NOT audience.signed_in AND t.visibility IN ('collaborative', 'rfq_submitted', 'shared')
                AND s.task_id = t.task_id
        UNION SELECT 'bench:' || m.benchmark_id FROM custom_benchmark_tasks m
            WHERE NOT audience.signed_in AND {APPROVED} AND m.task_id = t.task_id
    ) held(key)
    WHERE """  # noqa: E501
ROWS = f"""CREATE FUNCTION task_key_rows(targets uuid[])
RETURNS TABLE (task_id uuid, key text)
LANGUAGE sql STABLE AS $$
    {KEYS}t.task_id = ANY(targets)
$$"""
REFRESH = """CREATE FUNCTION refresh_task_keys(targets uuid[]) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    IF cardinality(targets) = 0 THEN
        RETURN;
    END IF;
    PERFORM 1 FROM task_keys
        WHERE task_id = ANY(targets) AND key = 'audience:evidence'
        ORDER BY task_id FOR UPDATE;
    DELETE FROM task_keys k WHERE k.task_id = ANY(targets) AND NOT EXISTS (
        SELECT 1 FROM task_key_rows(targets) w
        WHERE w.task_id = k.task_id AND w.key = k.key);
    INSERT INTO task_keys (task_id, key)
        SELECT w.task_id, w.key FROM task_key_rows(targets) w
        ON CONFLICT DO NOTHING;
END;
$$"""
# Every task's keys in one statement, which
# `test_the_backfill_writes_the_rows_the_triggers_kept` runs over stored tasks.
BACKFILL = f"INSERT INTO task_keys (task_id, key)\n    {KEYS}true"
# The backfill's rows made what the tasks hold now, run once the triggers hold writers
# off: it writes only what a write committed since the backfill's read changed.
CATCH_UP = f"""WITH want AS MATERIALIZED ({KEYS}true),
gone AS (DELETE FROM task_keys k WHERE NOT EXISTS (
    SELECT 1 FROM want w WHERE w.task_id = k.task_id AND w.key = k.key))
INSERT INTO task_keys (task_id, key)
    SELECT w.task_id, w.key FROM want w WHERE NOT EXISTS (
        SELECT 1 FROM task_keys k WHERE k.task_id = w.task_id AND k.key = w.key)"""


def _refresh(rows: str, named: str) -> str:
    """Refresh every task *rows* name."""
    return f"""PERFORM refresh_task_keys(ARRAY(
            SELECT DISTINCT named.task_id FROM {rows} r
            CROSS JOIN LATERAL ({named}) AS named(task_id)))"""


def _function(table: str, named: str, columns: tuple[str, ...]) -> str:
    """The table's refresh function: an update names tasks from each row whose
    *columns* changed."""
    listed = ", ".join(columns)
    moved = f"""(
                (SELECT {listed} FROM task_keys_old_rows
                    EXCEPT SELECT {listed} FROM task_keys_new_rows)
                UNION ALL
                (SELECT {listed} FROM task_keys_new_rows
                    EXCEPT SELECT {listed} FROM task_keys_old_rows)
            )"""
    return f"""CREATE FUNCTION task_keys_{table}() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        {_refresh("task_keys_new_rows", named)};
    ELSIF TG_OP = 'DELETE' THEN
        {_refresh("task_keys_old_rows", named)};
    ELSE
        {_refresh(moved, named)};
    END IF;
    RETURN NULL;
END;
$$"""


def upgrade() -> None:
    """Create `task_keys` and write every task's keys, then install the triggers and
    catch up: a `CREATE TRIGGER` holds writers off its table until this commits."""
    # No foreign key to `tasks`: its check would take a lock on the task's row from
    # inside a refresh, and the `tasks` delete trigger already drops a task's keys.
    op.create_table(
        "task_keys",
        sa.Column("task_id", sa.Uuid(), primary_key=True),
        sa.Column("key", sa.Text(), primary_key=True),
    )
    op.execute(ROWS)
    op.execute(REFRESH)
    # Before the triggers, so no writer waits through the full write and index build.
    op.execute(BACKFILL)
    # After the rows, so the backfill builds the index once.
    op.create_index("ix_task_keys_key", "task_keys", ["key", "task_id"])
    # Review finding (a writer holding one of these tables and waiting on another can
    # deadlock with the trigger locks) stands: no lock order here matches every
    # writer's, Postgres ends one side within its deadlock timeout, and a migration it
    # ends rolls back whole and is run again.
    for table, named, columns in SOURCES:
        op.execute(_function(table, named, columns))
        for event, rows in EVENTS:
            op.execute(
                f"CREATE TRIGGER task_keys_{event.lower()} AFTER {event} ON {table}\n"
                f"    REFERENCING {rows}\n"
                f"    FOR EACH STATEMENT EXECUTE FUNCTION task_keys_{table}()"
            )
    # Review finding (writers wait through the catch-up's full scan) stands as measured:
    # read-only on production it is under 9.4 s (2026-11-29, `zero-display-sync.md`),
    # the triggers' locks stop writers of five tables and no read, and it runs once.
    op.execute(CATCH_UP)


def downgrade() -> None:
    """Drop the triggers, the functions and `task_keys`."""
    for table, _named, _columns in reversed(SOURCES):
        for event, _rows in EVENTS:
            op.execute(f"DROP TRIGGER task_keys_{event.lower()} ON {table}")
        op.execute(f"DROP FUNCTION task_keys_{table}()")
    op.execute("DROP FUNCTION refresh_task_keys(uuid[])")
    op.execute("DROP FUNCTION task_key_rows(uuid[])")
    op.drop_index("ix_task_keys_key", table_name="task_keys")
    op.drop_table("task_keys")
