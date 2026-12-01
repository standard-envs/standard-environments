"""Store per-benchmark behind-forks summary rows and ask triggers for Zero.

Revision ID: f3b9c4d8e201
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f3b9c4d8e201"
down_revision: str | Sequence[str] | None = "a3b7d01f9e26"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

BEHIND_FORK_SUBJECT = "queue:behind-forks"

_FOLLOWED_ORIGIN_DIGEST = (
    "COALESCE((\n"
    "                    SELECT fc.origin_digest FROM fork_catchups fc\n"
    "                    WHERE fc.org = f.org\n"
    "                        AND fc.name = f.name\n"
    "                        AND fc.forked_from_digest = f.forked_from_digest\n"
    "                        AND fc.from_version <= f.version\n"
    "                    ORDER BY fc.from_version DESC LIMIT 1\n"
    "                ), f.forked_from_digest)"
)

_FOLLOWED_ORIGIN_JOIN = f"JOIN tasks o ON o.digest = {_FOLLOWED_ORIGIN_DIGEST}"

BEHIND_FORK_SOURCES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "custom_benchmarks",
        "SELECT r.benchmark_id\n"
        "                UNION\n"
        "                SELECT m.benchmark_id FROM custom_benchmark_tasks ref_m\n"
        "                JOIN tasks t ON t.task_id = ref_m.task_id\n"
        "                    AND t.digest = ref_m.task_digest\n"
        "                JOIN custom_benchmark_tasks m ON true\n"
        "                JOIN tasks f ON f.task_id = m.task_id\n"
        "                    AND f.digest = m.task_digest\n"
        f"                {_FOLLOWED_ORIGIN_JOIN}\n"
        "                WHERE ref_m.benchmark_id = r.benchmark_id\n"
        "                    AND f.forked_from_digest IS NOT NULL\n"
        "                    AND f.superseded_by_task_id IS NULL\n"
        "                    AND o.org = t.org AND o.name = t.name",
        (
            "benchmark_id",
            "owner_id",
            "visibility",
            "archived_at",
            "deletion_started_at",
        ),
    ),
    (
        "custom_benchmark_tasks",
        "SELECT r.benchmark_id\n"
        "                UNION\n"
        "                SELECT m.benchmark_id FROM tasks t\n"
        "                JOIN custom_benchmark_tasks m ON true\n"
        "                JOIN tasks f ON f.task_id = m.task_id\n"
        "                    AND f.digest = m.task_digest\n"
        f"                {_FOLLOWED_ORIGIN_JOIN}\n"
        "                WHERE t.task_id = r.task_id AND t.digest = r.task_digest\n"
        "                    AND f.forked_from_digest IS NOT NULL\n"
        "                    AND f.superseded_by_task_id IS NULL\n"
        "                    AND o.org = t.org AND o.name = t.name",
        ("benchmark_id", "task_id", "task_digest"),
    ),
    (
        "tasks",
        "SELECT m.benchmark_id FROM custom_benchmark_tasks m\n"
        "                WHERE m.task_id = r.task_id\n"
        "                UNION\n"
        "                SELECT m.benchmark_id FROM custom_benchmark_tasks m\n"
        "                JOIN tasks f ON f.task_id = m.task_id\n"
        "                    AND f.digest = m.task_digest\n"
        "                WHERE f.forked_from_digest IS NOT NULL\n"
        "                    AND f.superseded_by_task_id IS NULL\n"
        f"                    AND {_FOLLOWED_ORIGIN_DIGEST} = r.digest\n"
        "                UNION\n"
        "                SELECT m.benchmark_id FROM custom_benchmark_tasks m\n"
        "                JOIN tasks f ON f.task_id = m.task_id\n"
        "                    AND f.digest = m.task_digest\n"
        f"                {_FOLLOWED_ORIGIN_JOIN}\n"
        "                WHERE f.forked_from_digest IS NOT NULL\n"
        "                    AND f.superseded_by_task_id IS NULL\n"
        "                    AND o.org = r.org AND o.name = r.name\n"
        "                UNION\n"
        "                SELECT m.benchmark_id FROM task_run_returns ret\n"
        "                JOIN tasks rf ON rf.task_id = ret.fork_task_id\n"
        "                JOIN custom_benchmark_tasks m ON true\n"
        "                JOIN tasks f ON f.task_id = m.task_id\n"
        "                    AND f.digest = m.task_digest\n"
        f"                {_FOLLOWED_ORIGIN_JOIN}\n"
        "                WHERE ret.parent_task_id = r.task_id\n"
        "                    AND f.forked_from_digest IS NOT NULL\n"
        "                    AND f.superseded_by_task_id IS NULL\n"
        "                    AND o.org = rf.org AND o.name = rf.name",
        (
            "task_id",
            "digest",
            "org",
            "name",
            "version",
            "contributor_id",
            "visibility",
            "state",
            "generated_origin",
            "forked_from_digest",
            "superseded_by_task_id",
        ),
    ),
    (
        "task_shares",
        "SELECT b.benchmark_id FROM custom_benchmarks b\n"
        "                JOIN custom_benchmark_tasks m\n"
        "                    ON m.benchmark_id = b.benchmark_id\n"
        "                WHERE m.task_id = r.task_id\n"
        "                UNION\n"
        "                SELECT b.benchmark_id FROM tasks t\n"
        "                JOIN custom_benchmark_tasks m ON true\n"
        "                JOIN tasks f ON f.task_id = m.task_id\n"
        "                    AND f.digest = m.task_digest\n"
        "                JOIN custom_benchmarks b ON b.benchmark_id = m.benchmark_id\n"
        f"                {_FOLLOWED_ORIGIN_JOIN}\n"
        "                WHERE t.task_id = r.task_id\n"
        "                    AND b.owner_id = r.user_id\n"
        "                    AND f.forked_from_digest IS NOT NULL\n"
        "                    AND f.superseded_by_task_id IS NULL\n"
        "                    AND o.org = t.org AND o.name = t.name",
        ("task_id", "user_id"),
    ),
    (
        "custom_benchmark_shares",
        "SELECT b.benchmark_id FROM custom_benchmark_tasks shared_m\n"
        "                JOIN tasks t ON t.task_id = shared_m.task_id\n"
        "                    AND t.digest = shared_m.task_digest\n"
        "                JOIN custom_benchmark_tasks m ON true\n"
        "                JOIN tasks f ON f.task_id = m.task_id\n"
        "                    AND f.digest = m.task_digest\n"
        "                JOIN custom_benchmarks b ON b.benchmark_id = m.benchmark_id\n"
        f"                {_FOLLOWED_ORIGIN_JOIN}\n"
        "                WHERE shared_m.benchmark_id = r.benchmark_id\n"
        "                    AND b.owner_id = r.user_id\n"
        "                    AND f.forked_from_digest IS NOT NULL\n"
        "                    AND f.superseded_by_task_id IS NULL\n"
        "                    AND o.org = t.org AND o.name = t.name",
        ("benchmark_id", "user_id", "can_edit"),
    ),
    (
        "task_run_returns",
        "SELECT m.benchmark_id FROM tasks t\n"
        "                JOIN custom_benchmark_tasks m ON true\n"
        "                JOIN tasks f ON f.task_id = m.task_id\n"
        "                    AND f.digest = m.task_digest\n"
        f"                {_FOLLOWED_ORIGIN_JOIN}\n"
        "                WHERE t.task_id = r.fork_task_id\n"
        "                    AND f.forked_from_digest IS NOT NULL\n"
        "                    AND f.superseded_by_task_id IS NULL\n"
        "                    AND o.org = t.org AND o.name = t.name",
        ("fork_task_id", "parent_task_id"),
    ),
    (
        "fork_catchups",
        "SELECT m.benchmark_id FROM custom_benchmark_tasks m\n"
        "                JOIN tasks f ON f.task_id = m.task_id\n"
        "                    AND f.digest = m.task_digest\n"
        "                WHERE f.org = r.org\n"
        "                    AND f.name = r.name\n"
        "                    AND f.forked_from_digest = r.forked_from_digest\n"
        "                    AND f.superseded_by_task_id IS NULL",
        ("org", "name", "forked_from_digest", "from_version", "origin_digest"),
    ),
    (
        "users",
        "SELECT b.benchmark_id FROM custom_benchmarks b WHERE b.owner_id = r.user_id",
        ("user_id", "role", "is_active"),
    ),
)

# Review note (PR 3148): taking pg_advisory_xact_lock here would invert lock order
# with custom_benchmarks deletes (row lock -> advisory lock) when a transaction writes
# tasks/shares before touching the benchmark; the ask inserted in the same transaction
# immediately wakes the worker drain to prune any concurrent-delete seed.
REFRESH_ASKS = """CREATE FUNCTION refresh_behind_fork_asks(targets uuid[]) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    IF cardinality(targets) = 0 THEN
        RETURN;
    END IF;
    INSERT INTO custom_benchmark_behind_forks (benchmark_id, owner_id, has_updates)
        SELECT b.benchmark_id, b.owner_id, false
        FROM custom_benchmarks b
        WHERE b.benchmark_id = ANY(targets)
        ON CONFLICT DO NOTHING;
    INSERT INTO behind_fork_asks (benchmark_id)
        SELECT b.benchmark_id
        FROM custom_benchmarks b
        WHERE b.benchmark_id = ANY(targets);
