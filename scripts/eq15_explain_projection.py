"""PR 15 proof (never merged): find and EXPLAIN main's score-drain statement that ran
5 h 06 min in the 14,850-run seed on 2026-11-18, timing each drain statement."""

from __future__ import annotations

import asyncio
import hashlib
import os
import sys
import time
from pathlib import Path
from typing import Any, cast

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.time_board_rebuild import _load_sources

DSN = "postgresql+asyncpg://ge:ge@localhost:5432/ge_test_eq_15"
OUT = Path.home() / ".cache" / "eq-15"
TABLES = ("tasks", "job_submissions", "jobs", "trials", "trial_rewards")
#: One-shot deadline per drain statement at 45 models: one ran 5 h 06 min (2026-11-18).
DEADLINE_MS = 120_000
#: Models seeded on 330 tasks, with whether the deadline applies.
SIZES = ((5, False), (10, False), (45, True))


def _shape(statement: str) -> str:
    """A short stable name for a statement's text."""
    return hashlib.sha1(statement.encode()).hexdigest()[:8]


async def _size(url: str, models: int, deadline: bool) -> None:
    """Seed *models* x 330 through main's real drain, timing each statement it runs;
    EXPLAIN the statement the deadline stopped, else EXPLAIN ANALYZE the slowest."""
    import leaderboard_groups_support
    import sqlalchemy as sa
    from sqlalchemy import event
    from sqlalchemy.exc import DBAPIError
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from ge_api import testing

    engine = create_async_engine(url, poolclass=NullPool)
    shapes: dict[str, dict[str, Any]] = {}
    inflight: list[Any] = [None]

    def before(*args: Any) -> None:
        """Note the statement starting."""
        inflight[0] = (args[2], args[3], time.perf_counter())

    def after(*args: Any) -> None:
        """Add the finished statement's seconds to its shape."""
        statement, parameters, started = inflight[0]
        seconds = time.perf_counter() - started
        inflight[0] = None
        shape = shapes.setdefault(statement, {"n": 0, "total": 0.0, "max": -1.0})
        shape["n"] += 1
        shape["total"] += seconds
        if seconds > shape["max"]:
            shape["max"], shape["parameters"] = seconds, parameters

    drain = leaderboard_groups_support.drain_score_queue
    stuck: list[Any] = []

    async def timed(session: Any, *, rebuild: bool = True) -> None:
        """Main's drain on the committed seed, each statement timed."""
        await session.commit()
        if deadline:
            await session.execute(sa.text(f"SET statement_timeout = {DEADLINE_MS}"))
        event.listen(engine.sync_engine, "before_cursor_execute", before)
        event.listen(engine.sync_engine, "after_cursor_execute", after)
        started = time.monotonic()
        try:
            await drain(session, rebuild=rebuild)
        except DBAPIError:
            stuck.append(inflight[0])
            await session.rollback()
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", before)
            event.remove(engine.sync_engine, "after_cursor_execute", after)
            elapsed = time.monotonic() - started
            print(f"drain: {elapsed:.1f} s, stopped: {bool(stuck)}")

    leaderboard_groups_support.drain_score_queue = timed
    sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    try:
        async with sessions() as session:
            await cast(Any, testing.users).__wrapped__(session)
            print(f"== {models} models x 330 tasks, one run group")
            await leaderboard_groups_support.seed_board_evidence(session, models, 330)
            await session.commit()
        async with sessions() as session:
            counts = {
                table: await session.scalar(sa.text(f"SELECT count(*) FROM {table}"))
                for table in (*TABLES, "score_refresh_queue")
            }
            print(f"rows: {counts}")
            ranked = sorted(shapes.items(), key=lambda item: -item[1]["total"])
            print("shape    n      total_s  max_s   params  text")
            for statement, shape in ranked[:10]:
                print(
                    f"{_shape(statement)} {shape['n']:<6} {shape['total']:<8.2f} "
                    f"{shape['max']:<7.3f} {len(shape['parameters'] or ()):<7} "
                    f"{' '.join(statement.split())[:110]}"
                )
            if stuck:
                statement, parameters, _started = stuck[0]
                prefix = "EXPLAIN "
                print(f"stopped at {DEADLINE_MS} ms: shape {_shape(statement)}")
            else:
                statement, shape = max(shapes.items(), key=lambda item: item[1]["max"])
                parameters, prefix = shape["parameters"], "EXPLAIN (ANALYZE, BUFFERS) "
                print(f"slowest instance: shape {_shape(statement)}")
            (OUT / f"explain-{models}-{_shape(statement)}.sql").write_text(statement)
            print(
                f"{len(parameters or ())} parameters; sizes of array parameters:",
                [len(p) for p in parameters or () if isinstance(p, list | tuple)],
            )
            connection = await session.connection()
            plan = await connection.exec_driver_sql(prefix + statement, parameters)
            print("\n".join(row[0] for row in plan.all()))
    finally:
        leaderboard_groups_support.drain_score_queue = drain
        await engine.dispose()


def main() -> None:
    """Each size on its own temporary database, once `OUT` exists for their plans."""
    _load_sources()
    from ge_api import testing

    OUT.mkdir(parents=True, exist_ok=True)
    os.environ["GE_API_CLOUD_SQL_INSTANCE"] = ""
    dsn = os.environ.get("GE_API_TEST_DATABASE_URL", DSN)
    for models, deadline in SIZES:
        with testing.temporary_migrated_database(dsn, purpose="explain") as url:
            testing.configure_test_database_url(url)
            asyncio.run(_size(url, models, deadline))


if __name__ == "__main__":
    main()
