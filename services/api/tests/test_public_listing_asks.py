"""A public listing's refresh is asked by its own events, its setup's stored board and
its benchmark's asks, and never waits for the end of the owner's private pass."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from uuid import uuid4

import sqlalchemy as sa
from test_analyze_board_marks import _starter_down_for
from test_public_benchmarks import _listed

from ge_api.db import background
from ge_api.db.background import drain_beside
from ge_api.db.tables import (
    AnalyzeGroupStats,
    AnalyzeModelStats,
    LeaderboardModelSettings,
    PublicBenchmark,
)
from ge_api.services import analyze_rebuild, analyze_stats, leaderboard_model_refresh
from ge_api.services.analyze_parts import mark_boards
from ge_api.services.analyze_rebuild import (
    LISTING,
    ask_owed_beside,
    ask_owed_rebuilds,
    request_rebuilds,
)
from ge_api.services.leaderboard_model_refresh import mark_setups
from ge_api.services.public_benchmarks import refresh_listed
from ge_api.testing import worker_sessions


def _recorded_starts(monkeypatch) -> tuple[list[tuple], asyncio.Event]:
    """The (kind, owner, run_finished) of each start the process makes, and an event set
    at the first listing start, in place of Temporal."""
    started: list[tuple] = []
    asked = asyncio.Event()

    async def start(kind, owner, run_finished) -> None:
        """Record the start."""
        started.append((kind, owner, run_finished))
        if kind == LISTING:
            asked.set()

    monkeypatch.setattr(analyze_rebuild, "_starter", start)
    return started, asked


async def test_a_blocked_group_step_leaves_the_listing_asked(
    session, users, monkeypatch
):
    """A private group step that hangs does not delay the public page: the listed setup
    builds first, and storing its board asks the listing's refresh past its gap."""
    listing, benchmark, *_ = await _listed(session)
    await mark_setups(session, "benchmark", [listing.settings_id])
    started, asked = _recorded_starts(monkeypatch)
    release = asyncio.Event()

    async def blocked(*_args) -> None:
        """Hang until the test lets go, as a stuck statistics read does."""
        await release.wait()

    monkeypatch.setattr(analyze_stats, "_refresh_benchmark_group", blocked)
    owner = benchmark.benchmark_id
    rebuilt = asyncio.create_task(
        analyze_stats.rebuild_benchmark(worker_sessions(session), owner)
    )
    try:
        async with asyncio.timeout(10):
            await asked.wait()
        assert not rebuilt.done()
    finally:
        release.set()
        await rebuilt
    assert (LISTING, owner, True) in started


async def test_only_a_stamp_leaving_no_mark_skips_the_listings_gap(
    session, users, monkeypatch
):
    """A stamp that leaves a mark is followed by another build, so its listing's ask
    waits out the gap; a stamp that clears the setup asks past it."""
    listing, benchmark, *_ = await _listed(session)
    started, _ = _recorded_starts(monkeypatch)
    sessions, owner = worker_sessions(session), benchmark.benchmark_id
    stamp = await session.scalar(
        sa.select(LeaderboardModelSettings.updated_at).where(
            LeaderboardModelSettings.id == listing.settings_id
        )
    )
    for left in (True, False):
        started.clear()
        await leaderboard_model_refresh._stamp_built(
            sessions, listing.settings_id, stamp, left
        )
        await drain_beside()
        assert started == [(LISTING, owner, not left)]


async def test_a_pass_storing_only_a_group_board_asks_no_listing(
    session, users, monkeypatch
):
    """Only the listed setup's board feeds the page's leaderboard: a pass that stores
    a private group board and leaves the setup alone asks for no refresh."""
    listing, benchmark, *_ = await _listed(session)
    owner, sessions = benchmark.benchmark_id, worker_sessions(session)
    started, _ = _recorded_starts(monkeypatch)
    await analyze_stats.rebuild_benchmark(sessions, owner)
    boards = list(
        await session.scalars(
            sa.select(AnalyzeGroupStats.board_id).where(
                AnalyzeGroupStats.benchmark_id == owner
            )
        )
    )
    assert boards
    await mark_boards(session, boards)
    await drain_beside()
    started.clear()
    await analyze_stats.rebuild_benchmark(sessions, owner)
    await drain_beside()
    assert (LISTING, owner) not in {(kind, asked) for kind, asked, _ in started}


async def test_a_commit_asking_a_listed_benchmarks_pass_asks_its_refresh(
    session, users, monkeypatch
):
    """The asking commit reads which of its benchmarks are listed and asks their
    refreshes beside their passes, passing on a run's end; an unlisted one asks none."""
    # Review (PR 07, run_finished and the listed filter untested) does not hold: losing
    # either changes `tried` below. A dataset id is never a listed benchmark's id.
    listing, *_ = await _listed(session)
    listed, unlisted, tried = listing.benchmark_id, uuid4(), []
    monkeypatch.setattr(analyze_rebuild, "_starter", _starter_down_for(tried, 0))
    async with worker_sessions(session)() as writer, writer.begin():
        asked = [("benchmark", listed), ("benchmark", unlisted)]
        request_rebuilds(writer, asked, run_finished=True)
    await drain_beside()
    assert sorted(tried) == sorted(
        [("benchmark", listed, True), ("benchmark", unlisted, True)]
        + [(LISTING, listed, True)]
    )


