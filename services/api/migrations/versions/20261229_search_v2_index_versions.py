"""Record published Search v2 pairs independently of the legacy catalog index."""

from pathlib import Path
from runpy import run_path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "e7c153e1bd42"
down_revision = "d3a8b62f10ce"
branch_labels = None
depends_on = None

_REVISIONS = run_path(str(Path(__file__).with_name("20261229_search_v2_revisions.py")))
# Match visible_to(None) and public_member() in read_search_v2_build_snapshot.
_LIVE = "visibility = 'public' AND archived_at IS NULL AND deletion_started_at IS NULL"
_PUBLISHED = (
    f"benchmark_id IN (SELECT benchmark_id FROM custom_benchmarks WHERE {_LIVE})"
)
_SHARED = (
    "visibility = 'benchmark' OR (generated_origin IS DISTINCT FROM 'unapproved' "
    f"AND task_id IN (SELECT task_id FROM custom_benchmark_tasks WHERE {_PUBLISHED}))"
)
_SHARED_TASK = f"task_id IN (SELECT task_id FROM tasks WHERE {_SHARED})"
_SCOPES = {
    "custom_benchmarks": _LIVE,
    "custom_benchmark_tasks": _PUBLISHED,
    "tasks": _SHARED,
    "task_metadata_documents": _SHARED_TASK,
    "task_taxonomy_assignments": _SHARED_TASK,
}


def _scoped_handler(table: str, scope: str) -> str:
    """Compare shared inputs on both sides and wake live readers for private edits."""
    inputs = _REVISIONS["_INPUTS"][table]
    changed = _REVISIONS["_changed"]
    content = changed(inputs.content, f" WHERE {scope}")
    access = changed(inputs.access, "")
    private = f" WHERE NOT ({scope})"
    access_filter = "" if inputs.access else private
    if inputs.content != inputs.access:
        # Signed-in queries read viewer-only tasks directly from PostgreSQL.
        access += f" OR {changed(inputs.content, private)}"
    name = postgresql.dialect().identifier_preparer.quote("search_v2_" + table)
    return f"""
CREATE OR REPLACE FUNCTION {name}() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    content_changed boolean;
    access_changed boolean;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        content_changed := {content};
        access_changed := {access};
    ELSIF TG_OP = 'INSERT' THEN
        content_changed := EXISTS (SELECT 1 FROM new_rows WHERE {scope});
        access_changed := EXISTS (SELECT 1 FROM new_rows{access_filter});
    ELSIF TG_OP = 'DELETE' THEN
        content_changed := EXISTS (SELECT 1 FROM old_rows WHERE {scope});
        access_changed := EXISTS (SELECT 1 FROM old_rows{access_filter});
    ELSE
        content_changed := true;
        access_changed := true;
    END IF;
    IF content_changed OR access_changed THEN
        PERFORM search_v2_advance(content_changed, access_changed);
    END IF;
    RETURN NULL;
END;
$$
"""


def upgrade() -> None:
    """Let each reader find its newest compatible manifest after a listener gap."""
    op.create_table(
        "search_v2_index_versions",
        sa.Column("manifest_digest", sa.Text(), primary_key=True),
        sa.Column("artifact_digest", sa.Text(), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("normalizer_version", sa.Integer(), nullable=False),
        sa.Column("taxonomy_version", sa.Text(), nullable=False),
        sa.Column("content_generation", sa.BigInteger(), nullable=False),
        sa.Column("access_generation", sa.BigInteger(), nullable=False),
        sa.Column("benchmark_count", sa.Integer(), nullable=False),
        sa.Column("task_count", sa.Integer(), nullable=False),
        sa.Column("membership_count", sa.Integer(), nullable=False),
        sa.Column("unpacked_bytes", sa.BigInteger(), nullable=False),
        sa.Column("built_at", sa.DateTime(timezone=True), nullable=False),
        *(
            sa.CheckConstraint(
                f"{column} IS NULL OR {column} ~ '^sha256:[a-f0-9]{{64}}$'",
                name=f"{column}_format",
            )
            for column in ("manifest_digest", "artifact_digest", "taxonomy_version")
        ),
    )
    op.create_index(
        "ix_search_v2_index_versions_latest",
        "search_v2_index_versions",
        [
            "schema_version",
            "normalizer_version",
            "taxonomy_version",
            "content_generation",
            "built_at",
            "manifest_digest",
        ],
    )
    for table, scope in _SCOPES.items():
        # bounded: replace one statement trigger function per scoped input
        op.execute(_scoped_handler(table, scope))


def downgrade() -> None:
    """Restore the original revision functions and drop publication metadata."""
    for table in _SCOPES:
        original = _REVISIONS["_handler"](table, _REVISIONS["_INPUTS"][table])
        # bounded: restore the function in place so its triggers stay attached
        op.execute(original.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1))
    op.drop_table("search_v2_index_versions")
