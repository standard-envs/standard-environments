"""Contracts for the all-zero mark that asks for a standalone task refresh."""

import re
from io import StringIO

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.util import load_python_file

from ge_api.services.run_visibility import account_run_keys
from ge_api.services.task_run_times import TIMINGS
from ge_api.testing import API_ROOT

_MIGRATIONS = str(API_ROOT / "migrations/versions")
_STANDALONE = "'00000000-0000-0000-0000-000000000000'::uuid"
_CONTENT = {
    "tasks": True,
    "task_metadata_documents": True,
    "task_search_mcps": True,
    "task_search_metrics": True,
    "task_taxonomy_assignments": False,
    "trial_outcomes": False,
}
_LATE = ("run_list_keys", "trial_metric_values", "task_run_returns", "job_submissions")
_NAMES = {f"mark_benchmark_search_{table}" for table in _CONTENT} | {
    f"search_v2_{table}" for table in _LATE
}


def _functions(filename: str, direction: str) -> tuple[dict[str, str], str]:
    """Render each function a migration defines, and whatever SQL is left over."""
    migration = load_python_file(_MIGRATIONS, filename)
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output}
    )
    with Operations.context(context):
        getattr(migration, direction)()
    pattern = r"CREATE (?:OR REPLACE )?FUNCTION (\w+)\(([^$]*)\$\$(.*?)\$\$;?"
    ddl = output.getvalue()
    found = {name: body for name, _, body in re.findall(pattern, ddl, re.DOTALL)}
    return found, re.sub(pattern, "", ddl, flags=re.DOTALL).replace(";", "").strip()


def _marks(name: str) -> str:
    """Flatten the upgraded function so an assertion ignores line breaks."""
    functions, _ = _functions("20261231_standalone_search_marks.py", "upgrade")
    return " ".join(functions[name].split())


@pytest.mark.parametrize(("table", "versioned"), _CONTENT.items())
def test_private_edits_mark_the_standalone_refresh(table: str, versioned: bool) -> None:
    """An edit outside every current publication must leave a mark to rebuild from."""
    body = _marks(f"mark_benchmark_search_{table}")
    digest = " AND pinned.task_digest = c.digest" if versioned else ""
    for event in ("INSERT", "DELETE", "UPDATE"):
        branch = body.split(f"WHEN '{event}' THEN")[1].split("; ")[0]
        assert f"SELECT DISTINCT coalesce(pinned.dataset_id, {_STANDALONE})" in branch
        assert " c LEFT JOIN ( " in branch, "an unpinned task lost its row"
        pinned = branch.split("LEFT JOIN (")[1]
        assert (
            "JOIN canonical_dataset_publications p USING (dataset_id) WHERE NOT EXISTS "
            "( SELECT 1 FROM canonical_dataset_publications newer"
        ) in pinned
        on, _, gate = pinned.split(" ) pinned ON ")[1].partition(" WHERE ")
        assert on.removesuffix(")") == f"pinned.task_id = c.task_id{digest}"
        assert bool(gate) == (table == "trial_outcomes"), "a pinned mark may be lost"


_KEYED = "JOIN run_list_keys k ON k.job_id = o.job_id AND k.key IN ("


@pytest.mark.parametrize(
    ("name", "gates"),
    [
        (
            "mark_benchmark_search_trial_outcomes",
            (
                "WHERE pinned.dataset_id IS NOT NULL OR EXISTS ( SELECT 1 "
                "FROM run_list_keys k WHERE k.job_id = c.job_id AND k.key IN (",
            ),
        ),
        (
            "search_v2_trial_metric_values",
            (f"trial_outcomes o ON o.root_trial_id = c.trial_id {_KEYED}",),
        ),
        (
            "search_v2_job_submissions",
            (
                f"changed JOIN trial_outcomes o USING (job_id) {_KEYED}",
                "changed c JOIN trials t USING (job_id) "
                f"JOIN trial_outcomes o ON o.root_trial_id = t.trial_id {_KEYED}",
            ),
        ),
    ],
)
def test_private_runs_cannot_request_a_shared_build(
    name: str, gates: tuple[str, ...]
) -> None:
    """ADR-0119: every read of a run for the mark requires a shared audience key."""
    branches = re.findall(
        rf"dataset_ids := ARRAY\(WITH changed.*?{_STANDALONE}(.*?); ", _marks(name)
    )
    assert len(branches) == 3
    for branch in branches:
        assert all(gate in branch for gate in gates)
        reads = max(branch.count("trial_outcomes o"), 1)
        assert reads == len(gates) == branch.count("k.key IN (")


