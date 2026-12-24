"""The 24 Dec migration marks only the trace re-reads queued without their mark."""

from datetime import timedelta
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock, patch

import pytest
import sqlglot
from sqlglot import exp
from sqlglot.executor import execute

from ge_api.services.score_projection import REREADS_FLAGGED_AT

PATH = Path(__file__).parents[1] / "migrations/versions/20261224_mark_old_rereads.py"
#: An old re-read as production held it: its job over days before, no mark.
OLD = {
    "queue_id": 1,
    "job_id": "j",
    "drain_only": False,
    "queued_at": "2026-12-24 02:07:49+00",
    "finished_at": "2026-12-22 20:00:00+00",
}


@pytest.fixture(name="migration")
def _migration() -> ModuleType:
    """The migration module, loaded outside Alembic's runner."""
    spec = spec_from_file_location("mark_old_rereads", PATH)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _marked(migration: ModuleType, row: dict[str, object]) -> bool:
    """Whether the migration's own SELECT picks a queue row and its job, run by
    sqlglot on plain dicts."""
    select = sqlglot.parse_one(migration.MARK, read="postgres").find(exp.Select)
    assert select is not None
    select.set("locks", None)  # the executor has no locks
    queue = {k: v for k, v in row.items() if k != "finished_at"}
    jobs = [{"job_id": "j", "finished_at": row["finished_at"]}]
    found = execute(
        select,
        tables={"score_refresh_queue": [queue], "job_submissions": jobs},
    )
    return bool(found.rows)


@pytest.mark.parametrize(
    ("change", "marked"),
    [
        ({}, True),
        ({"queued_at": "2026-12-24 07:03:12+00"}, True),
        ({"drain_only": True}, False),
        ({"queued_at": "2026-12-24 01:58:00+00"}, False),
        ({"queued_at": "2026-12-24 07:07:47+00"}, False),
        ({"finished_at": "2026-12-24 02:30:00+00"}, False),
        ({"finished_at": None}, False),
        ({"job_id": None}, False),
    ],
    ids=[
        "first-old-row",
        "last-old-row",
        "already-marked",
        "a-run-end-that-failed-before-rereads-began",
        "queued-with-the-mark-live",
        "job-ended-after-rereads-began",
        "job-still-going",
        "names-no-job",
    ],
)
def test_only_an_old_reread_is_marked(
    migration: ModuleType, change: dict[str, object], marked: bool
) -> None:
    """A row that may end its run, or that a person's later change queued, stays."""
    assert _marked(migration, OLD | change) is marked


def test_the_drain_knows_which_rows_were_marked_by_their_time(migration) -> None:
    """Its `REREADS_FLAGGED_AT` is the first moment this migration marks no row of."""
    before = REREADS_FLAGGED_AT - timedelta(seconds=1)
    for moment, marked in ((before, True), (REREADS_FLAGGED_AT, False)):
        assert _marked(migration, OLD | {"queued_at": f"{moment}"[:22]}) is marked


def test_the_mark_skips_rows_a_drain_holds(migration: ModuleType) -> None:
    """A drain holds its family's rows for minutes and a migration waits two seconds,
    so a wait here would fail the release."""
    lock = sqlglot.parse_one(migration.MARK, read="postgres").find(exp.Lock)
    assert lock is not None
    assert lock.args["wait"] is False
    assert [table.name for table in lock.expressions] == ["q"]


@pytest.mark.parametrize(
    ("source", "written_by", "dropped"),
    [
        ("score_refresh_queue", 7, True),
        ("score_refresh_queue", 6, False),
        ("tasks", 7, False),
    ],
    ids=["its-own", "another-session", "an-earlier-revision-in-its-transaction"],
)
def test_only_the_marks_own_asks_are_dropped(
    migration: ModuleType, source: str, written_by: int, dropped: bool
) -> None:
    """Any other ask is a change some reader has yet to see. The migration runs here
    as transaction 7."""

    def running(node: exp.Expression) -> exp.Expression:
        """The running transaction's id, which only Postgres knows, as 7."""
        mine = isinstance(node, exp.Cast) and node.this.name == "pg_current_xact_id"
        return exp.Literal.number(7) if mine else node

    delete = sqlglot.parse_one(migration.FORGET, read="postgres").transform(running)
    asks = {"reader_change_asks": [{"source": source, "xmin": written_by}]}
    picked = exp.select("source").from_("reader_change_asks")
    picked.set("where", delete.args.get("where"))
    assert bool(execute(picked, tables=asks).rows) is dropped


def test_its_own_asks_are_dropped_after_the_mark(migration: ModuleType) -> None:
    """The mark's trigger writes the asks, so a drop before it would leave them all."""
    with patch.object(migration, "op", MagicMock()) as op:
        migration.upgrade()
    ran = op.get_bind().exec_driver_sql.call_args_list
    assert [call.args[0] for call in ran] == [migration.MARK, migration.FORGET]
