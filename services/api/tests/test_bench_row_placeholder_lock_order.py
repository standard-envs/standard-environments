"""A saved group's board row, blank or healed, means a grade's drain inserts none and
never waits on a member edit that holds the benchmark row and wants the owner lock."""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from datetime import timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest
import sqlalchemy as sa
from leaderboard_groups_support import comparison_document, store_groups
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from test_benchmark_sharing_authoring_locks import _wait_locked
from test_custom_benchmark_leaderboard import _launch
from test_custom_benchmark_rounds_api import FINISHED, OWNER, _benchmark, _trial
from test_heal_holed_group_boards_migration import HEAL
from test_transaction_lock_order import _deadlocks

from ge_api.db.tables import AnalyzeGroupStats, RunGroup, ScoreRefreshQueue, Task, User
from ge_api.schemas import LeaderboardComparisonGroup
from ge_api.services import analyze_stats
from ge_api.services.analyze_parts import marks_of
from ge_api.services.analyze_rebuild import rebuild_owner
from ge_api.services.custom_benchmarks import set_member_order
from ge_api.services.leaderboard_groups import stored_definition
from ge_api.services.score_projection import drain_queued
from ge_api.services.task_deletion import delete_task
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


class SetupStop(Exception):
    """The world or the interleaving is not the one the witness needs: no verdict."""


async def _count(
    session: AsyncSession, table: type[Any], *where: sa.ColumnElement[bool]
) -> int:
    """How many rows of *table* the *where* clauses match."""
    count = sa.select(sa.func.count()).select_from(table).where(*where)
    return await session.scalar(count) or 0


async def _rows(session: AsyncSession, world: SimpleNamespace) -> list[Any]:
    """The stored boards the world's saved group has, in partition order."""
    query = sa.select(AnalyzeGroupStats).where(
        AnalyzeGroupStats.benchmark_id == world.benchmark,
        AnalyzeGroupStats.group_id == world.group,
    )
    return list(await session.scalars(query.order_by(AnalyzeGroupStats.partition_id)))


async def _rebuilt(factory: async_sessionmaker[AsyncSession], benchmark: UUID) -> None:
    """Run the benchmark owner's rebuild pass; no step may fail, the judge included."""
    assert not (await rebuild_owner(factory, "benchmark", benchmark)).failed


async def _world(factory: async_sessionmaker[AsyncSession]) -> SimpleNamespace:
    """A benchmark whose built saved group compares one family; a member edit drops that
    family and a real rebuild leaves the group unavailable, as in production."""
    async with factory() as seed:
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR))
        await seed.flush()
        benchmark, (erased, compared, kept) = await _benchmark(seed, 3)
        erased.visibility = TaskVisibility.PRIVATE
        run = await _launch(seed, benchmark, [compared], [erased, compared, kept])
        await _trial(seed, run, compared)
        group = LeaderboardComparisonGroup.model_validate(
            comparison_document(
                {"tasks": []},
                task_ids=[str(compared.task_id)],
                task_version_to=1,
                harness_versions={"codex": ["1.0.0"]},
            )
        )
        choice = SimpleNamespace(
            task_id=compared.task_id, org=compared.org, task_name=compared.name
        )
        definition = stored_definition(group, cast(Any, [choice]))
        await store_groups(seed, benchmark, [definition])
        await seed.commit()
    world = SimpleNamespace(
        benchmark=benchmark.benchmark_id,
        group=group.group_id,
        erased=erased.task_id,
        compared=compared.task_id,
        run=run.group_id,
    )
    await drain_queued(factory)
    await _rebuilt(factory, world.benchmark)
    async with factory() as probe:
        built = await _rows(probe, world)
    if len(built) != 1 or built[0].page_id is None:
        raise SetupStop("the saved group's board was never built")
    board = built[0].board_id
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    members = [erased.task_id, compared.task_id, kept.task_id]
    async with factory() as edit:
        await set_member_order(
            edit, owner, world.benchmark, [erased.task_id, kept.task_id], members
        )
        await edit.commit()
    await _rebuilt(factory, world.benchmark)
    async with factory() as probe:
        # Main's rebuild deletes the row and the fix blanks it; the collision runs
        # either way.
        if any(row.page_id is not None for row in await _rows(probe, world)):
            raise SetupStop("the member edit left the saved group built")
        assert not await marks_of(probe, [board])
        if await _count(probe, ScoreRefreshQueue):
            raise SetupStop("the setup left queue rows for the drain to take")
    world.board = board
    return world


def _pause_row_lookup(
    monkeypatch: pytest.MonkeyPatch, holder: AsyncSession
) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold *holder* once it has the owner lock, before it looks up (and inserts) the
    saved groups' board rows."""
    reached, release = asyncio.Event(), asyncio.Event()
    original = analyze_stats._held_boards

    async def paused(session, table, column, groups):
        """Wait where the drain holds its owner lock, then look the boards up."""
        if session is holder and table is AnalyzeGroupStats:
            reached.set()
            await release.wait()
        return await original(session, table, column, groups)

    monkeypatch.setattr(analyze_stats, "_held_boards", paused)
    return reached, release


