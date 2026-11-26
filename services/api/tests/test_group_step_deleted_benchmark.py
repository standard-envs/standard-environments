"""A benchmark deleted after a rebuild step computed its result: the step's store writes
nothing for it, so the pass fails no step and its workflow does not back off."""

import asyncio
from typing import Any
from uuid import UUID

import pytest
import sqlalchemy as sa
from leaderboard_groups_support import comparison_document
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_analyze_judge_row_lock_order import _delete_benchmark
from test_custom_benchmark_rounds_api import OWNER
from test_group_step_row_lock_order import _groups, _put, _put_selection, _ready

from ge_api.db.tables import AnalyzeGroupStats, CustomBenchmark
from ge_api.services import analyze_stats
from ge_api.services.analyze_parts import marks_of
from ge_api.services.analyze_rebuild import RebuildPass
from ge_api.services.custom_benchmarks import set_member_order
from ge_api.testing import as_user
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
    """A save landing after the pass read its boards gives the new group no held row; a
    delete before its store leaves nothing to write, so no step fails."""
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

    async def then_save(session, boards, owed: bool = False):
        """Read the marks; right after the pass's judge read, the owner saves Late."""
        nonlocal reads
        found = await real(session, boards, owed)
        if owed:
            return found
        reads += 1
        if reads == 2:
            saved = await _put(
                client, benchmark_id, settings["version"], [*settings["groups"], late]
            )
            assert saved.status_code == 200, f"setup: {saved.text}"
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


@pytest.mark.parametrize("scene", ["marked", "unavailable"])
async def test_a_held_or_unavailable_group_deleted_before_its_store_fails_no_step(
    client, api_app, isolated_engine, monkeypatch, scene
):
    """Controls: a marked held row stops at `_moved`; an unavailable group (no row, or
    a blank one) computes no page. Neither step fails, before or after the fix."""
    factory, plain, benchmark_id, split_id, _ = await _ready(
        client, api_app, isolated_engine, monkeypatch
    )
    await _built(factory, benchmark_id)
    if scene == "marked":
        selection = await client.get(
            f"/custom-benchmarks/{benchmark_id}/leaderboard/settings",
            headers=as_user(OWNER),
        )
        assert selection.status_code == 200, f"setup: {selection.text}"
        saved = await _put_selection(client, benchmark_id, selection.json())
        assert saved.status_code == 200, f"setup: {saved.text}"
        held = [
            row.board_id for row in await _group_rows(plain, benchmark_id, split_id)
        ]
        async with plain() as check:
            assert held and await marks_of(check, held), "setup: Split is not marked"
    else:
        members = [
            UUID(t["task_id"]) for t in (await _groups(client, benchmark_id))["tasks"]
        ]
        async with factory() as edit:
            owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
            await set_member_order(edit, owner, benchmark_id, members[1:], members)
            await edit.commit()
        await _built(factory, benchmark_id)
        rows = await _group_rows(plain, benchmark_id, split_id)
        assert all(row.page_id is None for row in rows), "setup: Split is still built"
    reached, release = _pause_group(monkeypatch, split_id)
    rebuilt = await _crossed(client, factory, plain, benchmark_id, reached, release)
    assert not rebuilt.failed, rebuilt
