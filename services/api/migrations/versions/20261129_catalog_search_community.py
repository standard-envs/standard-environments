"""Catalog search notices for published Community benchmarks and their members."""

from alembic import op

revision = "e1c7a4b92d53"
down_revision = "d8f2b5c6e471"
branch_labels = None
depends_on = None

#: Live and published, as `task_access.public_benchmark` reads it.
_LIVE = "visibility = 'public' AND archived_at IS NULL AND deletion_started_at IS NULL"

_ROW_FUNCTION = """
CREATE OR REPLACE FUNCTION notify_catalog_search_row_changed() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM tasks
        WHERE task_id IN (OLD.task_id, NEW.task_id) AND visibility = 'benchmark'
    ){member} THEN
        PERFORM pg_notify('catalog_search_changed', '');
    END IF;
    RETURN NULL;
END;
$$;
"""

#: The index also holds a published benchmark's members, whose own rows are private.
_OR_MEMBER = f"""
    OR EXISTS (
        SELECT 1 FROM custom_benchmark_tasks member
        JOIN custom_benchmarks benchmark USING (benchmark_id)
        WHERE member.task_id IN (OLD.task_id, NEW.task_id) AND benchmark.{_LIVE}
    )"""

_MEMBERSHIP_FUNCTION = f"""
CREATE FUNCTION notify_catalog_search_member_changed() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM custom_benchmarks
        WHERE benchmark_id IN (OLD.benchmark_id, NEW.benchmark_id) AND {_LIVE}
    ) THEN
        PERFORM pg_notify('catalog_search_changed', '');
    END IF;
    RETURN NULL;
END;
$$;
"""

# Review (PR 3001): `generated_origin` is left out: only `guard_skill2env_task` sets it,
# beside an origin-row write whose `catalog_search_changed` trigger runs the row
# function above. No code approves yet; an approver must write the origin row too.
#: The task columns the index reads, as `20261109_catalog_search` names them.
_TASK_COLUMNS = (
    "archive_digest, category, declared_agent_timeout_sec, declared_cpus, "
    "declared_env_names, declared_gpus, declared_instruction_bytes, "
    "declared_mcp_servers, declared_memory_mb, digest, domain, name, "
    "runtime_has_explicit_steps, runtime_image_policy, runtime_image_references, "
    "runtime_verifier_environment_mode, state, summary, superseded_by_task_id, "
    "tags, title, visibility"
)
_BENCHMARK_COLUMNS = "visibility, archived_at, deletion_started_at, name"
#: Each trigger as its name, table, events, level and the function it runs.
_TRIGGERS = (
    (
        "catalog_search_member_updated",
        "tasks",
        f"UPDATE OF {_TASK_COLUMNS}",
        "ROW WHEN ('benchmark' NOT IN (OLD.visibility, NEW.visibility))",
        "notify_catalog_search_row_changed",
    ),
    (
        "catalog_search_inserted",
        "custom_benchmarks",
        "INSERT",
        "ROW WHEN (NEW.visibility = 'public')",
        "notify_catalog_search_changed",
    ),
    (
        "catalog_search_updated",
        "custom_benchmarks",
        f"UPDATE OF {_BENCHMARK_COLUMNS}",
        "ROW WHEN ('public' IN (OLD.visibility, NEW.visibility))",
        "notify_catalog_search_changed",
    ),
    (
        "catalog_search_deleted",
        "custom_benchmarks",
        "DELETE",
        "ROW WHEN (OLD.visibility = 'public')",
        "notify_catalog_search_changed",
    ),
    (
        "catalog_search_truncated",
        "custom_benchmarks",
        "TRUNCATE",
        "STATEMENT",
        "notify_catalog_search_changed",
    ),
    (
        "catalog_search_changed",
        "custom_benchmark_tasks",
        "INSERT OR UPDATE OR DELETE",
        "ROW",
        "notify_catalog_search_member_changed",
    ),
    (
        "catalog_search_truncated",
        "custom_benchmark_tasks",
        "TRUNCATE",
        "STATEMENT",
        "notify_catalog_search_changed",
    ),
)


def upgrade() -> None:
    """Notify on a published member's rows and each Community write the index reads."""
    op.execute(_ROW_FUNCTION.format(member=_OR_MEMBER))
    op.execute(_MEMBERSHIP_FUNCTION)
    for name, table, events, level, function in _TRIGGERS:
        op.execute(
            f"""CREATE TRIGGER {name} AFTER {events} ON {table}
                FOR EACH {level} EXECUTE FUNCTION {function}()"""
        )


def downgrade() -> None:
    """Drop the triggers and the membership function, and restore the row function."""
    for name, table, *_ in _TRIGGERS:
        op.execute(f"DROP TRIGGER {name} ON {table}")
    op.execute("DROP FUNCTION notify_catalog_search_member_changed()")
    op.execute(_ROW_FUNCTION.format(member=""))
