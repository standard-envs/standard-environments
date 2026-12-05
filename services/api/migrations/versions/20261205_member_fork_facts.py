"""Store shared member-fork facts; startup drain fills rows.

Revision ID: b7d1c40f9a3e
Revises: e4b1c8a9d2f6
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

revision = "b7d1c40f9a3e"
down_revision = "e4b1c8a9d2f6"
branch_labels = None
depends_on = None

# Frozen DDL from member_fork_invalidation.py; no data backfill in this migration.
SOURCES = (
    ("canonical_dataset_tasks", ("dataset_id", "task_id", "task_digest")),
    ("canonical_dataset_publications", ("dataset_id", "name", "created_at")),
    ("custom_benchmark_tasks", ("benchmark_id", "task_id", "task_digest")),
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
    ),
    (
        "fork_catchups",
        ("org", "name", "forked_from_digest", "from_version", "origin_digest"),
    ),
    ("task_shares", ("task_id", "user_id", "can_edit")),
    (
        "custom_benchmarks",
        (
            "benchmark_id",
            "owner_id",
            "visibility",
            "archived_at",
            "deletion_started_at",
        ),
    ),
    ("custom_benchmark_shares", ("benchmark_id", "user_id", "can_edit")),
    ("task_run_returns", ("fork_task_id", "parent_task_id")),
    ("users", ("user_id", "role", "is_active")),
)


def _enqueue(table: str, rows: str) -> str:
    """Store only nonempty transition seeds, without reading any dependency table."""
    if table == "canonical_dataset_tasks":
        columns = "source, task_ids, task_digests"
        values = "array_agg(r.task_id), array_agg(r.task_digest)"
        source = "(SELECT DISTINCT task_id, task_digest FROM changed_rows) r"
    else:
        columns = "source, rows"
        values = "jsonb_agg(to_jsonb(r))"
        source = "changed_rows r"
    return f"""WITH changed_rows AS ({rows})
    INSERT INTO benchmark_member_fork_changes ({columns})
    SELECT '{table}', {values} FROM {source}
    HAVING count(*) > 0;"""


def _trigger_sql(table: str, columns: tuple[str, ...]) -> tuple[str, ...]:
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
        {_enqueue(table, f"SELECT {listed} FROM {new}")}
    ELSIF TG_OP = 'DELETE' THEN
        {_enqueue(table, f"SELECT {listed} FROM {old}")}
    ELSE
        {_enqueue(table, moved)}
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
        sql for table, columns in SOURCES for sql in _trigger_sql(table, columns)
    )


def drop_member_fork_sql() -> tuple[str, ...]:
    """Remove the statement triggers and their functions before dropping fact tables."""
    return tuple(
        sql
        for table, _ in SOURCES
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
        sa.Column("rows", JSONB(none_as_null=True), nullable=True),
        sa.Column("task_ids", ARRAY(sa.Uuid()), nullable=True),
        sa.Column("task_digests", ARRAY(sa.Text()), nullable=True),
        sa.CheckConstraint(
            "(source = 'canonical_dataset_tasks' AND rows IS NULL"
            " AND task_ids IS NOT NULL AND cardinality(task_ids) > 0"
            " AND task_digests IS NOT NULL AND cardinality(task_digests) > 0)"
            " OR (source IN ('canonical_dataset_publications',"
            " 'custom_benchmark_tasks',"
            " 'tasks', 'fork_catchups', 'task_shares', 'custom_benchmarks',"
            " 'custom_benchmark_shares', 'task_run_returns', 'users')"
            " AND task_ids IS NULL AND task_digests IS NULL AND rows IS NOT NULL"
            " AND jsonb_typeof(rows) = 'array' AND rows <> '[]'::jsonb)",
            name=op.f("ck_benchmark_member_fork_changes_source_payload_shape"),
        ),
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