@pytest.mark.parametrize(
    ("table", "fields", "watched", "reads"),
    [
        ("run_list_keys", "job_id, key", " WHERE key IN (", 1),
        (
            "trial_metric_values",
            "trial_id, metric_key, complete, value",
            " WHERE metric_key IN (",
            1,
        ),
        ("task_run_returns", "fork_task_id, parent_task_id", "", 0),
        ("job_submissions", "job_id", " WHERE purged_at IS NOT NULL", 2),
    ],
)
def test_late_run_changes_keep_the_access_wake_and_add_a_mark(
    table: str, fields: str, watched: str, reads: int
) -> None:
    """The rollup needs a durable mark; open pages still need the access notice."""
    deployed, _ = _functions("20261229_search_v2_index_versions.py", "upgrade")
    before = " ".join(deployed[f"search_v2_{table}"].split())
    after = _marks(f"search_v2_{table}")
    kept, ending = before.rsplit("RETURN NULL;", 1)
    assert after.startswith(kept)
    assert after.endswith(ending)
    block = after.removeprefix(kept)
    for event, sources in {
        "INSERT": ("new_rows",),
        "DELETE": ("old_rows",),
        "UPDATE": ("old_rows", "new_rows"),
    }.items():
        branch = block.split(f"WHEN '{event}' THEN")[1].split("; ")[0]
        assert _STANDALONE in branch
        assert branch.count("JOIN trial_outcomes o") == reads
        assert branch.count("WHERE o.authoritative") == reads
        assert reads or branch.endswith("WHERE EXISTS (SELECT 1 FROM changed))")
        for source in sources:
            assert f"SELECT {fields} FROM {source}{watched}" in branch
    assert "PERFORM mark_benchmark_search_stale(dataset_ids); RETURN NULL;" in block


def test_marks_read_the_keys_and_timings_of_the_rollup() -> None:
    """A key or timing the rollup adds must also wake the next build."""
    marks = " ".join(_marks(name).split("dataset_ids uuid[]")[-1] for name in _NAMES)
    for column, values in (
        ("metric_key", TIMINGS.values()),
        ("key", account_run_keys()),
    ):
        predicates = re.findall(rf"\b{column} IN \(([^)]+)\)", marks)
        assert predicates
        for predicate in predicates:
            assert set(re.findall(r"'([^']+)'", predicate)) == set(values)


@pytest.mark.parametrize("name", sorted(_NAMES))
def test_a_truncate_marks_standalone_tasks(name: str) -> None:
    """A truncate exposes no rows, so it has to mark every projection."""
    truncate = _marks(name).rsplit("ELSE", 1)[1]
    assert f"UNION ALL SELECT {_STANDALONE})" in truncate


def test_the_migration_only_replaces_functions_and_restores_them() -> None:
    """Attached triggers take no table lock, and a downgrade loses no parent route."""
    upgraded, extra = _functions("20261231_standalone_search_marks.py", "upgrade")
    restored, left = _functions("20261231_standalone_search_marks.py", "downgrade")
    assert (extra, left) == ("", "")
    parents: dict[str, str] = {}
    for filename in (
        "20261229_search_v2_index_versions.py",
        "20261231_benchmark_search_tables.py",
    ):
        parents |= _functions(filename, "upgrade")[0]
    assert upgraded.keys() == restored.keys() == _NAMES
    assert restored == {name: parents[name] for name in _NAMES}