async def _waits_on_the_holder(observer: AsyncSession, holder: int, other: int) -> None:
    """Raise SetupStop unless *other* waits on an advisory lock *holder* holds."""
    await observer.rollback()
    waiting = await observer.scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = :other"
            " AND NOT granted AND locktype = 'advisory')"
            " AND :holder = ANY (pg_blocking_pids(:other))"
        ).bindparams(holder=holder, other=other)
    )
    if not waiting:
        raise SetupStop(f"pid {other} does not wait on an advisory lock of {holder}")


async def _as_request(session: AsyncSession, work: Callable[[], Awaitable[Any]]) -> Any:
    """Run *work*, rolling *session* back on an error as `deps.get_session` does."""
    try:
        return await work()
    except Exception:
        await session.rollback()
        raise


async def _collide(
    holder: Callable[[], Coroutine[Any, Any, Any]],
    intruder: Callable[[], Coroutine[Any, Any, Any]],
    pause: tuple[asyncio.Event, asyncio.Event],
    observer: AsyncSession,
    pids: tuple[int, int],
) -> tuple[Any, ...] | None:
    """Run *holder* to its pause, start *intruder* until it waits on the holder's lock,
    release the holder and return both outcomes (None when they hang 30 s)."""
    reached, release = pause
    holding: asyncio.Task[Any] = asyncio.create_task(holder())
    crossing: asyncio.Task[Any] | None = None
    try:
        await asyncio.wait_for(reached.wait(), 20)
        crossing = asyncio.create_task(intruder())
        await _wait_locked(observer, pids[1], crossing)
        await _waits_on_the_holder(observer, *pids)
        release.set()
        both = asyncio.gather(holding, crossing, return_exceptions=True)
        try:
            return await asyncio.wait_for(both, 30)
        except TimeoutError:
            return None
    finally:
        release.set()
        tasks = [task for task in (holding, crossing) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _drain_meets_task_delete(
    factory: async_sessionmaker[AsyncSession],
    isolated_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    world: SimpleNamespace,
    leg: str,
) -> None:
    """Run a grade's drain and a task delete on the world's benchmark into each other;
    a 40P01 fails as RED-WITNESS *leg*, and both must finish."""
    async with factory() as late, factory() as eraser, factory() as observer:
        run, task = (
            await late.get(RunGroup, world.run),
            await late.get(Task, world.compared),
        )
        await _trial(
            late,
            cast(Any, run),
            cast(Any, task),
            finished_at=FINISHED + timedelta(days=1),
        )
        pause = _pause_row_lookup(monkeypatch, late)
        pids = (
            cast(int, await late.scalar(sa.text("SELECT pg_backend_pid()"))),
            cast(int, await eraser.scalar(sa.text("SELECT pg_backend_pid()"))),
        )
        erase = partial(
            delete_task,
            eraser,
            OWNER,
            world.erased,
            None,
            live_relay_store=cast(Any, None),
            data_root=tmp_path,
        )
        with _deadlocks(isolated_engine) as deadlocks:
            outcomes = await _collide(
                partial(_as_request, late, late.commit),
                partial(_as_request, eraser, erase),
                pause,
                observer,
                pids,
            )
        if deadlocks:
            names = "hung" if outcomes is None else [type(o).__name__ for o in outcomes]
            pytest.fail(f"RED-WITNESS {leg}: 40P01={len(deadlocks)} outcomes={names}")
        if outcomes is None:
            raise SetupStop("both sides hung 30 s after the release with no 40P01")
        failed = [o for o in outcomes if isinstance(o, BaseException)]
        assert not failed, failed


async def test_a_drain_and_a_member_edit_do_not_wait_on_each_other_over_a_group_row(
    isolated_engine, monkeypatch, tmp_path: Path
) -> None:
    """A grade's drain and a task delete on one benchmark both finish once a member edit
    left its saved group unavailable: the drain finds the blank row, inserts none."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    world = await _world(factory)
    await _drain_meets_task_delete(
        factory,
        isolated_engine,
        monkeypatch,
        tmp_path,
        world,
        "bench-row placeholder lock cycle",
    )
    async with factory() as check:
        assert await check.get(Task, world.erased) is None
        assert not await _count(check, ScoreRefreshQueue)
        assert [r.board_id for r in await _rows(check, world)] == [world.board]
        assert (await marks_of(check, [world.board])).get(world.board)


async def test_a_legacy_hole_is_healed_before_a_drain_and_a_task_delete_meet(
    isolated_engine, monkeypatch, tmp_path: Path
) -> None:
    """A saved group left with no row at all gets one from the heal statement, so the
    drain inserts none and no task delete deadlocks with it."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    world = await _world(factory)
    async with factory() as session:
        await session.execute(
            sa.delete(AnalyzeGroupStats).where(
                AnalyzeGroupStats.benchmark_id == world.benchmark
            )
        )
        await session.commit()
        assert not await _rows(session, world)
        await session.execute(sa.text(HEAL))
        await session.commit()
        healed = [row.board_id for row in await _rows(session, world)]
    await _drain_meets_task_delete(
        factory, isolated_engine, monkeypatch, tmp_path, world, "legacy hole heal"
    )
    async with factory() as check:
        rows = [row.board_id for row in await _rows(check, world)]
        assert await check.get(Task, world.erased) is None
        assert not await _count(check, ScoreRefreshQueue)
        assert rows == healed and len(rows) == 1 and rows != [world.board]
        assert (await marks_of(check, rows)).get(rows[0])
