"""Store custom benchmark keys and `approved_task_count` for Zero header reads.

Revision ID: e8a4c1d9f302
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e8a4c1d9f302"
down_revision: str | Sequence[str] | None = "e3b9c7a1d5f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KEY_SOURCES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "custom_benchmarks",
        "SELECT r.benchmark_id",
        ("benchmark_id", "visibility", "archived_at", "deletion_started_at"),
    ),
)

KEY_ROWS = """CREATE FUNCTION custom_benchmark_key_rows(targets uuid[])
RETURNS TABLE (benchmark_id uuid, key text)
LANGUAGE sql STABLE AS $$
    SELECT b.benchmark_id, held.key
    FROM custom_benchmarks b
    CROSS JOIN LATERAL (
        SELECT 'audience:evidence'
        UNION SELECT 'bench:' || b.benchmark_id
        UNION SELECT 'bench:open'
            WHERE b.visibility = 'public'
                AND b.archived_at IS NULL
                AND b.deletion_started_at IS NULL
    ) held(key)
    WHERE b.benchmark_id = ANY(targets)
$$"""

REFRESH_KEYS = """CREATE FUNCTION refresh_custom_benchmark_keys(targets uuid[])
RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    IF cardinality(targets) = 0 THEN
        RETURN;
    END IF;
    PERFORM 1 FROM custom_benchmark_keys
        WHERE benchmark_id = ANY(targets) AND key = 'audience:evidence'
        ORDER BY benchmark_id FOR UPDATE;
    DELETE FROM custom_benchmark_keys k
        WHERE k.benchmark_id = ANY(targets) AND NOT EXISTS (
            SELECT 1 FROM custom_benchmark_key_rows(targets) w
            WHERE w.benchmark_id = k.benchmark_id AND w.key = k.key);
    INSERT INTO custom_benchmark_keys (benchmark_id, key)
        SELECT w.benchmark_id, w.key FROM custom_benchmark_key_rows(targets) w
        ON CONFLICT DO NOTHING;
END;
$$"""

BACKFILL_KEYS = """INSERT INTO custom_benchmark_keys (benchmark_id, key)
    SELECT b.benchmark_id, held.key
    FROM custom_benchmarks b
    CROSS JOIN LATERAL (
        SELECT 'audience:evidence'
        UNION SELECT 'bench:' || b.benchmark_id
        UNION SELECT 'bench:open'
            WHERE b.visibility = 'public'
                AND b.archived_at IS NULL
                AND b.deletion_started_at IS NULL
    ) held(key)
    WHERE true
    ON CONFLICT DO NOTHING"""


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


APPROVED_COUNT_SOURCES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("custom_benchmark_tasks", "SELECT r.benchmark_id", ("benchmark_id", "task_id")),
    (
        "tasks",
        "SELECT m.benchmark_id FROM custom_benchmark_tasks m\n"
        "                WHERE m.task_id = r.task_id",
        ("task_id", "generated_origin"),
    ),
)

COUNT_SOURCES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("custom_benchmark_tasks", "SELECT r.benchmark_id", ("benchmark_id", "task_id")),
    (
        "tasks",
        "SELECT m.benchmark_id FROM custom_benchmark_tasks m\n"
        "                WHERE m.task_id = r.task_id\n"
        "                UNION ALL SELECT m.benchmark_id FROM task_run_returns x\n"
        "                JOIN custom_benchmark_tasks m ON m.task_id = x.fork_task_id\n"
        "                WHERE x.parent_task_id = r.task_id",
        ("task_id", "contributor_id", "visibility", "state", "generated_origin"),
    ),
    (
        "task_shares",
        "SELECT m.benchmark_id FROM custom_benchmark_tasks m\n"
        "                WHERE m.task_id = r.task_id",
        ("task_id", "user_id"),
    ),
    (
        "task_run_returns",
        "SELECT m.benchmark_id FROM custom_benchmark_tasks m\n"
        "                WHERE m.task_id = r.fork_task_id",
        ("fork_task_id", "parent_task_id"),
    ),
)

UNAPPROVED_COUNTS_BASE = """WITH member_unapproved AS (
        SELECT m.benchmark_id, m.task_id
        FROM custom_benchmark_tasks m
        JOIN custom_benchmarks b ON b.benchmark_id = m.benchmark_id
        JOIN tasks t ON t.task_id = m.task_id
        WHERE {named} AND t.generated_origin = 'unapproved'
    )
    SELECT u.benchmark_id, k.key, COUNT(DISTINCT u.task_id)::int AS task_count
    FROM member_unapproved u
    JOIN task_key_rows(ARRAY(SELECT DISTINCT task_id FROM member_unapproved)) k
        ON k.task_id = u.task_id
    GROUP BY u.benchmark_id, k.key"""

UNAPPROVED_COUNT_ROWS = f"""CREATE FUNCTION custom_benchmark_unapproved_count_rows(
    targets uuid[]
)
RETURNS TABLE (benchmark_id uuid, key text, task_count integer)
LANGUAGE sql STABLE AS $$
    {UNAPPROVED_COUNTS_BASE.format(named="m.benchmark_id = ANY(targets)")}
