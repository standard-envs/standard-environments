"""Start-pass scans run by registered name, each EXPLAINed first and timed after,
against its baselines."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from test_repeated_work_alerts import MESSAGE_FILTER, _block, _pattern

from ge_api.services import (
    canonical_task_counts,  # noqa: F401  (registers its scans)
    publication_ranking,  # noqa: F401  (registers its scans)
    score_projection,
    start_scans,
)
from ge_api.services.startup_reconcile import run_startup_reconcile_pass
from ge_core.process_logging import PROCESS_LOG_FORMAT

TABLE = sa.table("start_scan_rows", sa.column("item_id"))


def _plan(total_cost: float) -> list[dict[str, Any]]:
    """An `EXPLAIN (FORMAT JSON)` result in the shape PostgreSQL returns it."""
    return [
        {
            "Plan": {
                "Node Type": "Unique",
                "Parallel Aware": False,
                "Async Capable": False,
                "Startup Cost": total_cost - 1.0,
                "Total Cost": total_cost,
                "Plan Rows": 1,
                "Plan Width": 16,
                "Plans": [],
            }
        }
    ]


def _sql(statement: Any) -> str:
    """Compile *statement* as PostgreSQL would receive it."""
    return str(statement.compile(dialect=postgresql.dialect()))


class _Conn:
    """Connection stub: EXPLAIN gets a recorded plan, any other read gets *rows*."""

    def __init__(self, plan: Any, rows: list[tuple[Any, ...]]) -> None:
        """Keep the plan EXPLAIN returns (an exception raises) and the scan's rows."""
        self.plan = plan
        self.rows = rows
        self.sql: list[str] = []
        self.savepoints = 0

    async def execute(self, statement: Any) -> MagicMock:
        """Record *statement*'s SQL and answer it."""
        sql = _sql(statement)
        self.sql.append(sql)
        result = MagicMock()
        if sql.startswith("EXPLAIN"):
            if isinstance(self.plan, Exception):
                raise self.plan
            result.scalar_one.return_value = self.plan
        result.all.return_value = self.rows
        result.scalars.return_value.all.return_value = [row[0] for row in self.rows]
        return result

    async def scalar(self, statement: Any) -> bool:
        """Grant the advisory lock."""
        self.sql.append(_sql(statement))
        return True

    def begin_nested(self) -> _Savepoint:
        """Open a savepoint around the EXPLAIN."""
        self.savepoints += 1
        return _Savepoint()

    async def rollback(self) -> None:
        """Do nothing."""

    async def commit(self) -> None:
        """Do nothing."""


class _Savepoint:
    """Savepoint stub that lets an exception through, as a rolled-back savepoint
    does."""

    async def __aenter__(self) -> None:
        """Enter the savepoint."""

    async def __aexit__(self, *_exc: object) -> bool:
        """Roll back on an exception and re-raise it."""
        return False


@pytest.fixture
def registered() -> Iterator[str]:
    """Register a one-column scan with a 225 cost and 2 s run baseline, then drop it."""
    name = "test_rows"
    start_scans.start_scan(name, cost=225.0, cold=2.0, warm=0.5, measured="2026-12-06")(
        lambda: sa.select(TABLE.c.item_id)
    )
    yield name
    del start_scans.START_SCANS[name]


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    """Make the next scan take the given seconds by the start-scan module's clock."""

    def ran(seconds: float) -> None:
        """Answer the scan's start and end readings *seconds* apart."""
        readings = iter([100.0, 100.0 + seconds])
        monkeypatch.setattr(start_scans, "monotonic", lambda: next(readings))

    return ran


def _plan_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """The records that report a scan's plan, leaving out its run-time line."""
    return [r for r in caplog.records if " plan " in r.getMessage()]


async def test_a_plan_ten_times_over_its_baseline_logs_an_error(
    registered: str, caplog: pytest.LogCaptureFixture
) -> None:
    """The 12-04 shape (2,857,598) logs at ERROR, which the error-lines alert reads."""
    conn = _Conn(_plan(2_857_598.0), [(1,), (2,)])
    with caplog.at_level(logging.INFO, logger=start_scans.__name__):
        result = await start_scans.read_start_scan(conn, registered)  # type: ignore[arg-type]
    assert result.all() == [(1,), (2,)]
    assert conn.sql[0].startswith("EXPLAIN (FORMAT JSON) SELECT")
    assert "ANALYZE" not in conn.sql[0]
    assert conn.sql[1] == conn.sql[0].removeprefix("EXPLAIN (FORMAT JSON) ")
    [record] = _plan_lines(caplog)
    assert record.levelno == logging.ERROR
    assert "start scan test_rows" in record.getMessage()
    assert "2857598" in record.getMessage()


