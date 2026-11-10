"""Catalog search: stored index versions and the notice a catalog change sends."""

import sqlalchemy as sa
from alembic import op

revision = "f3a9c1e47b20"
down_revision = "b7e3a91c4d20"
branch_labels = None
depends_on = None

_NOTIFY = """
CREATE FUNCTION notify_catalog_search_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('catalog_search_changed', '');
    RETURN NULL;
END;
$$;
"""

#: Only public tasks are indexed, so a row naming any other task sends nothing.
_NOTIFY_FOR_PUBLIC_TASK = """
CREATE FUNCTION notify_catalog_search_row_changed() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM tasks
        WHERE task_id IN (OLD.task_id, NEW.task_id) AND visibility = 'benchmark'
    ) THEN
        PERFORM pg_notify('catalog_search_changed', '');
    END IF;
    RETURN NULL;
END;
$$;
"""

_ALWAYS = "notify_catalog_search_changed"
_IF_PUBLIC = "notify_catalog_search_row_changed"

#: The task columns an UPDATE must set to matter; `test_catalog_search_build` holds
#: this list to what the builder reads.
_TASK_COLUMNS = (
    "archive_digest, category, declared_agent_timeout_sec, declared_cpus, "
    "declared_env_names, declared_gpus, declared_instruction_bytes, "
    "declared_mcp_servers, declared_memory_mb, digest, domain, name, "
    "runtime_has_explicit_steps, runtime_image_policy, runtime_image_references, "
    "runtime_verifier_environment_mode, state, summary, superseded_by_task_id, "
    "tags, title, visibility"
)
_TABLES_NAMING_A_TASK = (
    "task_metadata_documents",
    "task_taxonomy_assignments",
    "canonical_dataset_tasks",
    "skill2env_task_origins",
)
#: Each trigger as its name, table, events, level and the function it runs.
_TRIGGERS = (
    (
        "catalog_search_inserted",
        "tasks",
        "INSERT",
        "ROW WHEN (NEW.visibility = 'benchmark')",
        _ALWAYS,
    ),
    (
        "catalog_search_updated",
        "tasks",
        f"UPDATE OF {_TASK_COLUMNS}",
        "ROW WHEN ('benchmark' IN (OLD.visibility, NEW.visibility))",
        _ALWAYS,
    ),
    (
        "catalog_search_deleted",
        "tasks",
        "DELETE",
        "ROW WHEN (OLD.visibility = 'benchmark')",
        _ALWAYS,
    ),
    ("catalog_search_truncated", "tasks", "TRUNCATE", "STATEMENT", _ALWAYS),
    *(
        (
            "catalog_search_changed",
            table,
            "INSERT OR UPDATE OR DELETE",
            "ROW",
            _IF_PUBLIC,
        )
        for table in _TABLES_NAMING_A_TASK
    ),
    *(
        ("catalog_search_truncated", table, "TRUNCATE", "STATEMENT", _ALWAYS)
        for table in _TABLES_NAMING_A_TASK
    ),
    (
        "catalog_search_changed",
        "canonical_dataset_publications",
        "INSERT OR DELETE OR UPDATE OR TRUNCATE",
        "STATEMENT",
        _ALWAYS,
    ),
    (
        "catalog_search_changed",
        "datasets",
        "INSERT OR DELETE OR UPDATE OF org, description OR TRUNCATE",
        "STATEMENT",
        _ALWAYS,
    ),
)


def upgrade() -> None:
    """Add the version table, then the notice on each table the index reads."""
    op.create_table(
        "catalog_search_indexes",
        sa.Column("digest", sa.Text(), primary_key=True),
        sa.Column("task_count", sa.Integer(), nullable=False),
        sa.Column(
            "built_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.execute(_NOTIFY)
    op.execute(_NOTIFY_FOR_PUBLIC_TASK)
    for name, table, events, level, function in _TRIGGERS:
        op.execute(
            f"""CREATE TRIGGER {name} AFTER {events} ON {table}
                FOR EACH {level} EXECUTE FUNCTION {function}()"""
        )


def downgrade() -> None:
    """Drop the triggers, the functions and the table."""
    for name, table, *_ in _TRIGGERS:
        op.execute(f"DROP TRIGGER {name} ON {table}")
    op.execute("DROP FUNCTION notify_catalog_search_row_changed()")
    op.execute("DROP FUNCTION notify_catalog_search_changed()")
    op.drop_table("catalog_search_indexes")
