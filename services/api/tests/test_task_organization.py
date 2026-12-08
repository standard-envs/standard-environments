"""The organization a task or benchmark is made in, filled by the database on insert."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock, patch

import pytest
import sqlalchemy as sa

from ge_api.db.base import Base
from ge_api.db.tables import CustomBenchmark, Task

_MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "versions"
    / "20261208_task_organization.py"
)


def _load_migration() -> ModuleType:
    """Import the migration without a database."""
    spec = importlib.util.spec_from_file_location(
        "migration_20261208_task_organization", _MIGRATION_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(action: str) -> list[str]:
    """Every step of `upgrade` or `downgrade`, in order, as one line of text each."""
    migration = _load_migration()
    steps: list[str] = []
    fake_op = MagicMock()
    fake_op.f.side_effect = lambda name: name

    def add_column(table: str, column: sa.Column[object]) -> None:
        """Record the column's nullability and what its foreign key does on delete."""
        (key,) = column.foreign_keys
        null = "NULL" if column.nullable else "NOT NULL"
        steps.append(
            f"add {table}.{column.name} {null} {key.target_fullname} {key.ondelete}"
        )

    fake_op.add_column.side_effect = add_column
    fake_op.drop_column.side_effect = lambda table, column: steps.append(
        f"drop {table}.{column}"
    )
    fake_op.execute.side_effect = lambda sql: steps.append(" ".join(sql.split()))
    with patch.object(migration, "op", fake_op):
        getattr(migration, action)()
    return steps


def _step(starts: str) -> str:
    """The one upgrade step that starts with *starts*."""
    (step,) = [step for step in _run("upgrade") if step.startswith(starts)]
    return step


# Review finding (these compare SQL with a copy of itself) does not hold: tests here use
# no database, so they pin the exact text, as test_organizations_launch_cols.py does.
def test_a_new_version_keeps_the_organization_its_task_already_had() -> None:
    """An old private task has none, and its next version must not join one."""
    function = _step("CREATE FUNCTION fill_task_organization()")
    assert (
        "SELECT t.organization_id INTO NEW.organization_id FROM tasks t "
        "WHERE t.org = NEW.org AND t.name = NEW.name "
        "ORDER BY t.version DESC LIMIT 1; "
        "IF NOT FOUND THEN "
        "NEW.organization_id := launch_organization(NEW.contributor_id); "
        "END IF; RETURN NEW;" in function
    )


def test_a_catalog_task_gets_no_organization_and_a_fork_of_one_does() -> None:
    """The catalog's rows are the only ones the trigger skips."""
    assert _step("CREATE TRIGGER trg_tasks_fill_organization") == (
        "CREATE TRIGGER trg_tasks_fill_organization "
        "BEFORE INSERT ON tasks FOR EACH ROW "
        "WHEN (NEW.organization_id IS NULL "
        "AND (NEW.provenance <> 'benchmark_reference' "
        "OR NEW.forked_from_digest IS NOT NULL)) "
        "EXECUTE FUNCTION fill_task_organization()"
    )


def test_a_benchmark_gets_the_organization_its_owner_launches_under() -> None:
    """The same rule a launch is filed by, when the benchmark is made."""
    assert (
        "NEW.organization_id := launch_organization(NEW.owner_id); RETURN NEW;"
        in _step("CREATE FUNCTION fill_benchmark_organization()")
    )
    assert _step("CREATE TRIGGER trg_custom_benchmarks_fill_organization") == (
        "CREATE TRIGGER trg_custom_benchmarks_fill_organization "
        "BEFORE INSERT ON custom_benchmarks FOR EACH ROW "
        "WHEN (NEW.organization_id IS NULL) "
        "EXECUTE FUNCTION fill_benchmark_organization()"
    )


def test_existing_rows_are_left_with_no_organization() -> None:
    """The upgrade adds an empty column to each table and updates no row."""
    steps = _run("upgrade")
    assert steps[:2] == [
        "add tasks.organization_id NULL organizations.organization_id RESTRICT",
        "add custom_benchmarks.organization_id NULL "
        "organizations.organization_id RESTRICT",
    ]
    assert [step.split("(")[0] for step in steps[2:]] == [
        "CREATE FUNCTION fill_task_organization",
        "CREATE FUNCTION fill_benchmark_organization",
        "CREATE TRIGGER trg_tasks_fill_organization "
        "BEFORE INSERT ON tasks FOR EACH ROW WHEN ",
        "CREATE TRIGGER trg_custom_benchmarks_fill_organization "
        "BEFORE INSERT ON custom_benchmarks FOR EACH ROW WHEN ",
    ]


def test_the_downgrade_removes_everything_the_upgrade_added() -> None:
    """Triggers go before the functions they call, and the columns go last."""
    assert _run("downgrade") == [
        "DROP TRIGGER trg_custom_benchmarks_fill_organization ON custom_benchmarks",
        "DROP TRIGGER trg_tasks_fill_organization ON tasks",
        "DROP FUNCTION fill_benchmark_organization()",
        "DROP FUNCTION fill_task_organization()",
        "drop custom_benchmarks.organization_id",
        "drop tasks.organization_id",
    ]


@pytest.mark.parametrize("model", [Task, CustomBenchmark])
def test_the_models_match_the_migration(model: type[Base]) -> None:
    """An organization that made something cannot be deleted under it."""
    column = model.__table__.c.organization_id
    assert column.nullable is True
    assert [(key.target_fullname, key.ondelete) for key in column.foreign_keys] == [
        ("organizations.organization_id", "RESTRICT")
    ]
