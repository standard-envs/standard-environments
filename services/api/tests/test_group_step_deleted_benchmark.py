"""A benchmark deleted after a rebuild step computed its result: the step's store writes
nothing for it, so the pass fails no step and its workflow does not back off."""

import asyncio
from contextvars import ContextVar
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from leaderboard_groups_support import comparison_document
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_analyze_judge_row_lock_order import _delete_benchmark
from test_bench_row_placeholder_lock_order import _world
from test_custom_benchmark_rounds_api import OWNER
from test_group_step_row_lock_order import _groups, _put, _ready

from ge_api.db.session import SESSION_AUTOFLUSH
from ge_api.db.tables import AnalyzeGroupStats, CustomBenchmark
from ge_api.deps import get_session
from ge_api.services import analyze_stats
from ge_api.services.analyze_parts import marks_of
from ge_api.services.analyze_rebuild import RebuildPass
from ge_api.services.custom_benchmarks import set_member_order
from ge_core.ports.identity import Principal, Role


async def _built(factory: async_sessionmaker[AsyncSession], benchmark_id: UUID) -> None:
    """Run one pass, so every saved group is stored and no board is left marked."""
    rebuilt = await analyze_stats.rebuild_benchmark(factory, benchmark_id)
    assert not rebuilt.failed, f"setup: a pass before the scene failed: {rebuilt}"


async def _group_rows(plain, benchmark_id: UUID, group_id: UUID | None = None) -> list:
    """The stored group rows of the benchmark, or of one of its groups."""
    query = sa.select(AnalyzeGroupStats).where(
        AnalyzeGroupStats.benchmark_id == benchmark_id
    )
    if group_id is not None:
        query = query.where(AnalyzeGroupStats.group_id == group_id)
    async with plain() as check:
        return list(await check.scalars(query))


def _pause_group(monkeypatch, target: UUID) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold *target*'s group step once computed, before its lock; other steps go on."""
    reached, release = asyncio.Event(), asyncio.Event()
    real = analyze_stats._lock_group

    async def paused(session, benchmark_id: UUID, group_id: UUID) -> None:
        """Wait before the named group's lock, then take the real one."""
        if group_id == target:
            reached.set()
            await release.wait()
        await real(session, benchmark_id, group_id)

    monkeypatch.setattr(analyze_stats, "_lock_group", paused)
    return reached, release


async def _crossed(
    client,
    factory: async_sessionmaker[AsyncSession],
    plain,
    benchmark_id: UUID,
    reached: asyncio.Event,
    release: asyncio.Event,
) -> RebuildPass:
    """Run a pass to its pause, delete the benchmark through its own route, then let the
    pass go on; returns what the pass reports."""
    holding = asyncio.create_task(
        analyze_stats.rebuild_benchmark(factory, benchmark_id)
    )
    arrived = asyncio.create_task(reached.wait())
    try:
        await asyncio.wait(
            {arrived, holding}, timeout=60, return_when=asyncio.FIRST_COMPLETED
        )
        if not reached.is_set():
            ended: Any = holding.exception() if holding.done() else "still running"
            raise AssertionError(f"setup: the pass never reached the pause: {ended!r}")
        await asyncio.wait_for(_delete_benchmark(client, benchmark_id), 60)
        release.set()
        rebuilt = await asyncio.wait_for(holding, 60)
    finally:
        release.set()
        for task in (holding, arrived):
            if not task.done():
                task.cancel()
        await asyncio.gather(holding, arrived, return_exceptions=True)
    async with plain() as check:
        assert await check.get(CustomBenchmark, benchmark_id) is None, (
            "setup: the delete route left the benchmark"
        )
    assert not await _group_rows(plain, benchmark_id), "a deleted benchmark kept rows"
    return rebuilt


async def test_a_group_saved_mid_pass_and_deleted_before_its_store_fails_no_step(
    client, api_app, isolated_engine, monkeypatch
):
    """A save landing after the pass read its marks gives the new group a mark the pass
    never saw; a delete before its store leaves nothing to write, so no step fails."""
    factory, plain, benchmark_id, _, _ = await _ready(
        client, api_app, isolated_engine, monkeypatch
    )
    await _built(factory, benchmark_id)
    settings = await _groups(client, benchmark_id)
    late = comparison_document(
        settings,
        name="Late",
        task_versions="separate",
        harness_version_mode="separate",
    )
    reached, release = _pause_group(monkeypatch, UUID(late["group_id"]))
    real = analyze_stats._owner_marks
    reads = 0
    seen: set[UUID] = set()

    async def then_save(session, boards, owed: bool = False):
        """Read the marks; right after the pass's judge read, the owner saves Late."""
        nonlocal reads
        found = await real(session, boards, owed)
        if owed:
            return found
        reads += 1
        seen.update(row.board_id for row in found[0])
        seen.update(found[1])
        if reads == 2:
            saved = await _put(
                client, benchmark_id, settings["version"], [*settings["groups"], late]
            )
            assert saved.status_code == 200, f"setup: {saved.text}"
            held = {
                row.board_id
                for row in await _group_rows(
                    plain, benchmark_id, UUID(late["group_id"])
                )
            }
            assert held, "setup: the save gave Late no row"
            assert not held & seen, "setup: the pass saw Late's mark"
        return found

    monkeypatch.setattr(analyze_stats, "_owner_marks", then_save)
    rebuilt = await _crossed(client, factory, plain, benchmark_id, reached, release)
    assert not rebuilt.failed, rebuilt