END;
$$"""

PRUNE_FN = """CREATE FUNCTION custom_benchmark_behind_forks_prune()
RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(
        hashtextextended('behind_forks:' || locked.benchmark_id::text, 0)
    )
    FROM (
        SELECT DISTINCT benchmark_id
        FROM custom_benchmark_behind_forks_old_rows
        ORDER BY benchmark_id
    ) locked;
    DELETE FROM custom_benchmark_behind_forks
        WHERE benchmark_id IN (
            SELECT benchmark_id FROM custom_benchmark_behind_forks_old_rows
        );
    RETURN NULL;
END;
$$"""

PRUNE_TRIGGER = """CREATE TRIGGER custom_benchmark_behind_forks_delete
    AFTER DELETE ON custom_benchmarks
    REFERENCING OLD TABLE AS custom_benchmark_behind_forks_old_rows
    FOR EACH STATEMENT EXECUTE FUNCTION custom_benchmark_behind_forks_prune()"""

WAKE_FN = f"""CREATE FUNCTION wake_behind_fork_asks() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('ge_live_changes', '{BEHIND_FORK_SUBJECT}');
    RETURN NULL;
END;
$$"""

WAKE_TRIGGER = """CREATE TRIGGER behind_fork_asks_wake
    AFTER INSERT ON behind_fork_asks
    FOR EACH STATEMENT EXECUTE FUNCTION wake_behind_fork_asks()"""

BACKFILL_ROWS = """INSERT INTO custom_benchmark_behind_forks (
        benchmark_id, owner_id, has_updates
    )
    SELECT b.benchmark_id, b.owner_id, false
    FROM custom_benchmarks b
    ON CONFLICT DO NOTHING"""

BACKFILL_ASKS = """INSERT INTO behind_fork_asks (benchmark_id)
    SELECT DISTINCT b.benchmark_id
    FROM custom_benchmarks b
    JOIN custom_benchmark_tasks m ON m.benchmark_id = b.benchmark_id
    JOIN tasks f ON f.task_id = m.task_id AND f.digest = m.task_digest
    WHERE f.contributor_id = b.owner_id
        AND f.forked_from_digest IS NOT NULL
        AND f.superseded_by_task_id IS NULL"""


def _trigger_sql(
    prefix: str, column: str, table: str, named: str, columns: tuple[str, ...]
) -> tuple[str, ...]:
    """Build statement-level trigger function and INSERT/DELETE/UPDATE triggers."""
    old, new = f"{prefix}_old_rows", f"{prefix}_new_rows"
    listed = ", ".join(columns)
    moved = f"""(
                (SELECT {listed} FROM {old}
                    EXCEPT SELECT {listed} FROM {new})
                UNION ALL
                (SELECT {listed} FROM {new}
                    EXCEPT SELECT {listed} FROM {old})
            )"""

    def refresh(rows: str) -> str:
        """Call refresh_* on distinct ids named by *rows*."""
        return f"""PERFORM refresh_{prefix}(ARRAY(
            SELECT DISTINCT named.{column} FROM {rows} r
            CROSS JOIN LATERAL ({named}) AS named({column})))"""

    events = (
        ("INSERT", f"NEW TABLE AS {new}"),
        ("DELETE", f"OLD TABLE AS {old}"),
        ("UPDATE", f"OLD TABLE AS {old}\n    NEW TABLE AS {new}"),
    )
    return (
        f"""CREATE FUNCTION {prefix}_{table}() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        {refresh(new)};
    ELSIF TG_OP = 'DELETE' THEN
        {refresh(old)};
    ELSE
        {refresh(moved)};
    END IF;
    RETURN NULL;
