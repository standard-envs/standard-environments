"""Each custom benchmark's stored keys (`custom_benchmark_keys`), the rule
`benchmark_access` answers: SQL that builds them and statement triggers."""

from __future__ import annotations

from ge_api.db.tables.tasks import GENERATED_ORIGIN_UNAPPROVED
from ge_api.services.key_triggers import trigger_sql
from ge_api.services.run_visibility import (
    EVIDENCE_KEY,
    MEMBER_KEY,
    OPEN_BENCHMARK_KEY,
)

#: Each table whose write changes a benchmark's read keys, with watched columns.
SOURCES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "custom_benchmarks",
        "SELECT r.benchmark_id",
        ("benchmark_id", "visibility", "archived_at", "deletion_started_at"),
    ),
)

#: Each table whose write changes `custom_benchmarks.approved_task_count`.
APPROVED_COUNT_SOURCES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("custom_benchmark_tasks", "SELECT r.benchmark_id", ("benchmark_id", "task_id")),
    (
        "tasks",
        "SELECT m.benchmark_id FROM custom_benchmark_tasks m\n"
        "                WHERE m.task_id = r.task_id",
        ("task_id", "generated_origin"),
    ),
)

#: Each table whose write updates per-key unapproved member counts.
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


def _keys_select(named: str) -> str:
    """The keys of benchmarks matching *named*: operators, owner/sharee key and, while
    it is live, the public key when public and its organization's members' key."""
    return f"""SELECT b.benchmark_id, held.key
    FROM custom_benchmarks b
    CROSS JOIN LATERAL (
        SELECT '{EVIDENCE_KEY}'
        UNION SELECT 'bench:' || b.benchmark_id
        UNION SELECT '{OPEN_BENCHMARK_KEY}'
            WHERE b.visibility = 'public'
                AND b.archived_at IS NULL
                AND b.deletion_started_at IS NULL
        UNION SELECT '{MEMBER_KEY}' || o.organization_id FROM organizations o
            WHERE o.organization_id = b.organization_id AND o.kind = 'shared'
                AND b.archived_at IS NULL
                AND b.deletion_started_at IS NULL
    ) held(key)
    WHERE {named}"""


def _rows_sql() -> str:
    """The function that builds the named custom benchmarks' keys."""
    return f"""CREATE FUNCTION custom_benchmark_key_rows(targets uuid[])
RETURNS TABLE (benchmark_id uuid, key text)
LANGUAGE sql STABLE AS $$
    {_keys_select("b.benchmark_id = ANY(targets)")}
$$"""


#: Rewrites the named benchmarks' keys, locking each operator key row in id order.
_REFRESH = f"""CREATE FUNCTION refresh_custom_benchmark_keys(targets uuid[])
RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    IF cardinality(targets) = 0 THEN
        RETURN;
    END IF;
    PERFORM 1 FROM custom_benchmark_keys
        WHERE benchmark_id = ANY(targets) AND key = '{EVIDENCE_KEY}'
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

#: Initial backfill query for `custom_benchmark_keys`.
BACKFILL = (
    f"INSERT INTO custom_benchmark_keys (benchmark_id, key) {_keys_select('true')}"
    " ON CONFLICT DO NOTHING"
)


def custom_benchmark_key_sql() -> tuple[str, ...]:
    """Every statement installing `custom_benchmark_keys` functions and triggers."""
    return (
        _rows_sql(),
        _REFRESH,
        *(
            statement
            for table, named, columns in SOURCES
            for statement in trigger_sql(
                "custom_benchmark_keys", "benchmark_id", table, named, columns
            )
        ),
    )


def _unapproved_counts_select(named: str) -> str:
    """Build per-key counts of unapproved generated members via `task_key_rows`."""
    unapproved = GENERATED_ORIGIN_UNAPPROVED
    return f"""WITH member_unapproved AS (
        SELECT m.benchmark_id, m.task_id
        FROM custom_benchmark_tasks m
        JOIN custom_benchmarks b ON b.benchmark_id = m.benchmark_id
        JOIN tasks t ON t.task_id = m.task_id
        WHERE {named} AND t.generated_origin = '{unapproved}'
    )
    SELECT u.benchmark_id, k.key, COUNT(DISTINCT u.task_id)::int AS task_count
    FROM member_unapproved u
    JOIN task_key_rows(ARRAY(SELECT DISTINCT task_id FROM member_unapproved)) k
        ON k.task_id = u.task_id
    GROUP BY u.benchmark_id, k.key"""


def _count_rows_sql() -> str:
    """The function computing per-key unapproved task counts for target benchmarks."""
    return f"""CREATE FUNCTION custom_benchmark_unapproved_count_rows(targets uuid[])
