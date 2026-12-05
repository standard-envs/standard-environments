"""Store shared member-fork facts; startup drain fills rows.

Revision ID: b7d1c40f9a3e
Revises: e4b1c8a9d2f6
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "b7d1c40f9a3e"
down_revision = "e4b1c8a9d2f6"
branch_labels = None
depends_on = None

# Frozen DDL from member_fork_invalidation.py; no data backfill in this migration.
MEMBER_FORK_IDS = """SELECT f.task_id FROM tasks f
    WHERE f.forked_from_digest IS NOT NULL AND (
        EXISTS (SELECT 1 FROM canonical_dataset_tasks m
            WHERE m.task_id = f.task_id AND m.task_digest = f.digest)
        OR EXISTS (SELECT 1 FROM custom_benchmark_tasks m
            WHERE m.task_id = f.task_id AND m.task_digest = f.digest)
    )"""

# Source names follow the fixed chain, seeded even from missing middle/old digests.
_LINEAGE = """lineage(digest) AS (
        SELECT digest FROM seeds
        UNION
        SELECT child.digest FROM tasks child
        JOIN lineage ON child.forked_from_digest = lineage.digest
    )"""
_LINEAGE_TARGETS = (
    """SELECT t.task_id FROM tasks t JOIN lineage ON t.digest = lineage.digest"""
)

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
        _task_targets(
            "SELECT r.task_id, r.task_digest AS digest FROM changed_rows r",
            lineage=True,
        ),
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
        f"""candidates AS (
        SELECT task_id FROM ({MEMBER_FORK_IDS}) eligible
        WHERE EXISTS (SELECT 1 FROM changed_rows)
        UNION
        SELECT task_id FROM benchmark_member_fork_facts
        WHERE EXISTS (SELECT 1 FROM changed_rows)
    )""",
    ),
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


def _invalidate(table: str, rows: str, selector: str) -> str:
    """Write pending facts and durable old/new seeds in the source transaction."""
    # A concurrent writer may introduce dependencies absent from this snapshot.
    # Queue even when the selector found no candidate; the drain will replay it.
    return f"""WITH RECURSIVE changed_rows AS ({rows}),
    {selector},
    queued AS (
        INSERT INTO benchmark_member_fork_changes (source, rows)
        SELECT '{table}', jsonb_agg(to_jsonb(r)) FROM changed_rows r
        HAVING count(*) > 0
        RETURNING ask_id
    ), invalidated AS (
        {_INVALIDATE}
        RETURNING task_id
    )
    SELECT EXISTS (SELECT 1 FROM queued) INTO has_changes;"""


def _trigger_sql(
    table: str, columns: tuple[str, ...], selector: str
) -> tuple[str, ...]:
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
DECLARE has_changes boolean;
BEGIN
    IF TG_OP = 'INSERT' THEN
        {_invalidate(table, f"SELECT {listed} FROM {new}", selector)}
    ELSIF TG_OP = 'DELETE' THEN
        {_invalidate(table, f"SELECT {listed} FROM {old}", selector)}
    ELSE
        {_invalidate(table, moved, selector)}
    END IF;
    IF has_changes THEN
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
        for table, columns, targets in SOURCES
        for sql in _trigger_sql(table, columns, targets)
    )


def drop_member_fork_sql() -> tuple[str, ...]:
    """Remove the statement triggers and their functions before dropping fact tables."""
    return tuple(
        sql
        for table, _, _ in SOURCES
        for sql in (
            *(
                f"DROP TRIGGER member_fork_{event} ON {table}"
                for event in ("insert", "delete", "update")
            ),
            f"DROP FUNCTION member_fork_{table}()",
        )
    )


def upgrade() -> None:
    """Create unpublished asks, viewer facts, and their invalidation triggers."""
    op.create_table(
        "benchmark_member_fork_facts",
        sa.Column("task_id", sa.Uuid(), primary_key=True),
        sa.Column("source_benchmark", sa.Text(), nullable=True),
        sa.Column("ready", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_table(
        "benchmark_member_fork_origins",
        sa.Column("task_id", sa.Uuid(), primary_key=True),
        sa.Column("viewer_id", sa.Text(), primary_key=True),
        sa.Column("origin_task_id", sa.Uuid(), nullable=True),
        sa.Column("latest_task_id", sa.Uuid(), nullable=True),
        sa.Column("origin", JSONB(none_as_null=True), nullable=True),
        sa.CheckConstraint(
            "(origin IS NULL AND origin_task_id IS NULL AND latest_task_id IS NULL)"
            " OR (origin IS NOT NULL AND origin_task_id IS NOT NULL"
            " AND ((origin ->> 'latest_version') IS NULL) = (latest_task_id IS NULL))",
            name=op.f("ck_benchmark_member_fork_origins_origin_keys_match"),
        ),
    )
    op.create_table(
        "benchmark_member_fork_changes",
        sa.Column(
            "ask_id", sa.BigInteger(), sa.Identity(always=True), primary_key=True
        ),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("rows", JSONB(), nullable=False),
    )
    for statement in member_fork_sql():
        # bounded: schema-only trigger/function definitions; no rows written here.
        op.execute(statement)


def downgrade() -> None:
    """Remove the triggers before dropping their three projection tables."""
    for statement in drop_member_fork_sql():
        # bounded: schema-only trigger/function removal.
        op.execute(statement)
    op.drop_table("benchmark_member_fork_changes")
    op.drop_table("benchmark_member_fork_origins")
    op.drop_table("benchmark_member_fork_facts")
