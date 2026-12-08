"""Durable change seeds and post-commit selectors for member fork facts."""

from __future__ import annotations

MEMBER_FORK_IDS = """SELECT f.task_id FROM tasks f
    WHERE f.forked_from_digest IS NOT NULL AND (
        EXISTS (SELECT 1 FROM canonical_dataset_tasks m
            WHERE m.task_id = f.task_id AND m.task_digest = f.digest)
        OR EXISTS (SELECT 1 FROM custom_benchmark_tasks m
            WHERE m.task_id = f.task_id AND m.task_digest = f.digest)
    )"""

SEED_MEMBER_FORK_FACTS = f"""INSERT INTO benchmark_member_fork_facts (
    task_id, source_benchmark, ready
)
SELECT task_id, NULL, false FROM ({MEMBER_FORK_IDS}) eligible
ORDER BY task_id
ON CONFLICT DO NOTHING"""


# Source names follow the fixed chain even from missing middle/old digests.
# Task.digest is unique; direct IDs cover seeds and recursive rows carry child IDs.
_LINEAGE = """forks AS MATERIALIZED (
        SELECT task_id, digest, forked_from_digest
        FROM tasks WHERE forked_from_digest IS NOT NULL
    ), lineage(task_id, digest) AS (
        SELECT child.task_id, child.digest FROM forks child
        WHERE child.forked_from_digest IN (SELECT digest FROM seeds)
        UNION
        SELECT child.task_id, child.digest FROM forks child
        JOIN lineage ON child.forked_from_digest = lineage.digest
    )"""
_LINEAGE_TARGETS = "SELECT task_id FROM lineage"

# Canonical membership's old/new IDs and digests are independent sets.
_CANONICAL_MEMBERSHIP = f"""seeds AS (
        SELECT unnest(CAST(:task_digests AS text[])) AS digest
    ), {_LINEAGE},
    candidates AS (
        SELECT unnest(CAST(:task_ids AS uuid[])) AS task_id
        UNION
        {_LINEAGE_TARGETS}
    )"""


# Any origin-family version can become visible, accepted or runnable. Every possible
# catch-up target is safe to invalidate, even if a later catch-up overrides it.
_ORIGIN_FAMILY = """origin_versions AS (
        SELECT digest FROM seeds
        UNION
        SELECT origin.digest FROM tasks origin
        JOIN seeds s ON origin.org = s.org AND origin.name = s.name
    )"""
_FAMILY_TARGETS = """SELECT f.task_id FROM tasks f
        JOIN origin_versions origin ON f.forked_from_digest = origin.digest
        UNION
        SELECT f.task_id FROM origin_versions origin
        JOIN fork_catchups c ON c.origin_digest = origin.digest
        JOIN tasks f ON f.org = c.org AND f.name = c.name
            AND f.forked_from_digest = c.forked_from_digest
            AND c.from_version <= f.version"""


def _task_targets(seeds: str, *, lineage: bool = False, family: bool = False) -> str:
    """Map old/new task seeds to direct, lineage and/or origin-family dependents."""
    ctes = [f"seeds AS ({seeds})"]
    targets = ["SELECT task_id FROM seeds"]
    if lineage:
        ctes.append(_LINEAGE)
        targets.append(_LINEAGE_TARGETS)
    if family:
        ctes.append(_ORIGIN_FAMILY)
        targets.append(_FAMILY_TARGETS)
    ctes.append(f"candidates AS ({' UNION '.join(targets)})")
    return ",\n    ".join(ctes)


# Each source selects its change set once, never scanning all members for each row.
_BENCHMARK_TASKS = """SELECT t.task_id, t.digest, t.org, t.name FROM changed_rows r
        JOIN custom_benchmark_tasks m ON m.benchmark_id = r.benchmark_id
        JOIN tasks t ON t.task_id = m.task_id AND t.digest = m.task_digest"""

