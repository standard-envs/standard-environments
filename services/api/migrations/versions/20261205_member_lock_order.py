"""Give taxonomy writes the one member lock order: task rows, canonical, then custom.

Revision ID: b5d7e328da7d
"""

from collections.abc import Sequence

from alembic import op

revision: str = "b5d7e328da7d"
down_revision: str | Sequence[str] | None = "c8f4a2e91b03"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: The three taxonomy refresh functions as b8c3d5e7f901 created them, verbatim.
PREVIOUS_TAXONOMY_REFRESH = """
-- Refresh taxonomy keys on domain/capability insert, locking tasks first.
CREATE FUNCTION refresh_custom_benchmark_members_taxonomy_new() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE targets uuid[];
BEGIN
    SELECT array_agg(DISTINCT task_id) INTO targets
    FROM new_rows
    WHERE axis IN ('domain', 'capability');
    PERFORM refresh_custom_benchmark_member_tasks(
        targets, prune => false, lock_tasks => true
    );
    RETURN NULL;
END;
$$;
-- Refresh taxonomy keys on domain/capability delete, locking tasks first.
CREATE FUNCTION refresh_custom_benchmark_members_taxonomy_old() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE targets uuid[];
BEGIN
    SELECT array_agg(DISTINCT task_id) INTO targets
    FROM old_rows
    WHERE axis IN ('domain', 'capability');
    PERFORM refresh_custom_benchmark_member_tasks(
        targets, prune => false, lock_tasks => true
    );
    RETURN NULL;
END;
$$;
-- Refresh taxonomy keys on domain/capability update, locking tasks first.
CREATE FUNCTION refresh_custom_benchmark_members_taxonomy_changed() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE targets uuid[];
BEGIN
    SELECT array_agg(DISTINCT task_id) INTO targets
    FROM (
        SELECT task_id FROM new_rows WHERE axis IN ('domain', 'capability')
        UNION
        SELECT task_id FROM old_rows WHERE axis IN ('domain', 'capability')
    ) touched;
    PERFORM refresh_custom_benchmark_member_tasks(
        targets, prune => false, lock_tasks => true
    );
    RETURN NULL;
END;
$$;
"""

#: The same functions without the task lock, which the `a_` triggers now take first.
TAXONOMY_REFRESH = (
    PREVIOUS_TAXONOMY_REFRESH.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")
    .replace(", locking tasks first.", "; `a_` locked tasks first.")
    .replace("lock_tasks => true", "lock_tasks => false")
)

#: Each event's function suffix, transition tables and touched (task_id, axis) rows.
EVENTS = (
    ("insert", "new", "INSERT", "NEW TABLE AS new_rows", "new_rows"),
    (
        "update",
        "changed",
        "UPDATE",
        "OLD TABLE AS old_rows NEW TABLE AS new_rows",
        "(SELECT task_id, axis FROM new_rows UNION SELECT task_id, axis FROM old_rows)",
    ),
    ("delete", "old", "DELETE", "OLD TABLE AS old_rows", "old_rows"),
)


def _lock_function(suffix: str, rows: str) -> str:
    """An `a_` trigger body: lock the touched tasks' rows in id order, nothing more."""
    return f"""
-- Lock the tasks a domain/capability write touches first, as a task update does.
CREATE FUNCTION lock_custom_benchmark_member_taxonomy_tasks_{suffix}()
RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM 1 FROM tasks
    WHERE task_id IN (
        SELECT r.task_id FROM {rows} r WHERE r.axis IN ('domain', 'capability')
    )
    ORDER BY task_id FOR NO KEY UPDATE;
    RETURN NULL;
END;
$$;
"""


def _trigger(prefix: str, event: str, verb: str, tables: str, function: str) -> str:
    """One statement trigger on `task_taxonomy_assignments`."""
    return (
        f"CREATE TRIGGER {prefix}_custom_benchmark_member_statement_taxonomy_{event} "
        f"AFTER {verb}\n    ON task_taxonomy_assignments REFERENCING {tables}\n"
        f"    FOR EACH STATEMENT EXECUTE FUNCTION {function}();\n"
    )


def upgrade() -> None:
    """Split each taxonomy trigger: `a_` locks task rows before the canonical upsert,
    and the custom refresh moves to `z_`, after it, so L2 comes before L3 and L4."""
    # bounded: DDL only; defines functions or triggers and touches no rows.
    op.execute(TAXONOMY_REFRESH)
    for event, suffix, verb, tables, rows in EVENTS:
        # bounded: DDL only; defines functions or triggers and touches no rows.
        op.execute(
            _lock_function(suffix, rows)
            + f"DROP TRIGGER a_custom_benchmark_member_statement_taxonomy_{event}\n"
            "    ON task_taxonomy_assignments;\n"
            + _trigger(
                "a",
                event,
                verb,
                tables,
                f"lock_custom_benchmark_member_taxonomy_tasks_{suffix}",
            )
            + _trigger(
                "z",
                event,
                verb,
                tables,
                f"refresh_custom_benchmark_members_taxonomy_{suffix}",
            )
        )


def downgrade() -> None:
    """Put the custom refresh back on the `a_` triggers, locking tasks itself."""
    # bounded: DDL only; defines functions or triggers and touches no rows.
    op.execute(
        PREVIOUS_TAXONOMY_REFRESH.replace(
            "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION"
        )
    )
    for event, suffix, verb, tables, _ in EVENTS:
        # bounded: DDL only; defines functions or triggers and touches no rows.
        op.execute(
            f"DROP TRIGGER z_custom_benchmark_member_statement_taxonomy_{event}\n"
            "    ON task_taxonomy_assignments;\n"
            f"DROP TRIGGER a_custom_benchmark_member_statement_taxonomy_{event}\n"
            "    ON task_taxonomy_assignments;\n"
            f"DROP FUNCTION lock_custom_benchmark_member_taxonomy_tasks_{suffix}();\n"
            + _trigger(
                "a",
                event,
                verb,
                tables,
                f"refresh_custom_benchmark_members_taxonomy_{suffix}",
            )
        )
