"""A drain's missing stored-group row and a member edit never wait on each other: the
drain holds the owner lock and inserts that row, key-sharing the edit's benchmark."""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from datetime import timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import sqlalchemy as sa
from leaderboard_groups_support import comparison_document, store_groups
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_benchmark_sharing_authoring_locks import _wait_locked
from test_custom_benchmark_leaderboard import _launch
from test_custom_benchmark_rounds_api import FINISHED, OWNER, _benchmark, _trial
from test_transaction_lock_order import _deadlocks

from ge_api.db.tables import AnalyzeGroupStats, RunGroup, ScoreRefreshQueue, Task, User
from ge_api.schemas import LeaderboardComparisonGroup
from ge_api.services import analyze_stats
from ge_api.services.analyze_parts import marks_of
from ge_api.services.analyze_rebuild import rebuild_all_marked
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


async def _rows(session: AsyncSession, world: SimpleNamespace) -> int:
    """How many stored boards the world's saved group has."""
    return await _count(
        session,
        AnalyzeGroupStats,
        AnalyzeGroupStats.benchmark_id == world.benchmark,
        AnalyzeGroupStats.group_id == world.group,
    )


async def _world(
    factory: async_sessionmaker[AsyncSession], *, hole: bool
) -> SimpleNamespace:
    """A benchmark whose built saved group compares one family; with *hole* a member
    edit drops that family and the rebuild deletes the group's row, as in production."""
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
    await rebuild_all_marked(factory)
    async with factory() as probe:
        if not await _rows(probe, world):
            raise SetupStop("the saved group's board was never built")
    if hole:
        owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
        members = [erased.task_id, compared.task_id, kept.task_id]
        async with factory() as edit:
            await set_member_order(
                edit, owner, world.benchmark, [erased.task_id, kept.task_id], members
            )
            await edit.commit()
        await rebuild_all_marked(factory)
    async with factory() as probe:
        if bool(await _rows(probe, world)) == hole:
            raise SetupStop(
                f"hole={hole} but the group has {await _rows(probe, world)}"
            )
        if await _count(probe, ScoreRefreshQueue):
            raise SetupStop("the setup left queue rows for the drain to take")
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
) -> list[Any] | None:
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


@pytest.mark.parametrize("hole", [True, False], ids=["hole", "control"])
async def test_a_drain_and_a_member_edit_do_not_wait_on_each_other_over_a_group_row(
    isolated_engine, monkeypatch, tmp_path: Path, hole: bool
) -> None:
    """A grade's drain and a task delete on one benchmark both finish, with the saved
    group's row gone (the hole) or kept (the control)."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    world = await _world(factory, hole=hole)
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
        label = "RED-WITNESS" if hole else "CONTROL"
        if deadlocks:
            names = "hung" if outcomes is None else [type(o).__name__ for o in outcomes]
            pytest.fail(
                f"{label} bench-row placeholder lock cycle: 40P01={len(deadlocks)} "
                f"outcomes={names}"
            )
        if outcomes is None:
            raise SetupStop("both sides hung 30 s after the release with no 40P01")
        failed = [o for o in outcomes if isinstance(o, BaseException)]
        assert not failed, failed
        async with factory() as check:
            assert await check.get(Task, world.erased) is None
            assert not await _count(check, ScoreRefreshQueue)
            board = await check.scalar(
                sa.select(AnalyzeGroupStats.board_id).where(
                    AnalyzeGroupStats.benchmark_id == world.benchmark,
                    AnalyzeGroupStats.group_id == world.group,
                )
            )
            assert board is not None
            assert (await marks_of(check, [board])).get(board)
