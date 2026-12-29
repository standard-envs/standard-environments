"""Record published Search v2 pairs independently of the legacy catalog index."""

from pathlib import Path
from runpy import run_path
from typing import NamedTuple

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "e7c153e1bd42"
down_revision = "d3a8b62f10ce"
branch_labels = None
depends_on = None

_REVISIONS = run_path(str(Path(__file__).with_name("20261229_search_v2_revisions.py")))
_SCORES = run_path(str(Path(__file__).with_name("20261229_public_score_storage.py")))
# Match visible_to(None) and public_member() in read_search_v2_build_snapshot.
_LIVE = "visibility = 'public' AND archived_at IS NULL AND deletion_started_at IS NULL"
_PUBLISHED = (
    f"benchmark_id IN (SELECT benchmark_id FROM custom_benchmarks WHERE {_LIVE})"
)
_SHARED = (
    "visibility = 'benchmark' OR (generated_origin IS DISTINCT FROM 'unapproved' "
    f"AND task_id IN (SELECT task_id FROM custom_benchmark_tasks WHERE {_PUBLISHED}))"
)
_VERSION = f"(task_id, digest) IN (SELECT task_id, digest FROM tasks WHERE {_SHARED})"
# current_publication_ids selects by name and creation order, including UUID ties.
_CURRENT = (
    "dataset_id IN (SELECT DISTINCT ON (name) dataset_id "
    "FROM canonical_dataset_publications "
    "ORDER BY name, created_at DESC, dataset_id DESC)"
)
_WINNER = (
    "NOT EXISTS (SELECT 1 FROM canonical_dataset_publications p "
    "WHERE p.name = candidate.name AND (p.created_at, p.dataset_id) > "
    "(candidate.created_at, candidate.dataset_id))"
)
_METRICS = (
    "audience source model_count strongest_score weakest_score mean_score "
    "difficulty_band typical_runtime_sec"
)


class _Route(NamedTuple):
    """Scope shared content, leaving viewer-specific evidence to live reads."""

    scope: str
    fields: str = ""
    private: bool = True


_ACCESS = _Route("")
_ROUTES = {
    "datasets": _Route(_CURRENT, "dataset_id org description", private=False),
    "canonical_dataset_publications": _Route(_WINNER, private=False),
    "canonical_dataset_tasks": _Route(
        f"{_CURRENT} AND (task_id, task_digest) IN "
        "(SELECT task_id, digest FROM tasks WHERE visibility = 'benchmark')"
    ),
    "tasks": _Route(_SHARED),
    "task_metadata_documents": _Route(_VERSION),
    "task_taxonomy_assignments": _Route(
        f"task_id IN (SELECT task_id FROM tasks WHERE {_SHARED})"
    ),
    "task_taxonomy_registry_terms": None,
    "task_shares": _ACCESS,
    "custom_benchmark_shares": _ACCESS,
    "custom_benchmarks": _Route(_LIVE),
    "custom_benchmark_tasks": _Route(_PUBLISHED),
    "task_run_returns": _ACCESS,
    "organizations": _ACCESS,
    "organization_members": _ACCESS,
    "users": _ACCESS,
    "trials": _ACCESS,
    "trial_outcomes": _ACCESS,
    "job_submissions": _ACCESS,
    "run_group_attempt_executions": _ACCESS,
    "run_group_attempt_current_executions": _ACCESS,
    "trial_metric_values": _ACCESS,
    "run_list_keys": _ACCESS,
    "task_public_score_snapshots": None,
    "benchmark_public_score_snapshots": None,
    "task_search_metrics": _Route(
        f"audience = 'public' AND {_VERSION}", f"task_id digest {_METRICS}"
    ),
    "benchmark_search_metrics": _Route(
        f"audience = 'public' AND {_CURRENT}",
        f"dataset_id {_METRICS} scored_task_count total_task_count",
    ),
}