async def test_a_plan_within_ten_times_its_baseline_logs_no_error(
    registered: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A plan at nine times its baseline is reported below WARNING."""
    conn = _Conn(_plan(225.0 * 9), [(1,)])
    with caplog.at_level(logging.INFO, logger=start_scans.__name__):
        await start_scans.read_start_scan(conn, registered)  # type: ignore[arg-type]
    [record] = _plan_lines(caplog)
    assert record.levelno == logging.INFO
    assert "2025" in record.getMessage()


def test_a_plan_read_as_text_is_parsed() -> None:
    """A driver that returns the JSON plan as text still yields its cost."""
    plan = '[{"Plan": {"Node Type": "Seq Scan", "Total Cost": 10.5}}]'
    assert start_scans.plan_cost(plan) == 10.5


async def test_a_failed_explain_logs_a_warning_and_still_runs_the_scan(
    registered: str, caplog: pytest.LogCaptureFixture
) -> None:
    """EXPLAIN failing inside its savepoint never stops the start pass's scan."""
    conn = _Conn(RuntimeError("permission denied"), [(7,)])
    with caplog.at_level(logging.INFO, logger=start_scans.__name__):
        result = await start_scans.read_start_scan(conn, registered)  # type: ignore[arg-type]
    assert result.all() == [(7,)]
    assert conn.savepoints == 1
    assert not conn.sql[1].startswith("EXPLAIN")
    [record] = _plan_lines(caplog)
    assert record.levelno == logging.WARNING
    assert "permission denied" in record.getMessage()


async def test_a_scan_ten_times_over_its_measured_time_logs_an_error(
    registered: str,
    clock: Callable[[float], None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The 12-04 shape (1,093 s against about 2 s) logs at ERROR once the scan ends."""
    clock(1093.0)
    conn = _Conn(_plan(225.0), [(1,)])
    with caplog.at_level(logging.INFO, logger=start_scans.__name__):
        result = await start_scans.read_start_scan(conn, registered)  # type: ignore[arg-type]
    assert result.all() == [(1,)]
    [error] = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert "start scan test_rows ran 1093.00 s" in error.getMessage()


async def test_a_scan_at_its_measured_time_logs_no_error(
    registered: str,
    clock: Callable[[float], None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A scan that takes its measured time and plans at its cost logs only INFO."""
    clock(2.0)
    conn = _Conn(_plan(225.0), [(1,)])
    with caplog.at_level(logging.INFO, logger=start_scans.__name__):
        await start_scans.read_start_scan(conn, registered)  # type: ignore[arg-type]
    assert [r.levelno for r in caplog.records] == [logging.INFO, logging.INFO]
    assert "start scan test_rows ran 2.00 s" in caplog.records[1].getMessage()


async def test_only_an_over_baseline_line_reaches_the_error_lines_alert(
    registered: str,
    clock: Callable[[float], None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """As production formats them, both over-baseline lines match the `ge/error_lines`
    filter and both at-baseline lines do not."""
    metric = _block('resource "google_logging_metric" "error_lines"')
    assert "local.level_match.ERROR" in metric
    levels = _pattern(_block("  level_match = {"), MESSAGE_FILTER)
    errors = re.compile(levels.replace("${level}", "ERROR"))
    formatter = logging.Formatter(PROCESS_LOG_FORMAT)
    matched: dict[str, list[bool]] = {}
    for label, cost, seconds in (("over", 2_857_598.0, 1093.0), ("at", 225.0, 2.0)):
        caplog.clear()
        clock(seconds)
        with caplog.at_level(logging.INFO, logger=start_scans.__name__):
            await start_scans.read_start_scan(_Conn(_plan(cost), [(1,)]), registered)  # type: ignore[arg-type]
        lines = [formatter.format(r) for r in caplog.records]
        matched[label] = [bool(errors.search(line)) for line in lines]
    assert matched == {"over": [True, True], "at": [False, False]}


async def test_an_unregistered_scan_cannot_run() -> None:
    """A name with no registry row raises before any statement reaches the database."""
    conn = _Conn(_plan(1.0), [])
    with pytest.raises(KeyError):
        await start_scans.read_start_scan(conn, "never_registered")  # type: ignore[arg-type]
    assert conn.sql == []


def test_a_name_registered_twice_is_refused(registered: str) -> None:
    """Two builders cannot share one start-scan name."""
    with pytest.raises(ValueError, match="test_rows"):
        start_scans.start_scan(
            registered, cost=1.0, cold=1.0, warm=1.0, measured="2026-12-06"
        )(lambda: sa.select(TABLE.c.item_id))


@pytest.mark.parametrize(
    "name",
    [
        "canonical_members",
        "custom_members",
        "publication_counts",
        "publication_current",
        "stale_sentinels",
        "refusal_labels",
        "unstarted_receipts",
        "lineage_retained",
    ],
)
def test_every_start_scan_builds_an_explainable_statement(name: str) -> None:
    """Each registered row's builder compiles under EXPLAIN with measured baselines."""
    scan = start_scans.START_SCANS[name]
    sql = _sql(start_scans.explain(scan.build()))
    assert re.match(r"EXPLAIN \(FORMAT JSON\) (SELECT|WITH) ", sql)
    assert "ANALYZE" not in sql
    assert scan.cost > 0
    assert scan.cold > 0
    assert scan.warm > 0
    assert scan.measured.startswith("2026-")


async def test_the_reconcile_pass_explains_its_scan_on_the_locked_connection(
    registered: str,
) -> None:
    """Lock, then EXPLAIN, then the scan, all on the one pinned connection."""
    conn = _Conn(_plan(225.0), [(3,), (4,)])
    repaired: list[int] = []

    class _Connect:
        """`bind.connect()` stub yielding the shared connection."""

        async def __aenter__(self) -> _Conn:
            """Hand out the connection."""
            return conn

        async def __aexit__(self, *_exc: object) -> bool:
            """Let exceptions through."""
            return False

    class _Session:
        """Repair session stub."""

        async def __aenter__(self) -> _Session:
            """Enter the session."""
            return self

        async def __aexit__(self, *_exc: object) -> bool:
            """Let exceptions through."""
            return False

        async def commit(self) -> None:
            """Do nothing."""

    def sessions(**_kw: object) -> _Session:
        """Open a repair session on the pinned connection."""
        return _Session()

    sessions.kw = {"bind": SimpleNamespace(connect=_Connect)}  # type: ignore[attr-defined]

    async def repair(_session: object, item: int) -> int:
        """Record each drifted item."""
        repaired.append(item)
        return 1

    updated = await run_startup_reconcile_pass(
        sessions,  # type: ignore[arg-type]
        caller="test",
        lock_name="ge.test.startup",
        scan=registered,
        repair=repair,
    )
    assert updated == 2
    assert repaired == [3, 4]
    assert "pg_try_advisory_lock" in conn.sql[0]
    assert conn.sql[1].startswith("EXPLAIN (FORMAT JSON) SELECT")
    assert conn.sql[2] == conn.sql[1].removeprefix("EXPLAIN (FORMAT JSON) ")


async def test_a_queue_pass_explains_its_scan_then_queues_each_family() -> None:
    """`queue_refusal_labels` EXPLAINs its registered scan, then queues each family."""
    conn = _Conn(_plan(10.0), [("org", "a"), ("org", "b")])
    added: list[tuple[str, str]] = []

    class _Session(_Conn):
        """Session stub sharing the connection's answers and recording queue rows."""

        def __init__(self) -> None:
            """Answer from the shared connection."""
            self.__dict__ = conn.__dict__

        async def __aenter__(self) -> _Session:
            """Enter the session."""
            return self

        async def __aexit__(self, *_exc: object) -> bool:
            """Let exceptions through."""
            return False

        def begin(self) -> _Savepoint:
            """Open the per-family transaction."""
            return _Savepoint()

        def add(self, row: Any) -> None:
            """Record the queued family."""
            added.append((row.task_org, row.task_name))

    queued = await score_projection.queue_refusal_labels(lambda: _Session())  # type: ignore[arg-type]
    assert queued == 2
    assert added == [("org", "a"), ("org", "b")]
    assert conn.sql[0].startswith(
        "EXPLAIN (FORMAT JSON) SELECT DISTINCT trial_outcomes"
    )
    assert conn.sql[1] == conn.sql[0].removeprefix("EXPLAIN (FORMAT JSON) ")


@pytest.mark.parametrize(("cold", "warm"), [(2.0, 0.5), (0.5, 2.0)])
@pytest.mark.parametrize(("ran", "level"), [(6.0, logging.INFO), (21.0, logging.ERROR)])
async def test_a_scan_is_timed_against_the_slower_of_its_cold_and_warm_runs(
    cold: float,
    warm: float,
    ran: float,
    level: int,
    clock: Callable[[float], None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """STA-446 review: a row keeps both runs and its time line reads the slower one;
    6 s is 3x a 2 s baseline whichever run was slower, and 21 s is past ten times."""
    start_scans.start_scan(
        "timed_rows", cost=225.0, cold=cold, warm=warm, measured="2026-12-06"
    )(lambda: sa.select(TABLE.c.item_id))
    clock(ran)
    conn = _Conn(_plan(225.0), [(1,)])
    try:
        with caplog.at_level(logging.INFO, logger=start_scans.__name__):
            await start_scans.read_start_scan(conn, "timed_rows")  # type: ignore[arg-type]
    finally:
        del start_scans.START_SCANS["timed_rows"]
    [timed] = [r for r in caplog.records if " ran " in r.getMessage()]
    assert timed.levelno == level
    assert "its 2.00 s measured 2026-12-06" in timed.getMessage()