$$"""

REFRESH_APPROVED = """CREATE FUNCTION refresh_custom_benchmark_approved_count(
    targets uuid[]
)
RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    IF cardinality(targets) = 0 THEN
        RETURN;
    END IF;
    PERFORM 1 FROM custom_benchmarks
        WHERE benchmark_id = ANY(targets)
        ORDER BY benchmark_id FOR NO KEY UPDATE;
    UPDATE custom_benchmarks b
        SET approved_task_count = c.approved_count
        FROM (
            SELECT target_id AS benchmark_id,
                   COUNT(m.task_id) FILTER (
                       WHERE t.generated_origin IS DISTINCT FROM 'unapproved'
                   )::int AS approved_count
            FROM unnest(targets) AS target_id
            LEFT JOIN custom_benchmark_tasks m ON m.benchmark_id = target_id
            LEFT JOIN tasks t ON t.task_id = m.task_id
            GROUP BY target_id
        ) c
        WHERE b.benchmark_id = c.benchmark_id
          AND b.approved_task_count IS DISTINCT FROM c.approved_count;
END;
$$"""

REFRESH_COUNTS = """CREATE FUNCTION refresh_custom_benchmark_task_counts(
    targets uuid[]
)
RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    IF cardinality(targets) = 0 THEN
        RETURN;
    END IF;
    PERFORM 1 FROM custom_benchmark_keys
        WHERE benchmark_id = ANY(targets) AND key = 'audience:evidence'
        ORDER BY benchmark_id FOR UPDATE;
    DELETE FROM custom_benchmark_unapproved_counts c
        WHERE c.benchmark_id = ANY(targets) AND NOT EXISTS (
            SELECT 1 FROM custom_benchmark_unapproved_count_rows(targets) w
            WHERE w.benchmark_id = c.benchmark_id AND w.key = c.key);
    INSERT INTO custom_benchmark_unapproved_counts (benchmark_id, key, task_count)
        SELECT w.benchmark_id, w.key, w.task_count
        FROM custom_benchmark_unapproved_count_rows(targets) w
        ON CONFLICT (benchmark_id, key) DO UPDATE
            SET task_count = EXCLUDED.task_count
            WHERE custom_benchmark_unapproved_counts.task_count
                IS DISTINCT FROM EXCLUDED.task_count;
END;
$$"""

PRUNE_UNAPPROVED_FN = """CREATE FUNCTION custom_benchmark_unapproved_counts_prune()
RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    DELETE FROM custom_benchmark_unapproved_counts
        WHERE benchmark_id IN (
            SELECT benchmark_id FROM custom_benchmark_unapproved_counts_old_rows
        );
    RETURN NULL;