END;
$$""",
        *(
            f"""CREATE TRIGGER {prefix}_{event.lower()} AFTER {event} ON {table}
    REFERENCING {rows}
    FOR EACH STATEMENT EXECUTE FUNCTION {prefix}_{table}()"""
            for event, rows in events
        ),
    )


def upgrade() -> None:
    """Create behind-forks table, ask queue, triggers, and initial backfill."""
    op.create_table(
        "custom_benchmark_behind_forks",
        sa.Column("benchmark_id", sa.Uuid(), primary_key=True),
        sa.Column("owner_id", sa.Text(), nullable=False),
        sa.Column(
            "has_updates",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.create_table(
        "behind_fork_asks",
        sa.Column(
            "ask_id",
            sa.BigInteger(),
            sa.Identity(always=True),
            primary_key=True,
        ),
        sa.Column("benchmark_id", sa.Uuid(), nullable=False),
    )
    op.execute(REFRESH_ASKS)
    op.execute(PRUNE_FN)
    op.execute(PRUNE_TRIGGER)
    op.execute(WAKE_FN)
    op.execute(WAKE_TRIGGER)
    for table, named, columns in BEHIND_FORK_SOURCES:
        for statement in _trigger_sql(
            "behind_fork_asks", "benchmark_id", table, named, columns
        ):
            op.execute(statement)
    op.execute(BACKFILL_ROWS)
    op.execute(BACKFILL_ASKS)


def downgrade() -> None:
    """Drop behind-forks triggers, ask queue, and stored summary table."""
    for table, _named, _columns in reversed(BEHIND_FORK_SOURCES):
        for event in ("UPDATE", "DELETE", "INSERT"):
            op.execute(f"DROP TRIGGER behind_fork_asks_{event.lower()} ON {table}")
        op.execute(f"DROP FUNCTION behind_fork_asks_{table}()")
    op.execute("DROP TRIGGER behind_fork_asks_wake ON behind_fork_asks")
    op.execute("DROP FUNCTION wake_behind_fork_asks()")
    op.execute("DROP TRIGGER custom_benchmark_behind_forks_delete ON custom_benchmarks")
    op.execute("DROP FUNCTION custom_benchmark_behind_forks_prune()")
    op.execute("DROP FUNCTION refresh_behind_fork_asks(uuid[])")
    op.drop_table("behind_fork_asks")
    op.drop_table("custom_benchmark_behind_forks")
