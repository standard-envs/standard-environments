"""Mark standalone task and late run changes for the ranked search rebuild."""

from pathlib import Path
from runpy import run_path
from typing import Any

from alembic import op

revision = "9a25b0eb8b98"
down_revision = "af60a6878c3b"
branch_labels = None
depends_on = None

_MIGRATIONS = Path(__file__).parent
_SEARCH = run_path(str(_MIGRATIONS / "20261231_benchmark_search_tables.py"))
_VERSIONS = run_path(str(_MIGRATIONS / "20261229_search_v2_index_versions.py"))
_INPUTS = _SEARCH["_INPUTS"]
_Route = _SEARCH["_Route"]
# No publication has this ID. The writer reads it as every standalone task.
_STANDALONE = "'00000000-0000-0000-0000-000000000000'::uuid"
_AUDIENCE = _INPUTS["run_list_keys"].where.removeprefix(" WHERE ")
_TIMING = _INPUTS["trial_metric_values"].where.removeprefix(" WHERE ")


def _datasets(source: str, digest: str = "", where: str = "") -> str:
    """Select each changed task's current publications, or the standalone mark."""
    # One read of the changed rows: a second made a 20,000-row write 4 times slower.
    return f"""SELECT DISTINCT coalesce(pinned.dataset_id, {_STANDALONE})
    FROM {source} c LEFT JOIN (
        SELECT m.task_id, m.task_digest, p.dataset_id FROM canonical_dataset_tasks m
        {_SEARCH["_PUBLICATIONS"]}
    ) pinned ON pinned.task_id = c.task_id{digest}{where}"""


_VERSION = _datasets("changed", " AND pinned.task_digest = c.digest")
_CONTENT = {
    "tasks": _VERSION,
    "task_metadata_documents": _VERSION,
    "task_search_mcps": _VERSION,
    "task_search_metrics": _VERSION,
    "task_taxonomy_assignments": _datasets("changed"),
    # ADR-0119: a run outside the shared audiences cannot request a build.
    "trial_outcomes": _datasets(
        """(SELECT task_id, job_id FROM changed
        UNION SELECT t.task_id, c.job_id FROM changed c
        JOIN trials t ON t.trial_id = c.root_trial_id AND t.task_id IS NOT NULL)""",
        where=f"""
    WHERE pinned.dataset_id IS NOT NULL OR EXISTS (
        SELECT 1 FROM run_list_keys k WHERE k.job_id = c.job_id AND k.{_AUDIENCE})""",
    ),
}


def _late(fields: str, run: str, predicate: str = "") -> Any:
    """Route a late change that reaches *run* to the standalone mark."""
    return _Route(fields, f"SELECT {_STANDALONE} WHERE EXISTS ({run})", predicate)


# search_metrics_rollup and task_run_times read authoritative outcomes by these keys.
_SHARED = f"""JOIN run_list_keys k ON k.job_id = o.job_id AND k.{_AUDIENCE}
    WHERE o.authoritative"""
_LATE = {
    "run_list_keys": _late(
        _INPUTS["run_list_keys"].content,
        "SELECT 1 FROM changed JOIN trial_outcomes o USING (job_id) "
        "WHERE o.authoritative",
        _AUDIENCE,
    ),
    "trial_metric_values": _late(
        _INPUTS["trial_metric_values"].content,
        "SELECT 1 FROM changed c "
        f"JOIN trial_outcomes o ON o.root_trial_id = c.trial_id {_SHARED}",
        _TIMING,
    ),
    "task_run_returns": _late(
        _INPUTS["task_run_returns"].content, "SELECT 1 FROM changed"
    ),
    # A purge hides the job's own outcomes and any regrade of its trials.
    "job_submissions": _late(
        "job_id",
        f"""SELECT 1 FROM changed JOIN trial_outcomes o USING (job_id) {_SHARED}
        UNION ALL SELECT 1 FROM changed c JOIN trials t USING (job_id)
        JOIN trial_outcomes o ON o.root_trial_id = t.trial_id {_SHARED}""",
        "purged_at IS NOT NULL",
    ),
}


def _marking(table: str, route: Any) -> str:
    """Render the parent's handler, adding the standalone mark to a truncate."""
    every = "SELECT dataset_id FROM canonical_dataset_publications"
    return _SEARCH["_handler"](table, route).replace(
        f"ARRAY({every})", f"ARRAY({every} UNION ALL SELECT {_STANDALONE})"
    )


def _deployed(table: str) -> str:
    """Render the parent revision's body for one input trigger function."""
    name = f"FUNCTION search_v2_{table}()"
    (body,) = (sql for sql in _VERSIONS["_handlers"](restore=False) if name in sql)
    return body


def upgrade() -> None:
    """Replace the trigger functions in place, leaving every trigger attached."""
    for table, datasets in _CONTENT.items():
        route = _SEARCH["_ROUTES"][table]._replace(datasets=datasets)
        sql = _marking(table, route)
        # bounded: replace one function per content table
        op.execute(_VERSIONS["_replace"](sql))
    for table, route in _LATE.items():
        block = _marking(table, route).split("$$")[1].strip()
        head, tail = _deployed(table).rsplit("RETURN NULL;", 1)
        # bounded: replace one function per late run table
        op.execute(f"{head}{block}{tail}")


def downgrade() -> None:
    """Restore each function to its body in the parent revision."""
    for table in _CONTENT:
        sql = _SEARCH["_handler"](table, _SEARCH["_ROUTES"][table])
        # bounded: restore one function per content table
        op.execute(_VERSIONS["_replace"](sql))
    for table in _LATE:
        # bounded: restore one function per late run table
        op.execute(_deployed(table))
