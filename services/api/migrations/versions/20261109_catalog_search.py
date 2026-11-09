"""Catalog search: stored index versions and the notice every catalog change sends."""

import sqlalchemy as sa
from alembic import op

revision = "f3a9c1e47b20"
down_revision = "e8b4d17f3a26"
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

#: Each table the index reads, with the columns an UPDATE must set to matter; None is
#: any column. `test_catalog_search_build` holds this list to what the builder reads.
_SOURCES = {
    "tasks": (
        "archive_digest, category, declared_agent_timeout_sec, declared_cpus, "
        "declared_env_names, declared_gpus, declared_instruction_bytes, "
        "declared_mcp_servers, declared_memory_mb, digest, domain, name, "
        "runtime_has_explicit_steps, runtime_image_policy, runtime_image_references, "
        "runtime_verifier_environment_mode, state, summary, superseded_by_task_id, "
        "tags, title, visibility"
    ),
    "task_metadata_documents": None,
    "task_taxonomy_assignments": None,
    "canonical_dataset_publications": None,
    "canonical_dataset_tasks": None,
    "datasets": "org, description",
    "skill2env_task_origins": None,
}


def upgrade() -> None:
    """Add the version table, then a statement-level notice on each source table."""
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
    for table, columns in _SOURCES.items():
        update = f"UPDATE OF {columns}" if columns else "UPDATE"
        op.execute(
            f"""CREATE TRIGGER catalog_search_changed
                AFTER INSERT OR DELETE OR {update} OR TRUNCATE ON {table}
                FOR EACH STATEMENT EXECUTE FUNCTION notify_catalog_search_changed()"""
        )


def downgrade() -> None:
    """Drop the triggers, the function and the table."""
    for table in _SOURCES:
        op.execute(f"DROP TRIGGER catalog_search_changed ON {table}")
    op.execute("DROP FUNCTION notify_catalog_search_changed()")
    op.drop_table("catalog_search_indexes")