SOURCES: tuple[tuple[str, tuple[str, ...], str], ...] = (
    (
        "canonical_dataset_tasks",
        ("dataset_id", "task_id", "task_digest"),
        _CANONICAL_MEMBERSHIP,
    ),
    (
        "canonical_dataset_publications",
        ("dataset_id", "name", "created_at"),
        _task_targets(
            """SELECT m.task_id, m.task_digest AS digest FROM changed_rows r
        JOIN canonical_dataset_tasks m ON m.dataset_id = r.dataset_id""",
            lineage=True,
        ),
    ),
    (
        "custom_benchmark_tasks",
        ("benchmark_id", "task_id", "task_digest"),
        _task_targets(
            """SELECT r.task_id, r.task_digest AS digest, t.org, t.name
        FROM changed_rows r
        LEFT JOIN tasks t ON t.task_id = r.task_id AND t.digest = r.task_digest""",
            family=True,
        ),
    ),
    (
        "tasks",
        (
            "task_id",
            "digest",
            "org",
            "name",
            "version",
            "forked_from_digest",
            "contributor_id",
            "visibility",
            "state",
            "generated_origin",
            "superseded_by_task_id",
        ),
        _task_targets(
            """SELECT r.task_id, r.digest, r.org, r.name FROM changed_rows r
        UNION
        SELECT t.task_id, t.digest, t.org, t.name FROM task_run_returns ret
        JOIN changed_rows r ON r.task_id = ret.parent_task_id
        JOIN tasks t ON t.task_id = ret.fork_task_id""",
            lineage=True,
            family=True,
        ),
    ),
    (
        "fork_catchups",
        ("org", "name", "forked_from_digest", "from_version", "origin_digest"),
        """candidates AS (
        SELECT f.task_id FROM tasks f JOIN changed_rows r
            ON f.org = r.org AND f.name = r.name
            AND f.forked_from_digest = r.forked_from_digest
            AND r.from_version <= f.version
    )""",
    ),
    (
        "task_shares",
        ("task_id", "user_id", "can_edit"),
        _task_targets(
            """SELECT t.task_id, t.digest, t.org, t.name FROM changed_rows r
        JOIN tasks t ON t.task_id = r.task_id""",
            family=True,
        ),
    ),
    (
        "custom_benchmarks",
        (
            "benchmark_id",
            "owner_id",
            "visibility",
            "archived_at",
            "deletion_started_at",
        ),
        _task_targets(_BENCHMARK_TASKS, family=True),
    ),
    (
        "custom_benchmark_shares",
        ("benchmark_id", "user_id", "can_edit"),
        _task_targets(_BENCHMARK_TASKS, family=True),
    ),
    (
        "task_run_returns",
        ("fork_task_id", "parent_task_id"),
        _task_targets(
            """SELECT t.task_id, t.digest, t.org, t.name FROM changed_rows r
        JOIN tasks t ON t.task_id = r.fork_task_id""",
            family=True,
        ),
    ),
    (
        "users",
        ("user_id", "role", "is_active"),
        """candidates AS (
        SELECT task_id FROM eligible_or_existing
        WHERE EXISTS (SELECT 1 FROM changed_rows)
    )""",
    ),
)

#: The queued source each written table's rows go by. A membership moves what one
#: account reads, so it queues as that account's `users` row would.
_WRITERS = (
    *((table, columns, table) for table, columns, _ in SOURCES),
    ("organization_members", ("organization_id", "user_id"), "users"),
)


# Every candidate write uses the current member set; vanished facts are left for prune.
_INVALIDATE = (
    "INSERT INTO benchmark_member_fork_facts (task_id, source_benchmark, ready)\n"
    f"""    SELECT task_id, NULL, false FROM (SELECT DISTINCT task_id FROM candidates) c
    WHERE EXISTS (SELECT 1 FROM benchmark_member_fork_facts existing
        WHERE existing.task_id = c.task_id)
        OR EXISTS (SELECT 1 FROM ({MEMBER_FORK_IDS}) eligible
            WHERE eligible.task_id = c.task_id)
    ORDER BY task_id
    ON CONFLICT (task_id) DO UPDATE
    SET ready = false, source_benchmark = NULL"""
)

INVALIDATE_MEMBER_FORK_TARGETS = f"""WITH candidates AS (
    SELECT unnest(CAST(:targets AS uuid[])) AS task_id
)
{_INVALIDATE}"""


