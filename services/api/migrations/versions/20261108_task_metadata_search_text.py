"""Give each generated task metadata document the text grep reads."""

import sqlalchemy as sa
from alembic import op

revision = "e8b4d17f3a26"
down_revision = "e7d2b4f19a06"
branch_labels = None
depends_on = None

#: A frozen copy of `task_metadata.SEARCH_TEXT`, one named line per field.
SEARCH_TEXT = (
    r"'summary: ' || translate(coalesce(document #>> '{judgment,summary}', ''), "
    r"E'\n\r', '  ')"
    r" || E'\n' || 'deliverable: ' || translate(coalesce("
    r"document #>> '{judgment,deliverable}', ''), E'\n\r', '  ')"
    r" || E'\n' || 'keywords: ' || coalesce(document #>> '{judgment,keywords}', '')"
    r" || E'\n' || 'software: ' || coalesce(document #>> '{judgment,software}', '')"
    r" || E'\n' || 'skills: ' || coalesce(document #>> '{judgment,skills}', '')"
    r" || E'\n' || 'mcp_servers: ' || "
    r"jsonb_path_query_array(document, '$.mcp.servers[*].name')::text"
    r" || E'\n' || 'mcp_hints: ' || coalesce(document #>> '{mcp,hints}', '')"
    r" || E'\n' || 'files: ' || coalesce(document #>> '{shape,files_mentioned}', '')"
    r" || E'\n' || 'description: ' || translate(coalesce("
    r"document #>> '{declared,description}', ''), E'\n\r', '  ')"
    r" || E'\n' || 'tags: ' || coalesce(document #>> '{declared,tags}', '')"
    r" || E'\n' || 'difficulty: ' || coalesce(document #>> '{declared,difficulty}', '')"
    r" || E'\n' || 'grading: ' || coalesce(document #>> '{grading,style}', '')"
    r" || E'\n' || 'metric: ' || translate(coalesce("
    r"document #>> '{grading,metric}', ''), E'\n\r', '  ')"
    r" || E'\n' || 'internet: ' || coalesce(document #>> '{environment,internet}', '')"
    r" || E'\n' || 'language: ' || "
    r"coalesce(document #>> '{judgment,instruction_language}', '')"
    r" || E'\n' || 'compose: ' || coalesce(document #>> '{environment,compose}', '')"
    r" || E'\n' || 'gpus: ' || coalesce(document #>> '{environment,gpus}', '')"
    r" || E'\n' || 'steps: ' || coalesce(document #>> '{shape,steps}', '')"
)


def upgrade() -> None:
    """Add the generated column and its trigram index; the rewrite and the build lock
    a table only the import writes."""
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.add_column(
        "task_metadata_documents",
        sa.Column(
            "search_text",
            sa.Text(),
            sa.Computed(SEARCH_TEXT, persisted=True),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_task_metadata_documents_search_text",
        "task_metadata_documents",
        ["search_text"],
        postgresql_using="gin",
        postgresql_ops={"search_text": "gin_trgm_ops"},
    )


def downgrade() -> None:
    """Drop the index, the column the documents can rebuild, and the extension."""
    op.drop_index(
        "ix_task_metadata_documents_search_text",
        table_name="task_metadata_documents",
    )
    op.drop_column("task_metadata_documents", "search_text")
    op.execute("DROP EXTENSION IF EXISTS pg_trgm")