RETURNS TABLE (benchmark_id uuid, key text, task_count integer)
LANGUAGE sql STABLE AS $$
    {_unapproved_counts_select("m.benchmark_id = ANY(targets)")}
$$"""


#: Rewrites `approved_task_count` on `custom_benchmarks` for member/approval changes.
_REFRESH_APPROVED = f"""CREATE FUNCTION refresh_custom_benchmark_approved_count(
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
                       WHERE t.generated_origin
                           IS DISTINCT FROM '{GENERATED_ORIGIN_UNAPPROVED}'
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

#: Rewrites unapproved count rows under the benchmark's operator key lock without
#: locking `custom_benchmarks`, preventing deadlocks with review/visibility writes.
_REFRESH_COUNTS = f"""CREATE FUNCTION refresh_custom_benchmark_task_counts(
    targets uuid[]
)
RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    IF cardinality(targets) = 0 THEN
        RETURN;
    END IF;
    PERFORM 1 FROM custom_benchmark_keys
        WHERE benchmark_id = ANY(targets) AND key = '{EVIDENCE_KEY}'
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

#: Prunes `custom_benchmark_unapproved_counts` on benchmark deletion without an FK.
_PRUNE_UNAPPROVED = (
    """CREATE FUNCTION custom_benchmark_unapproved_counts_prune()
RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    DELETE FROM custom_benchmark_unapproved_counts
        WHERE benchmark_id IN (
            SELECT benchmark_id FROM custom_benchmark_unapproved_counts_old_rows
        );
    RETURN NULL;
END;
$$""",
    """CREATE TRIGGER custom_benchmark_unapproved_counts_delete
    AFTER DELETE ON custom_benchmarks
    REFERENCING OLD TABLE AS custom_benchmark_unapproved_counts_old_rows
    FOR EACH STATEMENT EXECUTE FUNCTION custom_benchmark_unapproved_counts_prune()""",
)

#: Initial backfill query for `custom_benchmark_unapproved_counts`.
BACKFILL_UNAPPROVED_COUNTS = (
    "INSERT INTO custom_benchmark_unapproved_counts (benchmark_id, key, task_count) "
    f"{_unapproved_counts_select('true')} "
    "ON CONFLICT (benchmark_id, key) DO UPDATE "
    "SET task_count = EXCLUDED.task_count"
)


def custom_benchmark_task_count_sql() -> tuple[str, ...]:
    """Every statement installing approved and unapproved benchmark count triggers."""
    return (
        _REFRESH_APPROVED,
        *(
            statement
            for table, named, columns in APPROVED_COUNT_SOURCES
            for statement in trigger_sql(
                "custom_benchmark_approved_count",
                "benchmark_id",
                table,
                named,
                columns,
            )
        ),
        _count_rows_sql(),
        _REFRESH_COUNTS,
        *(
            statement
            for table, named, columns in COUNT_SOURCES
            for statement in trigger_sql(
                "custom_benchmark_task_counts", "benchmark_id", table, named, columns
            )
        ),
        *_PRUNE_UNAPPROVED,
    )


#: Repo linkage table whose writes toggle `custom_benchmarks.has_prompts`.
PROMPT_SOURCES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("repo_benchmarks", "SELECT r.benchmark_id", ("benchmark_id",)),
)

#: Updates `custom_benchmarks.has_prompts` for target benchmarks inside the writer's
#: transaction so Zero never replicates `repo_benchmarks` linkage metadata directly.
_REFRESH_HAS_PROMPTS = """CREATE FUNCTION refresh_custom_benchmark_has_prompts(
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

#: Initial backfill query for `custom_benchmarks.has_prompts`.
BACKFILL_HAS_PROMPTS = """UPDATE custom_benchmarks b
    SET has_prompts = EXISTS (
        SELECT 1 FROM repo_benchmarks r WHERE r.benchmark_id = b.benchmark_id
    )
    WHERE EXISTS (
        SELECT 1 FROM repo_benchmarks r WHERE r.benchmark_id = b.benchmark_id
    )"""


def custom_benchmark_has_prompts_sql() -> tuple[str, ...]:
    """Every statement installing `has_prompts` trigger sync on `repo_benchmarks`."""
    return (
        _REFRESH_HAS_PROMPTS,
        *(
            statement
            for table, named, columns in PROMPT_SOURCES
            for statement in trigger_sql(
                "custom_benchmark_has_prompts", "benchmark_id", table, named, columns
            )
        ),
    )
