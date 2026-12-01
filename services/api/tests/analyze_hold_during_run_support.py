"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from analyze_board_support import THREE, _scored
from custom_benchmark_rounds_api_support import (
    _trial,
)
from test_run_ends import _fail_retryably, _slot

from ge_api.testing import drain_score_queue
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


#: Statements only a statistics build sends: its cell write and its pair query.
STATISTICS = ("INSERT INTO analyze_board_cells", "FROM cells a JOIN cells b")
