"""Time Analyze rebuild passes on a 10 by 330 benchmark in a temporary database."""

from __future__ import annotations

import asyncio
import logging
import os
import platform
import sys
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit
from uuid import UUID

if __package__ != "scripts":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.local_test_database import is_local_test_database

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    Sessions = async_sessionmaker[AsyncSession]

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DSN = "postgresql+asyncpg://ge:ge@localhost:5432/ge_test_board_timing"
#: The timing runs `create_async_engine`, which opens only these drivers.
ASYNC_SCHEMES = ("postgresql+asyncpg", "postgresql+psycopg")
CONFIGURATIONS, TASKS, REPETITIONS = 10, 330, 5
#: The logger of the pass line `ge_api.services.pass_timing` writes.
LINE_LOGGER = "ge_api.services.pass_timing.rebuild"


class _Lines(logging.Handler):
    """Keeps each pass line the logger emits."""

    def __init__(self) -> None:
        """Start with no lines."""
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        """Keep the line's text."""
        self.lines.append(record.getMessage())


def local_dsn() -> str:
    """The test database to copy from; refuses any that is not a local `ge_test*`."""
    dsn = os.environ.get("GE_API_TEST_DATABASE_URL", DEFAULT_DSN)
    if not is_local_test_database(dsn, ASYNC_SCHEMES):
        raise ValueError("board timing requires a local ge_test database")
    return dsn


def _load_sources() -> None:
    """Put the packages and the API's test helpers on the import path."""
    # Review finding shown invalid: the script times the suite's own fixture on purpose
    # (spec), so renaming `_trial` or `_settings` fails their many test users first.
    sources = [ROOT / "services" / "api" / "src", ROOT / "services" / "api" / "tests"]
    sources.extend(sorted(ROOT.glob("packages/*/src")))
    sources.extend(sorted(ROOT.glob("services/*/src")))
    sys.path[:0] = [str(path) for path in sources]


async def _cold(sessions: Sessions, benchmark_id: UUID, settings_id: UUID) -> None:
    """Drop every stored board of the benchmark and its setup, and mark the setup, so
    the next pass builds them all as the first one does."""
    import sqlalchemy as sa

    from ge_api.db.tables import AnalyzeGroupStats, AnalyzeJudgeStats, AnalyzeModelStats
    from ge_api.services.leaderboard_model_refresh import mark_setups

    async with sessions() as session:
        for table, held in (
            (AnalyzeGroupStats, AnalyzeGroupStats.benchmark_id == benchmark_id),
            (AnalyzeJudgeStats, AnalyzeJudgeStats.benchmark_id == benchmark_id),
            (AnalyzeModelStats, AnalyzeModelStats.settings_id == settings_id),
        ):
            await session.execute(sa.delete(table).where(held))
        await mark_setups(session, "benchmark", [settings_id])
        await session.commit()


async def _marked(sessions: Sessions, benchmark_id: UUID, settings_id: UUID) -> None:
    """Mark every board and the setup, as a save or a data change does."""
    from ge_api.db.tables import CustomBenchmark
    from ge_api.services.analyze_stats import mark_saved_groups
    from ge_api.services.group_owners import benchmark_owner
    from ge_api.services.leaderboard_groups import saved_groups
    from ge_api.services.leaderboard_model_refresh import mark_setups

    async with sessions() as session:
        benchmark = await session.get(CustomBenchmark, benchmark_id)
        assert benchmark is not None
        stored = await benchmark_owner(benchmark).definitions(session)
        groups = {g.group_id for g in saved_groups(stored)}
        await mark_saved_groups(session, benchmark, groups)
        await mark_setups(session, "benchmark", [settings_id])
        await session.commit()