END;
$$"""

PRUNE_UNAPPROVED_TRIGGER = """CREATE TRIGGER custom_benchmark_unapproved_counts_delete
    AFTER DELETE ON custom_benchmarks
    REFERENCING OLD TABLE AS custom_benchmark_unapproved_counts_old_rows
    FOR EACH STATEMENT EXECUTE FUNCTION custom_benchmark_unapproved_counts_prune()"""

BACKFILL_UNAPPROVED_COUNTS = (
    "INSERT INTO custom_benchmark_unapproved_counts (benchmark_id, key, task_count) "
    f"{UNAPPROVED_COUNTS_BASE.format(named='true')} "
    "ON CONFLICT (benchmark_id, key) DO UPDATE "
    "SET task_count = EXCLUDED.task_count"
)

PROMPT_SOURCES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("repo_benchmarks", "SELECT r.benchmark_id", ("benchmark_id",)),
)

REFRESH_HAS_PROMPTS = """CREATE FUNCTION refresh_custom_benchmark_has_prompts(
    targets uuid[]
)
RETURNS void
LANGUAGE sql AS $$
    UPDATE custom_benchmarks b
        SET has_prompts = EXISTS (
            SELECT 1 FROM repo_benchmarks r WHERE r.benchmark_id = b.benchmark_id
        )
        WHERE b.benchmark_id = ANY(targets)
          AND b.has_prompts IS DISTINCT FROM EXISTS (
              SELECT 1 FROM repo_benchmarks r WHERE r.benchmark_id = b.benchmark_id
          );
