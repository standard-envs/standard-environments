"""Offline contracts for public scores, rollups and search invalidation."""

import re
from dataclasses import fields
from io import StringIO

from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.util import load_python_file
from sqlalchemy import CheckConstraint
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateColumn

from ge_api.db import tables
from ge_api.services.public_score_adapters import (
    RuntimeUnit,
    ScoreUnit,
    TaskPublicScoreSnapshotRecord,
)
from ge_api.testing import API_ROOT

_SNAPSHOTS = ("task_public_score_snapshots", "benchmark_public_score_snapshots")
_METRICS = ("task_search_metrics", "benchmark_search_metrics")
_NANOSECONDS = "20261229_public_score_nanoseconds.py"


def _ddl(
    direction: str = "upgrade", filename: str = "20261229_public_score_storage.py"
) -> str:
    """Run the migration against the PostgreSQL offline executor."""
    folder = API_ROOT / "migrations/versions"
    assert (folder / filename).is_file(), "missing public score migration"
    migration = load_python_file(str(folder), filename)
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output}
    )
    with Operations.context(context):
        getattr(migration, direction)()
    return " ".join(output.getvalue().split())


def _table(ddl: str, table: str) -> str:
    """Isolate one table so a constraint on its sibling cannot mask a gap."""
    start = f"CREATE TABLE {table} ("
    assert start in ddl
    return ddl.split(start)[1].split(");")[0]


def _domain(body: str, column: str) -> set[str]:
    """Extract the values accepted by a closed text column."""
    match = re.search(rf"\b{column} IN \(([^)]+)\)", body)
    assert match, column
    return set(re.findall(r"'([^']+)'", match[1]))


def _runtime_check(ddl: str, table: str) -> str:
    """Find the replacement for this table's named runtime constraint."""
    name = f"ck_{table}_runtime"
    drop = f"ALTER TABLE {table} DROP CONSTRAINT {name};"
    add = f"ALTER TABLE {table} ADD CONSTRAINT {name} "
    assert drop in ddl and add in ddl
    assert ddl.index(drop) < ddl.index(add)
    return ddl.split(add)[1].split(";")[0]


def test_runtime_downgrade_restores_the_original_snapshot_checks() -> None:
    """Restore the original unit domain and runtime pairing on each table."""
    initial = _ddl()
    down = _ddl("downgrade", _NANOSECONDS)
    for table in _SNAPSHOTS:
        check = _runtime_check(down, table)
        assert _domain(check, "runtime_unit") == {
            "milliseconds",
            "seconds",
            "minutes",
            "hours",
        }
        assert check in _table(initial, table)


def test_scores_pin_the_imported_version_and_publication() -> None:
    """Check the cascading foreign keys to tasks and canonical publications."""
    ddl = _ddl()
    for name in (*_SNAPSHOTS, *_METRICS):
        body = _table(ddl, name)
        if name.startswith("task_"):
            assert "digest TEXT NOT NULL" in body
            assert (
                "FOREIGN KEY(task_id, digest) REFERENCES tasks (task_id, digest) "
                "ON DELETE CASCADE"
            ) in body
        else:
            assert (
                "FOREIGN KEY(dataset_id) REFERENCES canonical_dataset_publications "
                "(dataset_id) ON DELETE CASCADE"
            ) in body


def test_snapshot_keys_keep_splits_and_source_revisions_distinct() -> None:
    """Reimporting a total cannot overwrite a split or a different source."""
    ddl = _ddl()
    for name, subject in zip(
        _SNAPSHOTS, ("task_id, benchmark", "dataset_id, split_name"), strict=True
    ):
        body = _table(ddl, name)
        assert (
            f"PRIMARY KEY ({subject}, source_adapter, source_url, source_revision)"
        ) in body
        assert "imported_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in body
    assert "split_name TEXT DEFAULT '' NOT NULL" in _table(ddl, _SNAPSHOTS[1])


def test_snapshot_evidence_matches_the_adapter_domains() -> None:
    """Catch unsupported score and duration units and incomplete observations."""
    ddl = _ddl()
    upgrade = _ddl(filename=_NANOSECONDS)
    for name in _SNAPSHOTS:
        body = _table(ddl, name)
        assert _domain(body, "score_unit") == set(ScoreUnit)
        runtime = _runtime_check(upgrade, name)
        assert _domain(runtime, "runtime_unit") == set(RuntimeUnit)
        assert "model_count >= 1" in body
        assert "per_model_scores JSONB NOT NULL" in body
        assert "weakest_score <= strongest_score" in body
        for column in (
            "strongest_score",
            "weakest_score",
            "mean_score",
            "median_score",
        ):
            assert f"{column} BETWEEN 0 AND 1" in body
        for column in ("typical_runtime_sec", "runtime_field_name", "runtime_unit"):
            assert f"{column} IS NULL" in runtime
            assert f"{column} IS NOT NULL" in runtime
        assert "typical_runtime_sec > 0" in runtime
        assert "typical_runtime_sec < 'Infinity'::float8" in runtime
        assert "runtime_field_name ~ '[^[:space:]]'" in runtime