def _scoped_changes(table: str, route: _Route) -> str:
    """Compare both sides of changes to shared and viewer-specific results."""
    inputs = _REVISIONS["_INPUTS"].get(table, _REVISIONS["_Input"]())
    fields = route.fields or inputs.content
    changed = _REVISIONS["_changed"]
    alias = " AS candidate" if route.scope == _WINNER else ""
    shared = f"{alias} WHERE {route.scope}"
    content = changed(fields, shared)
    access = changed(inputs.access, "")
    private = f" WHERE NOT ({route.scope})"
    if route.private and fields != inputs.access:
        access += f" OR {changed(fields, private)}"
    access_filter = "" if inputs.access else private
    insert = (
        f"EXISTS (SELECT 1 FROM new_rows{access_filter})" if route.private else "false"
    )
    delete = (
        f"EXISTS (SELECT 1 FROM old_rows{access_filter})" if route.private else "false"
    )
    # A build that sees a concurrent promotion must also see this write.
    # Enter before checking scope, inside the metric branch for score triggers.
    return f"""
    LOCK TABLE search_v2_index_versions IN ROW EXCLUSIVE MODE;
    IF TG_OP = 'UPDATE' THEN
        content_changed := {content};
        access_changed := {access};
    ELSIF TG_OP = 'INSERT' THEN
        content_changed := EXISTS (SELECT 1 FROM new_rows{shared});
        access_changed := {insert};
    ELSIF TG_OP = 'DELETE' THEN
        content_changed := EXISTS (SELECT 1 FROM old_rows{shared});
        access_changed := {delete};
    ELSE
        content_changed := true;
        access_changed := {str(route.private).lower()};
    END IF;
"""


def _scoped_handler(table: str, changes: str) -> str:
    """Keep the deployed trigger bindings while replacing their function bodies."""
    name = postgresql.dialect().identifier_preparer.quote("search_v2_" + table)
    return f"""
CREATE OR REPLACE FUNCTION {name}() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    content_changed boolean;
    access_changed boolean;
BEGIN
    {changes}
    IF content_changed OR access_changed THEN
        PERFORM search_v2_advance(content_changed, access_changed);
    END IF;
    RETURN NULL;
END;
$$
"""


def _replace(sql: str) -> str:
    """Replace a deployed trigger function without detaching its triggers."""
    return sql.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)


def _handlers(*, restore: bool) -> list[str]:
    """Render the publication routes or restore each prior migration's SQL."""
    handlers = []
    render = _REVISIONS["_handler"]
    for table, inputs in _REVISIONS["_INPUTS"].items():
        route = _ROUTES[table]
        if route == _ACCESS and not inputs.content:
            continue
        if restore:
            handlers.append(_replace(render(table, inputs)))
        elif route is None:
            handlers.append(
                f"CREATE OR REPLACE FUNCTION search_v2_{table}() RETURNS trigger "
                "LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END; $$"
            )
        elif route == _ACCESS:
            fields = " ".join(
                dict.fromkeys((inputs.content + " " + inputs.access).split())
            )
            live = inputs._replace(content="", access=fields)
            sql = render(table, live)
            if inputs.row_update:
                # Preserve the outcome row trigger's once-per-transaction update.
                sql = sql.replace(
                    "search_v2_advance(true, false)", "search_v2_advance(false, true)"
                )
            handlers.append(_replace(sql))
        else:
            handlers.append(_scoped_handler(table, _scoped_changes(table, route)))
    if restore:
        handlers.append(_replace(_SCORES["_INVALIDATE"]))
    else:
        branches = [
            f"TG_TABLE_NAME = '{table}' THEN {_scoped_changes(table, route)}"
            for table in _SCORES["_TABLES"]
            if (route := _ROUTES[table]) is not None
        ]
        changes = "IF " + " ELSIF ".join(branches) + " ELSE RETURN NULL; END IF;"
        handlers.append(_scoped_handler("score_changed", changes))
    return handlers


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
    for handler in _handlers(restore=False):
        # bounded: replace one function per changed revision handler
        op.execute(handler)


def downgrade() -> None:
    """Restore the original revision functions and drop publication metadata."""
    for handler in _handlers(restore=True):
        # bounded: restore each changed function in place
        op.execute(handler)
    op.drop_table("search_v2_index_versions")