$$"""

BACKFILL_HAS_PROMPTS = """UPDATE custom_benchmarks b
    SET has_prompts = EXISTS (
        SELECT 1 FROM repo_benchmarks r WHERE r.benchmark_id = b.benchmark_id
    )
    WHERE EXISTS (
        SELECT 1 FROM repo_benchmarks r WHERE r.benchmark_id = b.benchmark_id
    )"""


def upgrade() -> None:
    """Add header `approved_task_count`, `has_prompts`, keys, and triggers/backfills."""
    op.add_column(
        "custom_benchmarks",
        sa.Column(
            "approved_task_count", sa.Integer(), nullable=False, server_default="0"
        ),
    )
    op.add_column(
        "custom_benchmarks",
        sa.Column(
            "has_prompts",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.create_check_constraint(
        op.f("ck_custom_benchmarks_approved_task_count_nonnegative"),
        "custom_benchmarks",
        "approved_task_count >= 0",
    )
    op.execute(
        """UPDATE custom_benchmarks b
        SET approved_task_count = COALESCE(c.approved_count, 0)
        FROM (
            SELECT m.benchmark_id,
                   count(*) FILTER (
                       WHERE t.generated_origin IS DISTINCT FROM 'unapproved'
                   )::integer AS approved_count
            FROM custom_benchmark_tasks m
            JOIN tasks t ON t.task_id = m.task_id
            GROUP BY m.benchmark_id
        ) c
        WHERE b.benchmark_id = c.benchmark_id"""
    )

    op.create_table(
        "custom_benchmark_keys",
        sa.Column(
            "benchmark_id",
            sa.Uuid(),
            sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("key", sa.Text(), primary_key=True),
    )
    op.create_index(
        "ix_custom_benchmark_keys_key",
        "custom_benchmark_keys",
        ["key", "benchmark_id"],
    )
    op.execute(KEY_ROWS)
    op.execute(REFRESH_KEYS)
    for table, named, columns in KEY_SOURCES:
        for statement in _trigger_sql(
            "custom_benchmark_keys", "benchmark_id", table, named, columns
        ):
            op.execute(statement)
    op.execute(BACKFILL_KEYS)

    op.create_table(
        "custom_benchmark_unapproved_counts",
        sa.Column("benchmark_id", sa.Uuid(), primary_key=True),
        sa.Column("key", sa.Text(), primary_key=True),
        sa.Column("task_count", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "task_count > 0",
            name=op.f(
                "ck_custom_benchmark_unapproved_counts_unapproved_count_positive"
            ),
        ),
    )
    op.execute(REFRESH_APPROVED)
    for table, named, columns in APPROVED_COUNT_SOURCES:
        for statement in _trigger_sql(
            "custom_benchmark_approved_count", "benchmark_id", table, named, columns
        ):
            op.execute(statement)
    op.execute(UNAPPROVED_COUNT_ROWS)
    op.execute(REFRESH_COUNTS)
    for table, named, columns in COUNT_SOURCES:
        for statement in _trigger_sql(
            "custom_benchmark_task_counts", "benchmark_id", table, named, columns
        ):
            op.execute(statement)
    op.execute(PRUNE_UNAPPROVED_FN)
    op.execute(PRUNE_UNAPPROVED_TRIGGER)
    op.execute(BACKFILL_UNAPPROVED_COUNTS)
    op.execute(REFRESH_HAS_PROMPTS)
    for table, named, columns in PROMPT_SOURCES:
        for statement in _trigger_sql(
            "custom_benchmark_has_prompts", "benchmark_id", table, named, columns
        ):
            op.execute(statement)
    op.execute(BACKFILL_HAS_PROMPTS)


def downgrade() -> None:
    """Drop benchmark key/count/has_prompts triggers, tables, and columns."""
    for table, _named, _columns in reversed(PROMPT_SOURCES):
        for event in ("UPDATE", "DELETE", "INSERT"):
            op.execute(
                f"DROP TRIGGER custom_benchmark_has_prompts_{event.lower()} ON {table}"
            )
        op.execute(f"DROP FUNCTION custom_benchmark_has_prompts_{table}()")
    op.execute("DROP FUNCTION refresh_custom_benchmark_has_prompts(uuid[])")

    op.execute(
        "DROP TRIGGER custom_benchmark_unapproved_counts_delete ON custom_benchmarks"
    )
    op.execute("DROP FUNCTION custom_benchmark_unapproved_counts_prune()")
    for table, _named, _columns in reversed(COUNT_SOURCES):
        for event in ("UPDATE", "DELETE", "INSERT"):
            op.execute(
                f"DROP TRIGGER custom_benchmark_task_counts_{event.lower()} ON {table}"
            )
        op.execute(f"DROP FUNCTION custom_benchmark_task_counts_{table}()")
    op.execute("DROP FUNCTION refresh_custom_benchmark_task_counts(uuid[])")
    op.execute("DROP FUNCTION custom_benchmark_unapproved_count_rows(uuid[])")
    for table, _named, _columns in reversed(APPROVED_COUNT_SOURCES):
        for event in ("UPDATE", "DELETE", "INSERT"):
            op.execute(
                "DROP TRIGGER custom_benchmark_approved_count_"
                f"{event.lower()} ON {table}"
            )
        op.execute(f"DROP FUNCTION custom_benchmark_approved_count_{table}()")
    op.execute("DROP FUNCTION refresh_custom_benchmark_approved_count(uuid[])")
    op.drop_table("custom_benchmark_unapproved_counts")

    for table, _named, _columns in reversed(KEY_SOURCES):
        for event in ("UPDATE", "DELETE", "INSERT"):
            op.execute(f"DROP TRIGGER custom_benchmark_keys_{event.lower()} ON {table}")
        op.execute(f"DROP FUNCTION custom_benchmark_keys_{table}()")
    op.execute("DROP FUNCTION refresh_custom_benchmark_keys(uuid[])")
    op.execute("DROP FUNCTION custom_benchmark_key_rows(uuid[])")
    op.drop_index("ix_custom_benchmark_keys_key", table_name="custom_benchmark_keys")
    op.drop_table("custom_benchmark_keys")

    op.drop_constraint(
        op.f("ck_custom_benchmarks_approved_task_count_nonnegative"),
        "custom_benchmarks",
        type_="check",
    )
    op.drop_column("custom_benchmarks", "has_prompts")
    op.drop_column("custom_benchmarks", "approved_task_count")
