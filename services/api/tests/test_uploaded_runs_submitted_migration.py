"""The 25 Dec migration submits each uploaded run at its upload, in the order run."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock, patch

import pytest
import sqlglot
from sqlglot import exp
from sqlglot.executor import execute

PATH = (
    Path(__file__).parents[1]
    / "migrations/versions/20261225_uploaded_runs_submitted.py"
)
RAN = "2026-01-05 09:00:00+00"
UPLOADED = "2026-01-06 12:00:00+00"
#: An uploaded run as the importer stored it before: submitted at its own start.
OLD: dict[str, object] = {
    "job_id": "a",
    "imported_history": "{}",
    "started_at": RAN,
    "submitted_at": RAN,
}


@pytest.fixture(name="migration")
def _migration() -> ModuleType:
    """The migration module, loaded outside Alembic's runner."""
    spec = spec_from_file_location("uploaded_runs_submitted", PATH)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _moved(migration: ModuleType, *jobs: dict[str, object]) -> list[tuple[str, str]]:
    """The runs the migration's own SELECT moves and the upload each moves to, in the
    order of its window, which sqlglot's executor cannot run on plain dicts."""
    select = sqlglot.parse_one(migration.SUBMIT, read="postgres").find(exp.Select)
    assert select is not None
    window = select.find(exp.Window)
    assert window is not None
    order = [key.sql() for key in window.args["partition_by"]]
    order += [key.sql() for key in window.args["order"].expressions]
    picked = select.copy()
    picked.set("expressions", [])
    picked = picked.select("s.job_id", "t.ingested_at")
    trials = [
        {"job_id": job["job_id"], "ingested_at": job.get("uploaded", UPLOADED)}
        for job in jobs
    ]
    rows = [{k: v for k, v in job.items() if k != "uploaded"} for job in jobs]
    found = execute(
        picked.order_by(*order), tables={"job_submissions": rows, "trials": trials}
    )
    return [tuple(row) for row in found.rows]


@pytest.mark.parametrize(
    ("change", "moved"),
    [
        ({}, True),
        ({"imported_history": None}, False),
        ({"submitted_at": UPLOADED}, False),
        ({"started_at": None, "submitted_at": UPLOADED}, False),
    ],
    ids=["old-upload", "any-other-run", "already-moved", "recorded-no-start"],
)
def test_only_an_upload_submitted_at_its_start_moves(
    migration: ModuleType, change: dict[str, object], moved: bool
) -> None:
    """Any other run stays, an admin import too, and a second migration moves none."""
    assert _moved(migration, OLD | change) == ([("a", UPLOADED)] if moved else [])


def test_runs_of_one_upload_keep_the_order_they_ran(migration: ModuleType) -> None:
    """The later of two regrades still counts after both take their upload's moment."""
    later = "2026-01-05 10:00:00+00"
    jobs: list[dict[str, object]] = [
        OLD | {"job_id": "a", "started_at": later, "submitted_at": later},
        OLD | {"job_id": "b"},
        OLD | {"job_id": "c", "uploaded": "2026-01-05 12:00:00+00"},
    ]
    assert [job for job, _ in _moved(migration, *jobs)] == ["c", "b", "a"]


def test_every_uploads_list_row_is_asked_for_again(migration: ModuleType) -> None:
    """A row stored before its version was read from the import shows the pushed one."""
    ask = sqlglot.parse_one(migration.ASK, read="postgres")
    jobs = [OLD, OLD | {"job_id": "b", "submitted_at": UPLOADED}]
    hosted = {**OLD, "job_id": "c", "imported_history": None}
    found = execute(ask.expression, tables={"job_submissions": [*jobs, hosted]})
    assert found.rows == [("a",), ("b",)]
    assert ask.args["conflict"] is not None


def test_a_downgrade_puts_the_start_back(migration: ModuleType) -> None:
    """An upload that recorded no start keeps its moment, as it did before."""
    with patch.object(migration, "op", MagicMock()) as op:
        migration.downgrade()
    [update] = [
        sqlglot.parse_one(str(call.args[0]), read="postgres")
        for call in op.execute.call_args_list
        if "UPDATE" in str(call.args[0])
    ]
    assert [set_.sql() for set_ in update.expressions] == ["submitted_at = started_at"]
    picked = exp.select("job_id").from_("job_submissions")
    picked.set("where", update.args.get("where"))
    untimed = OLD | {"job_id": "b", "started_at": None, "submitted_at": UPLOADED}
    hosted = OLD | {"job_id": "c", "imported_history": None}
    found = execute(picked, tables={"job_submissions": [OLD, untimed, hosted]})
    assert found.rows == [("a",)]
