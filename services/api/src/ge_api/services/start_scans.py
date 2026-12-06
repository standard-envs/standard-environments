"""Start-pass scans, each run by its registered name: its plan cost is logged before it
runs and its run time after, both against baselines measured on production."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic
from typing import Any

import sqlalchemy as sa
from sqlalchemy.engine import Result
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.compiler import SQLCompiler
from sqlalchemy.sql.expression import ClauseElement, Executable

logger = logging.getLogger(__name__)

#: 2026-12-05 (#3564): the old canonical private scan planned at 234x its fixed form.
COST_OVER_BASELINE = 10
#: 2026-12-04 (STA-443): the publication count scan ran past 1,093 s, 333x its 3.28 s
#: cold run.
TIME_OVER_BASELINE = 10

type ScanBuilder = Callable[[], sa.Select[Any]]


@dataclass(frozen=True)
class StartScan:
    """A start-pass statement's builder with its plan's total cost, its cold and warm
    run times in seconds read-only on production, and the date they were measured."""

    build: ScanBuilder
    cost: float
    cold: float
    warm: float
    measured: str

    @property
    def seconds(self) -> float:
        """The time baseline: the slower run, since a start pass usually reads cold."""
        return max(self.cold, self.warm)


#: Every statement a start pass reads, by name; `read_start_scan` runs nothing else.
START_SCANS: dict[str, StartScan] = {}


def start_scan(
    name: str, *, cost: float, cold: float, warm: float, measured: str
) -> Callable[[ScanBuilder], ScanBuilder]:
    """Register the decorated builder as start scan *name*, with its EXPLAIN total cost,
    cold and warm run times on production, and the date they were measured."""

    def register(build: ScanBuilder) -> ScanBuilder:
        """Add *build* to `START_SCANS` and return it unchanged."""
        if name in START_SCANS:
            raise ValueError(f"start scan {name} is registered twice")
        START_SCANS[name] = StartScan(build, cost, cold, warm, measured)
        return build

    return register


class _Explain(Executable, ClauseElement):
    """`EXPLAIN (FORMAT JSON)` of a statement, keeping its bound parameters."""

    inherit_cache = False

    def __init__(self, statement: sa.Select[Any]) -> None:
        """Wrap *statement*."""
        self.statement = statement


@compiles(_Explain)
def _explain_sql(element: _Explain, compiler: SQLCompiler, **kw: Any) -> str:
    """Write the statement after `EXPLAIN (FORMAT JSON)`, which plans it and never runs
    it."""
    return "EXPLAIN (FORMAT JSON) " + compiler.process(element.statement, **kw)


def explain(statement: sa.Select[Any]) -> Executable:
    """The `EXPLAIN (FORMAT JSON)` of *statement*, never ANALYZE."""
    return _Explain(statement)


def plan_cost(plan: Any) -> float:
    """The top node's total cost in an `EXPLAIN (FORMAT JSON)` result, read as JSON or
    text."""
    if isinstance(plan, str):
        plan = json.loads(plan)
    return float(plan[0]["Plan"]["Total Cost"])


async def read_start_scan(
    conn: AsyncConnection | AsyncSession, name: str
) -> Result[Any]:
    """Run scan *name* on *conn* and return its result, logging its plan cost before and
    its run time after, each at ERROR past ten times its baseline; neither stops it."""
    scan = START_SCANS[name]
    statement = scan.build()
    try:
        # A savepoint, so a failed EXPLAIN leaves the transaction usable for the scan.
        async with conn.begin_nested():
            cost = plan_cost((await conn.execute(explain(statement))).scalar_one())
    except Exception as exc:
        logger.warning(
            "start scan %s plan unread type=%s error=%s", name, type(exc).__name__, exc
        )
    else:
        logger.log(
            logging.ERROR if cost > scan.cost * COST_OVER_BASELINE else logging.INFO,
            "start scan %s plan cost %.0f, %.1fx its %.0f measured %s",
            name,
            cost,
            cost / scan.cost,
            scan.cost,
            scan.measured,
        )
    started = monotonic()
    result = await conn.execute(statement)
    seconds = monotonic() - started
    # Review (PR B): no floor in seconds. The baseline is already the slower, usually
    # cold, run, and a floor would be a constant with no incident behind it (Code 12);
    # a deploy that leaves rows pending logs this line for the start that drains them.
    logger.log(
        logging.ERROR if seconds > scan.seconds * TIME_OVER_BASELINE else logging.INFO,
        "start scan %s ran %.2f s, %.1fx its %.2f s measured %s",
        name,
        seconds,
        seconds / scan.seconds,
        scan.seconds,
        scan.measured,
    )
    return result
