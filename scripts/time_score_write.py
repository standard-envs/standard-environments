"""Time one scored trial's write, drained as a job end drains it, with PR 15's hold
triggers removed and installed in turn on one seeded temporary database."""

from __future__ import annotations

import asyncio
import os
import platform
import statistics
import sys
import time
from datetime import timedelta
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

if __package__ != "scripts":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.local_test_database import is_local_test_database
from scripts.time_board_rebuild import ASYNC_SCHEMES, _load_sources

DEFAULT_DSN = "postgresql+asyncpg://ge:ge@localhost:5432/ge_test_eq_15"
#: PR 15's migration, and the number of blocks and writes each.
MIGRATION, PAIRS, WRITES = "5a1c0e15b7d2", 3, 50
#: Models seeded on 330 tasks: 10 is `time_board_rebuild.py`'s; 45 is about production.
MODELS = int(os.environ.get("GE_EQ15_SEED_MODELS", "10"))


def _config() -> Any:
    """The API's Alembic config, as the test helper builds it."""
    from alembic.config import Config

    from ge_api.testing import API_ROOT

    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    return config


def _before() -> str:
    """The revision PR 15's migration follows, so the before side takes off only its
    triggers and keeps every later column the timed write reads."""
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(_config())
    return cast(str, script.get_revision(MIGRATION).down_revision)


def _migrate(url: str, target: str) -> None:
    """Move the temporary database to *target* with Alembic, as the test helper does."""
    from argparse import Namespace

    import sqlalchemy as sa
    from alembic import command

    config = _config()
    sync = sa.make_url(url).set(drivername="postgresql+psycopg")
    rendered = sync.render_as_string(hide_password=False)
    config.set_main_option("sqlalchemy.url", rendered)
    config.cmd_opts = Namespace(x=[f"url={rendered}"])
    if target == "head":
        command.upgrade(config, "head")
    else:
        command.downgrade(config, target)


async def _block(url: str, n0: int) -> tuple[list[float], int]:
    """Score `WRITES` more trials one commit each; returns each write's seconds and the
    holds the block's writes left."""
    import sqlalchemy as sa
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool
    from test_custom_benchmark_rounds_api import FINISHED, _trial

    from ge_api.db.tables import CustomBenchmarkTask, RunGroup, Task
    from ge_api.testing import drain_score_queue

    engine = create_async_engine(url, poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    seconds: list[float] = []
    try:
        async with sessions() as session:
            group = await session.scalar(sa.select(RunGroup))
            task = await session.scalar(
                sa.select(Task)
                .join(CustomBenchmarkTask, CustomBenchmarkTask.task_id == Task.task_id)
                .order_by(CustomBenchmarkTask.ordinal)
            )
            assert group is not None and task is not None
            ids = (group.group_id, task.task_id)
            holds = await session.scalar(sa.text(_HOLDS)) if await _held(session) else 0
        for n in range(n0, n0 + WRITES):
            async with sessions() as session:
                group = await session.get(RunGroup, ids[0])
                task = await session.get(Task, ids[1])
                assert group is not None and task is not None
                start = time.perf_counter()
                await _trial(
                    session,
                    group,
                    task,
                    model="model-a",
                    reward=0.5,
                    finished_at=FINISHED + timedelta(days=1000 + n),
                )
                await drain_score_queue(session, rebuild=False)
                await session.commit()
                seconds.append(time.perf_counter() - start)
        async with sessions() as session:
            after = await session.scalar(sa.text(_HOLDS)) if await _held(session) else 0
        return seconds, int(after or 0) - int(holds or 0)
    finally:
        await engine.dispose()


_HOLDS = "SELECT count(*) FROM run_list_holds"


async def _held(session: Any) -> bool:
    """Whether the hold table exists at this revision."""
    import sqlalchemy as sa

    return bool(await session.scalar(sa.text("SELECT to_regclass('run_list_holds')")))


async def seed_unprojected(session: Any, models: int) -> None:
    """`seed_board_evidence` on 330 tasks, its queued scores cleared, not projected:
    projecting 14,850 in one statement ran 5 h 06 min on 2026-11-18 (main's helper)."""
    import leaderboard_groups_support
    import sqlalchemy as sa

    from ge_api.db.tables.score_projection import ScoreRefreshQueue

    async def clear(session: Any, *, rebuild: bool = True) -> None:
        """Drop the seed's queued scores; each timed write projects its own."""
        await session.execute(sa.delete(ScoreRefreshQueue))

    drain = leaderboard_groups_support.drain_score_queue
    leaderboard_groups_support.drain_score_queue = clear
    try:
        await leaderboard_groups_support.seed_board_evidence(session, models, 330)
    finally:
        leaderboard_groups_support.drain_score_queue = drain


async def _seed(url: str) -> dict[str, int]:
    """Seed `MODELS` models on 330 tasks of one benchmark; returns the row counts."""
    import sqlalchemy as sa
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from ge_api import testing

    engine = create_async_engine(url, poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    try:
        async with sessions() as session:
            await cast(Any, testing.users).__wrapped__(session)
            await seed_unprojected(session, MODELS)
            # Both sides on fresh statistics: an analyze mid-run moved main's projection
            # from about 570 ms to 163 ms in pair 3 at 14,850 runs (2026-11-18).
            await session.execute(sa.text("ANALYZE"))
            await session.commit()
            counts = {}
            for table in ("job_submissions", "trials", "run_groups", "run_list_asks"):
                counts[table] = int(
                    await session.scalar(sa.text(f"SELECT count(*) FROM {table}")) or 0
                )
            return counts
    finally:
        await engine.dispose()


def main() -> None:
    """Seed once, then time `PAIRS` before and after blocks, alternating their order."""
    _load_sources()
    from ge_api import testing

    os.environ["GE_API_CLOUD_SQL_INSTANCE"] = ""
    dsn = os.environ.get("GE_API_TEST_DATABASE_URL", DEFAULT_DSN)
    if not is_local_test_database(dsn, ASYNC_SCHEMES):
        raise ValueError("score write timing requires a local ge_test database")
    with testing.temporary_migrated_database(dsn, purpose="score-write") as url:
        testing.configure_test_database_url(url)
        counts = asyncio.run(_seed(url))
        print(f"machine: {platform.platform()} {platform.machine()}")
        print(f"database host: {urlsplit(dsn).hostname}; seeded: {counts}")
        results: dict[str, list[float]] = {"before": [], "after": []}
        n, parent = 0, _before()
        for pair in range(PAIRS):
            order = ("before", "after") if pair % 2 == 0 else ("after", "before")
            for side in order:
                _migrate(url, parent if side == "before" else "head")
                seconds, holds = asyncio.run(_block(url, n))
                n += WRITES
                results[side].extend(seconds)
                ms = statistics.median(seconds) * 1000
                print(f"pair {pair + 1} {side}: median {ms:.1f} ms, holds {holds}")
        before = statistics.median(results["before"])
        after = statistics.median(results["after"])
        for side, seconds in results.items():
            q = statistics.quantiles(seconds, n=20)
            median, p95 = statistics.median(seconds) * 1000, q[18] * 1000
            print(f"{side}: n={len(seconds)} median {median:.1f} ms, p95 {p95:.1f} ms")
        print(f"ratio of medians after/before: {after / before:.3f}")


if __name__ == "__main__":
    main()
