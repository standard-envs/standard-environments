"""A job scored in a run still going asks for no pass, so a board's statistics and its
stored leaderboard page stay as they were; the run's end asks once and builds them."""

import sqlalchemy as sa
from analyze_board_support import THREE, _scored
from custom_benchmark_rounds_api_support import (
    _trial,
)
from test_run_ends import _fail_retryably, _slot

from ge_api.db.tables import (
    AnalyzeGroupStats,
)
from ge_api.services import (
    analyze_rebuild,
)
from ge_api.services.analyze_rebuild import (
    REBUILD_KEY,
    RUN_FINISHED_KEY,
    rebuild_owner,
)
from ge_api.testing import drain_score_queue, worker_sessions
from ge_core.ports.runner import RunStatus

#: The model whose run group is still filling in.
LATE = "model-d"
#: Token counts for its trials, so each stores a metric row a test can copy.
TOKENS = (1000, 400, 200)


async def _going_run(session, retrying=False):
    """Three complete run groups, so the compared set holds still, a run with one job
    still running (*retrying*: failed, awaiting its automatic retry decision), and a
    fourth model with one scored task already on the board."""
    benchmark, tasks, launch = await _scored(session, THREE)
    going, _ = await _trial(session, launch, tasks[2], model="model-g", failed=retrying)
    if retrying:
        _fail_retryably(going)
    else:
        going.status = RunStatus.RUNNING
    await _slot(session, launch, tasks[2], going)
    first, _ = await _trial(
        session, launch, tasks[0], model=LATE, reward=0.5, tokens=TOKENS
    )
    await _slot(session, launch, tasks[0], first)
    await session.flush()
    await drain_score_queue(session)
    return benchmark, tasks, launch, going


def _key(document, model):
    """The short key the board gives *model*'s run group."""
    [found] = [c["key"] for c in document["configurations"] if c["model"] == model]
    return found


async def _page(session, board):
    """The board row's stored leaderboard page."""
    return await session.scalar(
        sa.select(AnalyzeGroupStats.page).where(
            AnalyzeGroupStats.board_id == board.board_id
        )
    )


#: Statements only a statistics build sends: its cell write and its pair query.
STATISTICS = ("INSERT INTO analyze_board_cells", "FROM cells a JOIN cells b")


async def _drained(session, *, rebuild=True):
    """Drain the queue as a commit does; return the owners asked for, and those asked as
    a run's end; with *rebuild*, run only the passes those asks would start."""
    info = session.sync_session.info
    info.pop(REBUILD_KEY, None)
    info.pop(RUN_FINISHED_KEY, None)
    # A commit flushes first, so a status set since the last flush queues its change.
    await session.flush()
    await drain_score_queue(session, rebuild=False)
    asked = (info.pop(REBUILD_KEY, set()), info.pop(RUN_FINISHED_KEY, set()))
    if rebuild:
        await session.flush()
        for kind, owner_id in sorted(asked[0]):
            await rebuild_owner(worker_sessions(session), kind, owner_id)
    return asked


async def _passes(session):
    """Drain as a commit does and run what it asks as the worker does, a benchmark's
    listing after its pass (`_ask_listings`); returns the owners asked for."""
    asked, _ = await _drained(session, rebuild=False)
    for kind, owner_id in sorted(asked):
        await rebuild_owner(worker_sessions(session), kind, owner_id)
        if kind == "benchmark":
            # The stored flag's triggers fire at commit, which a test session never
            # reaches (`_settle` in test_public_benchmarks).
            await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
            await session.execute(sa.text("SET CONSTRAINTS ALL DEFERRED"))
            await rebuild_owner(
                worker_sessions(session), analyze_rebuild.LISTING, owner_id
            )
    return asked