async def test_a_benchmark_deleted_after_its_rounds_read_fails_no_step(
    client, api_app, isolated_engine, monkeypatch
):
    """A delete between the rounds read and their write leaves nothing to write, so the
    rounds step fails nothing."""
    factory, plain, benchmark_id, _, _ = await _ready(
        client, api_app, isolated_engine, monkeypatch
    )
    await _built(factory, benchmark_id)
    reached, release = asyncio.Event(), asyncio.Event()
    real = analyze_stats._read_stored_rounds

    async def then_wait(session, benchmark_id: UUID):
        """Read the rounds to store, then wait before their write."""
        written = await real(session, benchmark_id)
        if written is not None:
            reached.set()
            await release.wait()
        return written

    monkeypatch.setattr(analyze_stats, "_read_stored_rounds", then_wait)
    rebuilt = await _crossed(client, factory, plain, benchmark_id, reached, release)
    assert not rebuilt.failed, rebuilt


async def test_a_delete_after_the_rounds_check_lands_after_their_write(
    client, api_app, isolated_engine, monkeypatch
):
    """A delete starting once the rounds write has checked the benchmark waits for that
    write to commit, so the rounds step fails nothing."""
    factory, plain, benchmark_id, _, _ = await _ready(
        client, api_app, isolated_engine, monkeypatch
    )
    await _built(factory, benchmark_id)
    reached, release = asyncio.Event(), asyncio.Event()
    writing: ContextVar[bool] = ContextVar("writing", default=False)
    real_write = analyze_stats._write_stored_rounds
    real_share = analyze_stats._share_benchmark

    async def flagged(session, benchmark_id: UUID, written) -> None:
        """Run the rounds write with its flag set, so only its own check pauses."""
        token = writing.set(True)
        try:
            await real_write(session, benchmark_id, written)
        finally:
            writing.reset(token)

    async def then_wait(session, benchmark_id: UUID) -> bool:
        """Check the benchmark; inside the rounds write, wait once it is found."""
        found = await real_share(session, benchmark_id)
        if writing.get() and found and not reached.is_set():
            reached.set()
            await release.wait()
        return found

    monkeypatch.setattr(analyze_stats, "_write_stored_rounds", flagged)
    monkeypatch.setattr(analyze_stats, "_share_benchmark", then_wait)
    holding = asyncio.create_task(
        analyze_stats.rebuild_benchmark(factory, benchmark_id)
    )
    arrived = asyncio.create_task(reached.wait())
    deleted = False
    try:
        await asyncio.wait(
            {arrived, holding}, timeout=60, return_when=asyncio.FIRST_COMPLETED
        )
        if not reached.is_set():
            ended: Any = holding.exception() if holding.done() else "still running"
            raise AssertionError(f"setup: the write never reached its check: {ended!r}")
        # Review finding answered: a refused probe is the delete route's own wait on
        # this row, which calling the route could show only by polling `pg_locks`;
        # without the key share the probe takes the lock and the rebuild fails.
        async with plain() as probe:
            try:
                await probe.execute(
                    sa.select(CustomBenchmark.benchmark_id)
                    .where(CustomBenchmark.benchmark_id == benchmark_id)
                    .with_for_update(nowait=True)
                )
            except sa.exc.DBAPIError as exc:
                if getattr(exc.orig, "sqlstate", None) != "55P03":
                    raise
            else:
                # Nothing holds the row: the delete lands before the rounds insert.
                await probe.rollback()
                await asyncio.wait_for(_delete_benchmark(client, benchmark_id), 60)
                deleted = True
        release.set()
        rebuilt = await asyncio.wait_for(holding, 60)
    finally:
        release.set()
        for task in (holding, arrived):
            if not task.done():
                task.cancel()
        await asyncio.gather(holding, arrived, return_exceptions=True)
    assert not rebuilt.failed, rebuilt
    if not deleted:
        await asyncio.wait_for(_delete_benchmark(client, benchmark_id), 60)
    assert not await _group_rows(plain, benchmark_id), "a deleted benchmark kept rows"


async def test_a_marked_held_group_deleted_before_its_store_fails_no_step(
    client, api_app, isolated_engine, monkeypatch
):
    """Control: a member drop marks Split's held rows, which only `_moved` guarded
    before the fix; a delete before its store fails no step, before or after the fix."""
    factory, plain, benchmark_id, split_id, _ = await _ready(
        client, api_app, isolated_engine, monkeypatch
    )
    await _built(factory, benchmark_id)
    members = [
        UUID(t["task_id"]) for t in (await _groups(client, benchmark_id))["tasks"]
    ]
    async with factory() as edit:
        owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
        await set_member_order(edit, owner, benchmark_id, members[1:], members)
        await edit.commit()
    held = [row.board_id for row in await _group_rows(plain, benchmark_id, split_id)]
    async with plain() as check:
        assert held and await marks_of(check, held), "setup: Split is not marked"
    reached, release = _pause_group(monkeypatch, split_id)
    rebuilt = await _crossed(client, factory, plain, benchmark_id, reached, release)
    assert not rebuilt.failed, rebuilt


async def test_a_blank_row_group_deleted_before_its_store_fails_no_step(
    client, api_app, isolated_engine, monkeypatch
):
    """Control: an unavailable group holds one blank row, emptied in place; a delete
    before its store fails no step, as no insert targets the deleted benchmark."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=SESSION_AUTOFLUSH
    )
    plain = async_sessionmaker(isolated_engine, expire_on_commit=False)
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    world = await _world(factory)
    reached, release = _pause_group(monkeypatch, world.group)
    rebuilt = await _crossed(client, factory, plain, world.benchmark, reached, release)
    assert not rebuilt.failed, rebuilt