async def _scored_once_more(
    sessions: Sessions, benchmark_id: UUID, group_id: UUID, n: int
) -> None:
    """Score one more trial of the first model on the first task, drained as a job
    end drains it, which marks the boards that hold it."""
    import sqlalchemy as sa
    from custom_benchmark_rounds_api_support import FINISHED, _trial

    from ge_api.db.tables import CustomBenchmarkTask, RunGroup, Task
    from ge_api.testing import drain_score_queue

    async with sessions() as session:
        group = await session.get(RunGroup, group_id)
        task = await session.scalar(
            sa.select(Task)
            .join(CustomBenchmarkTask, CustomBenchmarkTask.task_id == Task.task_id)
            .where(CustomBenchmarkTask.benchmark_id == benchmark_id)
            .order_by(CustomBenchmarkTask.ordinal)
        )
        assert group is not None and task is not None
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


async def measure(
    url: str,
    configurations: int = CONFIGURATIONS,
    tasks: int = TASKS,
    repetitions: int = REPETITIONS,
) -> list[tuple[str, int, dict[str, str]]]:
    """Time each case's passes on a benchmark of *configurations* by *tasks*, its one
    Standard group and one model setup; returns each pass's case, rep and fields."""
    from leaderboard_groups_support import seed_board_evidence
    from leaderboard_model_refresh_support import _settings
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from ge_api import testing
    from ge_api.services.analyze_rebuild import rebuild_owner
    from ge_api.services.pass_timing import timed_pass

    engine = create_async_engine(url, poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    lines = _Lines()
    logging.getLogger(LINE_LOGGER).addHandler(lines)
    try:
        async with sessions() as session:
            await cast(Any, testing.users).__wrapped__(session)
            benchmark, rows, group = await seed_board_evidence(
                session, configurations, tasks
            )
            settings, _ = await _settings(session, benchmark, rows)
            await session.commit()
        benchmark_id, group_id, settings_id = (
            benchmark.benchmark_id,
            group.group_id,
            settings.id,
        )

        async def one_pass() -> dict[str, str]:
            """Run one pass and return its line's fields."""
            lines.lines.clear()
            with timed_pass("benchmark", benchmark_id) as tally:
                rebuilt = await rebuild_owner(sessions, "benchmark", benchmark_id)
                tally.counts["again"] = int(rebuilt.again)
            [line] = lines.lines
            return dict(part.split("=") for part in line.split()[2:])

        found: list[tuple[str, int, dict[str, str]]] = []
        for rep in range(1, repetitions + 1):
            await _cold(sessions, benchmark_id, settings_id)
            found.append(("cold build", rep, await one_pass()))
        for rep in range(1, repetitions + 1):
            await _marked(sessions, benchmark_id, settings_id)
            found.append(("rebuild, nothing new", rep, await one_pass()))
        for rep in range(1, repetitions + 1):
            await _scored_once_more(sessions, benchmark_id, group_id, rep)
            found.append(("one more score", rep, await one_pass()))
        return found
    finally:
        logging.getLogger(LINE_LOGGER).removeHandler(lines)
        await engine.dispose()


def table(found: list[tuple[str, int, dict[str, str]]]) -> str:
    """One row per pass: its case, repetition and every `_ms` field of its line."""
    names = [k for k in found[0][2] if k.endswith("_ms")]
    rows = [["case", "rep", *names]]
    rows += [[case, str(rep), *(f[k] for k in names)] for case, rep, f in found]
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    return "\n".join(
        "  ".join(cell.rjust(width) for cell, width in zip(row, widths, strict=True))
        for row in rows
    )


def main() -> None:
    """Build the database, time the three cases and print one table."""
    _load_sources()
    from ge_api import testing

    previous = os.environ.get("GE_API_CLOUD_SQL_INSTANCE")
    os.environ["GE_API_CLOUD_SQL_INSTANCE"] = ""
    try:
        dsn = local_dsn()
        with testing.temporary_migrated_database(dsn, purpose="board-timing") as url:
            testing.configure_test_database_url(url)
            found = asyncio.run(measure(url))
        print(f"machine: {platform.platform()} {platform.machine()}")
        print(f"python: {platform.python_version()}")
        print(f"database host: {urlsplit(dsn).hostname}")
        print(table(found))
    finally:
        if previous is None:
            os.environ.pop("GE_API_CLOUD_SQL_INSTANCE", None)
        else:
            os.environ["GE_API_CLOUD_SQL_INSTANCE"] = previous


if __name__ == "__main__":
    main()