async def test_a_rolled_back_ask_asks_no_refresh(session, users, monkeypatch):
    """A rolled-back transaction asked nothing, so no refresh starts."""
    listing, *_ = await _listed(session)
    tried: list[tuple] = []
    monkeypatch.setattr(analyze_rebuild, "_starter", _starter_down_for(tried, 0))
    async with worker_sessions(session)() as writer:
        await writer.begin()
        request_rebuilds(writer, [("benchmark", listing.benchmark_id)])
        await writer.rollback()
    await drain_beside()
    assert tried == []


async def test_a_released_savepoint_asks_at_the_outer_commit(
    session, users, monkeypatch
):
    """A savepoint's release is no commit: the listing's ask waits for the outermost
    one, as the rebuild's own ask does."""
    listing, *_ = await _listed(session)
    tried: list[tuple] = []
    monkeypatch.setattr(analyze_rebuild, "_starter", _starter_down_for(tried, 0))
    async with worker_sessions(session)() as writer, writer.begin():
        async with writer.begin_nested():
            request_rebuilds(writer, [("benchmark", listing.benchmark_id)])
        await drain_beside()
        assert tried == []
    await drain_beside()
    assert (LISTING, listing.benchmark_id, False) in tried


async def _stamp(session, listing, *, refreshed, stamped, built) -> None:
    """Set the listing's last refresh, its setup's stamp and its board's build time."""
    await session.execute(
        sa.update(PublicBenchmark)
        .where(PublicBenchmark.listing_id == listing.listing_id)
        .values(refreshed_at=refreshed)
    )
    await session.execute(
        sa.update(LeaderboardModelSettings)
        .where(LeaderboardModelSettings.id == listing.settings_id)
        .values(computed_at=stamped)
    )
    await session.execute(
        sa.update(AnalyzeModelStats)
        .where(AnalyzeModelStats.settings_id == listing.settings_id)
        .values(computed_at=built)
    )


async def test_the_start_pass_starts_a_listing_behind_its_board(
    session, users, monkeypatch
):
    """A lost refresh start leaves the listing older than its setup's stamp, or never
    refreshed; the start pass starts that listing and leaves a current one alone."""
    listing, benchmark, *_ = await _listed(session)
    sessions, owner = worker_sessions(session), benchmark.benchmark_id
    await analyze_stats.rebuild_benchmark(sessions, owner)
    await drain_beside()
    tried: list[tuple] = []
    monkeypatch.setattr(analyze_rebuild, "_starter", _starter_down_for(tried, 0))

    async def no_marks(_session, owed=False) -> set:
        """No board is marked, so only the listing read can start an owner."""
        return set()

    monkeypatch.setattr(analyze_stats, "marked_owners", no_marks)
    built = await session.scalar(
        sa.select(AnalyzeModelStats.computed_at).where(
            AnalyzeModelStats.settings_id == listing.settings_id
        )
    )
    assert built is not None
    second = timedelta(seconds=1)
    # The last row is a refresh that read the old board while its build committed: the
    # board's own time is before the refresh began, its stamp after.
    for refreshed, board, behind in (
        (built + second, built, False),
        (built - second, built, True),
        (built - second, built - 2 * second, True),
    ):
        await _stamp(session, listing, refreshed=refreshed, stamped=built, built=board)
        tried.clear()
        await ask_owed_rebuilds(sessions)
        assert ((LISTING, owner, False) in tried) is behind, (refreshed, board)
    await _stamp(session, listing, refreshed=None, stamped=built, built=built)
    tried.clear()
    await ask_owed_rebuilds(sessions)
    assert tried == [(LISTING, owner, False)]


async def test_a_refresh_is_timed_from_its_transactions_start(session, users):
    """A refresh's time is its transaction's start, on the database's clock, so a board
    stamped after the refresh began reads as newer than the listing."""
    listing, benchmark, *_ = await _listed(session)
    await refresh_listed(worker_sessions(session), benchmark.benchmark_id)
    await session.refresh(listing)
    assert listing.refreshed_at == await session.scalar(sa.select(sa.func.now()))


async def test_a_listing_start_that_fails_is_retried_by_the_start_pass(
    session, users, monkeypatch
):
    """Temporal refuses the first start; the start pass's retry finds the listing still
    behind its board and starts it."""
    listing, *_ = await _listed(session)
    tried: list[tuple] = []
    monkeypatch.setattr(analyze_rebuild, "_starter", _starter_down_for(tried, 1))
    monkeypatch.setattr(analyze_rebuild, "_sessions", None)
    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 0.0)

    async def no_marks(_session, owed=False) -> set:
        """No board is marked, so only the listing read can start an owner."""
        return set()

    monkeypatch.setattr(analyze_stats, "marked_owners", no_marks)
    ask_owed_beside(worker_sessions(session))
    await drain_beside()
    await drain_beside()
    started = (LISTING, listing.benchmark_id, False)
    assert tried == [started, started]
