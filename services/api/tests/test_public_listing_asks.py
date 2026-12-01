"""A public listing's refresh is asked by its own events, its setup's stored board and
its benchmark's asks, and never waits for the end of the owner's private pass."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa
from analyze_board_marks_support import _starter_down_for
from custom_benchmark_rounds_api_support import STRANGER, _trial
from public_analysis_support import _labelled, _pass
from temporalio.testing import ActivityEnvironment
from test_public_benchmarks import _listed, _parts, _second_run
from test_run_ends import _slot

from ge_api.db import background
from ge_api.db.background import drain_beside
from ge_api.db.tables import (
    AnalyzeGroupStats,
    AnalyzeModelStats,
    CustomBenchmark,
    LeaderboardModelSettings,
    PublicBenchmark,
)
from ge_api.services import analyze_rebuild, analyze_stats, leaderboard_model_refresh
from ge_api.services.analyze_parts import mark_boards
from ge_api.services.analyze_rebuild import (
    LISTING,
    ask_owed_beside,
    ask_owed_rebuilds,
    rebuild_owner,
    request_rebuilds,
)
from ge_api.services.custom_benchmarks import refresh_listings
from ge_api.services.leaderboard_model_refresh import mark_setups
from ge_api.services.public_benchmarks import (
    CARD,
    MEASURES,
    ask_pass_listing,
    refresh_listed,
)
from ge_api.testing import drain_score_queue, worker_sessions
from ge_worker.analyze_rebuild import AnalyzeRebuildActivities
from ge_worker.workflows.analyze_rebuild import AnalyzeRebuildInput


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

    async def blocked(*_args) -> analyze_stats.Computed:
        """Hang until the test lets go, as a stuck statistics read does."""
        await release.wait()
        return analyze_stats.Computed(analyze_stats._nothing, analyze_stats._nothing)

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


async def test_a_benchmarks_pass_asks_its_listing_and_an_unlisted_one_none(
    session, users, monkeypatch
):
    """The ask a pass makes as it starts names its benchmark's listing when it has one,
    and asks nothing for a benchmark with none."""
    _, benchmark, *_ = await _listed(session)
    started, _ = _recorded_starts(monkeypatch)
    sessions = worker_sessions(session)
    for owner, asked in ((benchmark.benchmark_id, True), (uuid4(), False)):
        started.clear()
        await ask_pass_listing(sessions, owner)
        await drain_beside()
        assert started == ([(LISTING, owner, False)] if asked else [])


async def test_a_lost_listing_only_ask_heals_at_the_next_pass_no_commit_asked(
    session, users, monkeypatch
):
    """A rename whose listing start fails is lost, as on main: the start pass's retry
    finds nothing to ask; the benchmark's next pass, asked by no commit, heals it."""
    listing, benchmark, *_ = await _listed(session)
    sessions, owner = worker_sessions(session), benchmark.benchmark_id
    await refresh_listed(sessions, owner)
    tried: list[tuple] = []
    monkeypatch.setattr(analyze_rebuild, "_starter", _starter_down_for(tried, 1))
    monkeypatch.setattr(analyze_rebuild, "_sessions", None)
    async with sessions() as writer, writer.begin():
        renamed = await writer.get(CustomBenchmark, owner)
        assert renamed is not None
        renamed.name = "Renamed for the listing"
        await refresh_listings(writer, CustomBenchmark.benchmark_id == owner)
    await drain_beside()
    assert tried == [(LISTING, owner, False)]
    tried.clear()
    await ask_owed_rebuilds(sessions)
    assert (LISTING, owner, False) not in tried
    await ActivityEnvironment().run(
        AnalyzeRebuildActivities(sessions).rebuild,
        AnalyzeRebuildInput(kind="benchmark", owner_id=str(owner)),
    )
    await drain_beside()
    assert (LISTING, owner, False) in tried
    await refresh_listed(sessions, owner)
    assert "Renamed for the listing" in json.dumps(
        (await _parts(session, listing))[CARD]
    )


async def test_the_start_ask_and_the_setups_stamp_leave_the_listing_current(
    session, users, monkeypatch
):
    """The ask at a pass's start refreshes from the boards as they stood; the listed
    setup's stamp carries what the pass built, so the two leave the listing current."""
    listing, benchmark, tasks = await _labelled(session)
    sessions, owner = worker_sessions(session), benchmark.benchmark_id
    await _pass(session, listing, benchmark)
    before = (await _parts(session, listing))[MEASURES]
    await _second_run(session, benchmark, tasks, by=STRANGER, reward=0.9)
    await drain_score_queue(session, rebuild=False)
    started, _ = _recorded_starts(monkeypatch)
    await ask_pass_listing(sessions, owner)
    await refresh_listed(sessions, owner)
    assert (await _parts(session, listing))[MEASURES] == before
    await rebuild_owner(sessions, "benchmark", owner)
    await drain_beside()
    await refresh_listed(sessions, owner)
    after = await _parts(session, listing)
    assert after[MEASURES] != before
    await refresh_listed(sessions, owner)
    assert await _parts(session, listing) == after
    asks = [start for start in started if start[0] == LISTING]
    assert asks == [(LISTING, owner, False), (LISTING, owner, True)]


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


async def test_a_commit_whose_projection_asks_a_pass_asks_its_listing(
    session, users, monkeypatch
):
    """The listing listener runs after the score projection's, so a run's last job
    scored in this commit asks its listing's refresh too, past the gap."""
    _, benchmark, tasks, group = await _listed(session)
    tried: list[tuple] = []
    monkeypatch.setattr(analyze_rebuild, "_starter", _starter_down_for(tried, 0))
    async with worker_sessions(session)() as writer, writer.begin():
        ended, _ = await _trial(writer, group, tasks[0], model="model-e")
        await _slot(writer, group, tasks[0], ended)
    await drain_beside()
    owner = benchmark.benchmark_id
    assert sorted(tried) == [("benchmark", owner, True), (LISTING, owner, True)]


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
    one, while a rolled-back savepoint's benchmark ask and run-end flag are dropped."""
    listing, *_ = await _listed(session)
    other, *_ = await _listed(session)
    tried: list[tuple] = []
    monkeypatch.setattr(analyze_rebuild, "_starter", _starter_down_for(tried, 0))
    async with worker_sessions(session)() as writer, writer.begin():
        async with writer.begin_nested():
            request_rebuilds(writer, [("benchmark", listing.benchmark_id)])
        with pytest.raises(RuntimeError):
            async with writer.begin_nested():
                request_rebuilds(
                    writer,
                    [
                        ("benchmark", listing.benchmark_id),
                        ("benchmark", other.benchmark_id),
                    ],
                    run_finished=True,
                )
                raise RuntimeError("savepoint rolled back")
        await drain_beside()
        assert tried == []
    await drain_beside()
    assert sorted(tried) == [
        ("benchmark", listing.benchmark_id, False),
        (LISTING, listing.benchmark_id, False),
    ]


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