def test_snapshot_checks_validate_the_model_map() -> None:
    """Both tables require a numeric map consistent with the reported extremes."""
    ddl = _ddl()
    for table in _SNAPSHOTS:
        assert (
            "CHECK (public_score_models_valid(per_model_scores, score_unit, "
            "model_count, strongest_model, strongest_score, weakest_model, "
            "weakest_score))"
        ) in _table(ddl, table)
    assert "jsonb_typeof(scores) = 'object'" in ddl
    assert "count(*) = models AND bool_and(" in ddl
    assert "CASE WHEN jsonb_typeof(value) = 'number'" in ddl
    assert "value::numeric BETWEEN 0 AND 1" in ddl
    assert "value::double precision BETWEEN low AND high" in ddl
    assert "unit <> 'binary_pass' OR value::numeric IN (0, 1)" in ddl
    assert "scores ? strongest AND scores ? weakest" in ddl
    assert "key <> strongest OR value::double precision = high" in ddl
    assert "key <> weakest OR value::double precision = low" in ddl


def test_metrics_keep_audiences_and_measured_evidence_separate() -> None:
    """Check audience keys, score bounds and support for runtime-only rows."""
    ddl = _ddl()
    for table, subject in zip(_METRICS, ("task_id", "dataset_id"), strict=True):
        body = _table(ddl, table)
        assert f"PRIMARY KEY ({subject}, audience)" in body
        assert _domain(body, "audience") == {"public", "signed_in"}
        assert _domain(body, "source") == {
            "internal_ge",
            "public_leaderboard",
            "blended",
        }
        assert (
            "model_count = 0 AND strongest_score IS NULL AND weakest_score IS NULL "
            "AND mean_score IS NULL AND difficulty_band IS NULL "
            "AND typical_runtime_sec IS NOT NULL"
        ) in body
        assert "typical_runtime_sec > 0" in body
        assert "declared_agent_timeout_sec" not in body
        assert "weakest_score <= mean_score" in body
        assert "mean_score <= strongest_score" in body
    assert "scored_task_count <= total_task_count" in _table(ddl, _METRICS[1])


def test_writes_wake_content_and_downgrade_detaches_every_trigger() -> None:
    """Check statement triggers and their removal order for each table."""
    up, down = _ddl(), _ddl("downgrade")
    assert "search_v2_advance(true, false)" in up
    assert "IF NOT EXISTS (SELECT FROM new_rows) THEN RETURN NULL" in up
    assert "IF NOT EXISTS (SELECT FROM old_rows) THEN RETURN NULL" in up
    assert "SELECT * FROM old_rows EXCEPT ALL SELECT * FROM new_rows" in up
    assert "pg_notify" not in up
    assert "catalog_search_changed" not in up
    for table in (*_SNAPSHOTS, *_METRICS):
        for event in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
            match = re.search(
                rf"CREATE TRIGGER (search_v2_\w+) AFTER {event} ON {table} "
                r"([^;]*?)FOR EACH STATEMENT EXECUTE FUNCTION (\w+)\(\)",
                up,
            )
            assert match, (table, event)
            trigger, transition, handler = match.groups()
            if event in ("INSERT", "UPDATE"):
                assert "NEW TABLE AS new_rows" in transition
            if event in ("DELETE", "UPDATE"):
                assert "OLD TABLE AS old_rows" in transition
            assert f"CREATE FUNCTION {handler}()" in up
            drop = f"DROP TRIGGER {trigger} ON {table}"
            assert drop in down
            assert down.index(drop) < down.index(f"DROP TABLE {table}")
            assert down.index(drop) < down.index(f"DROP FUNCTION {handler}()")
    assert "DROP FUNCTION search_v2_advance" not in down


def test_exported_models_accept_the_adapter_fields_and_match_ddl() -> None:
    """Keep importer fields and the rollup identities in sync with storage."""
    ddl = _ddl()
    upgrade = _ddl(filename=_NANOSECONDS)
    for table, model in zip(
        (*_SNAPSHOTS, *_METRICS),
        (
            "TaskPublicScoreSnapshot",
            "BenchmarkPublicScoreSnapshot",
            "TaskSearchMetric",
            "BenchmarkSearchMetric",
        ),
        strict=True,
    ):
        assert model in tables.__all__
        mapped = getattr(tables, model).__table__
        assert mapped.name == table
        body = _table(ddl, table)
        key = ", ".join(mapped.primary_key.columns.keys())
        assert f"PRIMARY KEY ({key})" in body
        for column in mapped.columns:
            definition = CreateColumn(column).compile(dialect=postgresql.dialect())
            assert f"{definition}," in body, column.name
        checks = {
            constraint.name: f"CHECK ({constraint.sqltext})"
            for constraint in mapped.constraints
            if isinstance(constraint, CheckConstraint)
        }
        if table in _SNAPSHOTS:
            assert checks.pop(f"ck_{table}_runtime") == _runtime_check(upgrade, table)
        for check in checks.values():
            assert check in body
        if table == "task_public_score_snapshots":
            assert {f.name for f in fields(TaskPublicScoreSnapshotRecord)} <= set(
                mapped.columns.keys()
            )
