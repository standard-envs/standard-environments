"""The launcher declaration has private, optional task-version storage."""

import json
from datetime import UTC, datetime
from pathlib import Path
from runpy import run_path
from unittest.mock import Mock, call, patch
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import CustomBenchmarkTask, Task
from ge_api.db.zero_publication import granted, load_document
from ge_api.schemas import TaskDetail, TaskRead
from ge_api.services.custom_benchmarks import MemberRow
from ge_api.services.public_benchmarks import _public_task
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility

_COLUMN = "launcher_input_declaration"
_ARCHIVE = "sha256:" + "a" * 64
_DECLARATION = {"archive_digest": _ARCHIVE}
_MIGRATION = (
    Path(__file__).parents[1]
    / "migrations/versions/20261226_task_launcher_input_declaration.py"
)


def test_launcher_declaration_maps_to_nullable_jsonb() -> None:
    """An absent declaration binds as SQL NULL and has no default."""
    column = Task.__table__.c[_COLUMN]
    assert isinstance(column.type, postgresql.JSONB)
    assert column.nullable
    assert column.default is None
    assert column.server_default is None
    bind = column.type.bind_processor(postgresql.dialect())
    assert bind is not None
    assert bind(None) is None
    assert json.loads(bind(_DECLARATION)) == _DECLARATION


def test_ordinary_task_select_defers_the_launcher_declaration() -> None:
    """An ORM row read excludes the declaration unless it asks for it."""
    dialect = postgresql.dialect()
    assert _COLUMN not in str(sa.select(Task).compile(dialect=dialect))
    assert _COLUMN in str(
        sa.select(Task.launcher_input_declaration).compile(dialect=dialect)
    )


def test_migration_adds_and_drops_only_the_launcher_declaration() -> None:
    """The revision adds one nullable JSONB column without a default."""
    migration = run_path(str(_MIGRATION))
    upgrade, downgrade = migration["upgrade"], migration["downgrade"]
    operations = Mock()
    with patch.dict(upgrade.__globals__, op=operations):
        upgrade()
        downgrade()

    assert [entry[0] for entry in operations.mock_calls] == [
        "add_column",
        "drop_column",
    ]
    table, column = operations.add_column.call_args.args
    assert table == "tasks"
    assert column.name == _COLUMN
    assert isinstance(column.type, postgresql.JSONB)
    assert column.nullable
    assert column.default is None
    assert column.server_default is None
    assert operations.drop_column.call_args == call("tasks", _COLUMN)


def test_populated_declaration_stays_out_of_task_projections() -> None:
    """The list, detail, and public member projections omit a populated value."""
    task = Task(
        task_id=UUID(int=1),
        org="acme",
        name="demo",
        version=1,
        digest="sha256:" + "b" * 64,
        archive_digest=_ARCHIVE,
        state=ReviewState.ACCEPTED,
        provenance=TaskProvenance.CONTRIBUTED,
        visibility=TaskVisibility.PRIVATE,
        contributor_id="owner",
        title="Demo",
        tags=[],
        app_slugs=[],
        has_structured_prompt=False,
        has_golden_trajectory=False,
        created_at=datetime(2026, 12, 26, tzinfo=UTC),
        launcher_input_declaration=_DECLARATION,
    )
    private_read = TaskRead.model_validate(task).model_dump()
    assert private_read["visibility"] == TaskVisibility.PRIVATE
    assert _COLUMN not in private_read

    task.visibility = TaskVisibility.LISTED
    detail = TaskDetail.model_validate(task).model_dump()
    assert detail["visibility"] == TaskVisibility.LISTED
    assert _COLUMN not in detail

    membership = CustomBenchmarkTask(
        benchmark_id=UUID(int=2),
        ordinal=0,
        task_id=task.task_id,
        task_digest=task.digest,
    )
    member = MemberRow(
        membership, task, run_count=0, graded_trial_count=0, can_run=True
    )
    public = _public_task(member, TaskRead.model_validate(task)).model_dump()
    assert public["title"] == "Demo"
    assert _COLUMN not in public


def test_zero_grants_exclude_the_launcher_declaration() -> None:
    """Neither the publication nor server-only reads grant the column."""
    assert all(_COLUMN not in table["columns"] for table in granted(load_document()))