_ELIGIBLE_OR_EXISTING = f"""eligible_or_existing AS MATERIALIZED (
        SELECT task_id FROM benchmark_member_fork_facts
        UNION
        {MEMBER_FORK_IDS}
    )"""


def member_fork_replay_sql(source: str) -> str:
    """Select affected live member forks and existing facts from committed seeds."""
    for table, columns, selector in SOURCES:
        if table == source:
            changed_rows = ""
            if table != "canonical_dataset_tasks":
                listed = ", ".join(columns)
                changed_rows = (
                    "changed_rows AS (\n"
                    f"        SELECT {listed} FROM jsonb_populate_recordset("
                    f"NULL::{table}, CAST(:rows AS jsonb))),\n    "
                )
            return (
                f"WITH RECURSIVE {changed_rows}{_ELIGIBLE_OR_EXISTING},\n"
                f"    {selector}\n"
                "    SELECT DISTINCT c.task_id FROM candidates c\n"
                "    JOIN eligible_or_existing e ON e.task_id = c.task_id"
            )
    raise ValueError(f"Unknown member fork change source: {source}")


def _enqueue(source: str, rows: str) -> str:
    """Store only nonempty transition seeds, without reading any dependency table."""
    if source == "canonical_dataset_tasks":
        columns = "source, task_ids, task_digests"
        values = "array_agg(r.task_id), array_agg(r.task_digest)"
        seeds = "(SELECT DISTINCT task_id, task_digest FROM changed_rows) r"
    else:
        columns = "source, rows"
        values = "jsonb_agg(to_jsonb(r))"
        seeds = "changed_rows r"
    return f"""WITH changed_rows AS ({rows})
    INSERT INTO benchmark_member_fork_changes ({columns})
    SELECT '{source}', {values} FROM {seeds}
    HAVING count(*) > 0;"""


def _trigger_sql(table: str, columns: tuple[str, ...], source: str) -> tuple[str, ...]:
    """Install one transition-table function and statement trigger for every event."""
    # As in key_triggers, use set differences: UPDATE OF forbids transition tables.
    old, new = "member_fork_old_rows", "member_fork_new_rows"
    listed = ", ".join(columns)
    moved = f"""(SELECT {listed} FROM {old} EXCEPT SELECT {listed} FROM {new})
        UNION ALL
        (SELECT {listed} FROM {new} EXCEPT SELECT {listed} FROM {old})"""
    events = (
        ("INSERT", f"NEW TABLE AS {new}"),
        ("DELETE", f"OLD TABLE AS {old}"),
        ("UPDATE", f"OLD TABLE AS {old}\n    NEW TABLE AS {new}"),
    )
    return (
        f"""CREATE FUNCTION member_fork_{table}() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        {_enqueue(source, f"SELECT {listed} FROM {new}")}
    ELSIF TG_OP = 'DELETE' THEN
        {_enqueue(source, f"SELECT {listed} FROM {old}")}
    ELSE
        {_enqueue(source, moved)}
    END IF;
    IF FOUND THEN
        PERFORM pg_notify('ge_live_changes', 'queue:behind-forks');
    END IF;
    RETURN NULL;
END;
$$""",
        *(
            f"""CREATE TRIGGER member_fork_{event.lower()} AFTER {event} ON {table}
    REFERENCING {rows}
    FOR EACH STATEMENT EXECUTE FUNCTION member_fork_{table}()"""
            for event, rows in events
        ),
    )


def member_fork_sql() -> tuple[str, ...]:
    """Every statement installing the member fork invalidation triggers."""
    return tuple(
        sql
        for table, columns, source in _WRITERS
        for sql in _trigger_sql(table, columns, source)
    )


def drop_member_fork_sql() -> tuple[str, ...]:
    """Remove the statement triggers and their functions before dropping fact tables."""
    return tuple(
        sql
        for table, _, _ in _WRITERS
        for sql in (
            *(
                f"DROP TRIGGER member_fork_{event} ON {table}"
                for event in ("insert", "delete", "update")
            ),
            f"DROP FUNCTION member_fork_{table}()",
        )
    )
