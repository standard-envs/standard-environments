"""A job scored in a run still going asks for no pass, so a board's statistics and its
stored leaderboard page stay as they were; the run's end asks once and builds them."""

from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from leaderboard_groups_support import seed_board_evidence
from public_analysis_support import _labelled
from test_analyze_board import THREE, _boards, _scored
from test_analyze_board_marks import _trialless_job
from test_custom_benchmark_leaderboard import _launch
from test_custom_benchmark_rounds_api import (
    FINISHED,
    STRANGER,
    _benchmark,
    _group,
    _trial,
)
from test_model_setup_boards import _error_on_a_version_only_the_other_group_sampled
from test_public_benchmarks import _listed, _parts, _refresh, _second_run
from test_watched_groups import _fail_retryably, _slot

from ge_api.db import background
from ge_api.db.tables import (
    AnalyzeBoardPart,
    AnalyzeGroupStats,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupJob,
    ScoreRefreshQueue,
)
from ge_api.services import (
    analyze_parts,
    analyze_rebuild,
    analyze_stats,
    score_projection,
)
from ge_api.services.analyze_rebuild import (
    REBUILD_KEY,
    RUN_FINISHED_KEY,
    RebuildPass,
    rebuild_all_marked,
    rebuild_owner,
    start_rebuilds,
)
from ge_api.services.leaderboard_model_refresh import marked_model_group_owners
from ge_api.services.public_benchmarks import ANALYSIS, MEASURES
from ge_api.services.run_group_retries import schedule_automatic_run_group_retries
from ge_api.services.run_groups import (
    cancel_run_group,
    pause_run_group,
    request_group_cancel,
    resume_run_group,
)
from ge_api.testing import drain_score_queue, statement_log, worker_sessions
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus
from ge_worker.store import defer_unstarted_launch, nack, requeue_interrupted_launch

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


@pytest.mark.parametrize(
    ("status", "trial"),
    [
        (RunStatus.SUCCEEDED, {"reward": 0.75}),
        (RunStatus.SUCCEEDED, {"reward": 0.0, "timeout_zero": True}),
        (RunStatus.FAILED, None),
        (RunStatus.CANCELLED, None),
    ],
    ids=["scored", "timed out", "failed with no score", "cancelled"],
)
async def test_a_going_runs_scores_ask_nothing_and_its_end_asks_once(
    session, users, status, trial
):
    """No scored job of a run asks while another of its jobs is going, its first
    included; the last job ends the run however it ends, and asks once, past the gap."""
    benchmark, tasks, _ = await _scored(session, THREE)
    await drain_score_queue(session)
    owner = ("benchmark", benchmark.benchmark_id)
    run = await _launch(session, benchmark, tasks, tasks)
    if trial is None:
        last = await _trialless_job(session, tasks[2], RunStatus.RUNNING)
        ids = dict(group_id=run.group_id, task_id=tasks[2].task_id)
        session.add(RunGroupJob(**ids, job_id=last.job_id))
    else:
        # Its trial lands while the job still runs: results land before the status.
        last, _ = await _trial(session, run, tasks[2], model=LATE, **trial)
        last.status = RunStatus.RUNNING
    await _slot(session, run, tasks[2], last)
    for task in tasks[:2]:
        job, _ = await _trial(session, run, task, model=LATE, reward=0.5)
        await _slot(session, run, task, job)
        assert await _drained(session) == (set(), set())
    last.status = status
    assert await _drained(session) == ({owner}, {owner})


async def test_a_job_in_a_going_run_moves_neither_the_statistics_nor_the_page(
    session, users
):
    """A going run's job asks for no pass, so the board's document, its time and its
    stored leaderboard page all stay as they were until the run ends."""
    benchmark, tasks, launch, _ = await _going_run(session)
    [before] = await _boards(session, benchmark)
    page = await _page(session, before)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    with statement_log(session) as statements:
        assert await _drained(session) == (set(), set())
    [after] = await _boards(session, benchmark)
    assert after.document == before.document
    assert after.computed_at == before.computed_at
    # The row's ids describe the document it holds, so they wait with it.
    assert after.trial_ids == before.trial_ids
    assert not [s for s in statements if any(mark in s for mark in STATISTICS)]
    assert await _page(session, after) == page
    # The mark stays, so the page says a run is in progress until the run ends.
    marks = await analyze_parts.marks_of(session, [after.board_id])
    assert [why for _, why in marks.values()] == ["score"]


async def test_another_owners_going_run_on_a_shared_task_holds_the_board(
    session, users
):
    """A run is found by the task families it ran, whoever launched it: a score mark
    whose own run has ended stays held while another owner's run on that task goes."""
    benchmark, tasks, launch, going = await _going_run(session)
    other = await _launch(session, benchmark, tasks, tasks)
    other.submitted_by = STRANGER
    theirs, _ = await _trial(session, other, tasks[1], model="model-h")
    theirs.status = RunStatus.RUNNING
    await _slot(session, other, tasks[1], theirs)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    await session.flush()
    await drain_score_queue(session)
    [held] = await _boards(session, benchmark)
    # The scoring run ends with no drain, so the score mark outlives it.
    going.status = RunStatus.SUCCEEDED
    await session.flush()
    with statement_log(session) as statements:
        await rebuild_all_marked(worker_sessions(session))
    assert not [s for s in statements if any(mark in s for mark in STATISTICS)]
    [still] = await _boards(session, benchmark)
    assert still.document == held.document
    theirs.status = RunStatus.SUCCEEDED
    await session.flush()
    await drain_score_queue(session)
    [whole] = await _boards(session, benchmark)
    assert whole.computed_at > held.computed_at


async def test_a_failure_awaiting_its_automatic_retry_holds_the_board(session, users):
    """A failed job the scheduler may still retry leaves its run unsettled, so its score
    asks nothing; a retry decision with no replacement ends it, asks once and builds."""
    benchmark, tasks, launch, going = await _going_run(session, retrying=True)
    [before] = await _boards(session, benchmark)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    with statement_log(session) as statements:
        assert await _drained(session) == (set(), set())
    assert not [s for s in statements if any(mark in s for mark in STATISTICS)]
    [held] = await _boards(session, benchmark)
    assert held.document == before.document
    marks = await analyze_parts.marks_of(session, [held.board_id])
    assert [why for _, why in marks.values()] == ["score"]
    result = await schedule_automatic_run_group_retries(
        session, now=FINISHED, limit=1, source_job_ids=[going.job_id]
    )
    assert result.refused == 1
    owner = ("benchmark", benchmark.benchmark_id)
    info = session.sync_session.info
    assert (info.pop(REBUILD_KEY), info.pop(RUN_FINISHED_KEY)) == ({owner}, {owner})
    await rebuild_owner(worker_sessions(session), *owner)
    [whole] = await _boards(session, benchmark)
    assert whole.computed_at > held.computed_at
    assert not await analyze_parts.marks_of(session, [whole.board_id])


def _starts(monkeypatch):
    """Record the rebuilds each commit starts, as (owners, those past the gap)."""
    started = []

    def record(owners, run_finished=()):
        """Keep one commit's starts."""
        started.append((set(owners), set(run_finished)))

    monkeypatch.setattr(analyze_rebuild, "start_rebuilds", record)
    return started


async def test_cancelling_a_run_whose_last_job_awaits_its_retry_ends_it(
    session, users, monkeypatch
):
    """A cancel settles a failed job still awaiting its automatic retry and changes no
    status, so the cancel's commit ends the run and asks once, past the gap."""
    benchmark, tasks, launch, _ = await _going_run(session, retrying=True)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    assert await _drained(session) == (set(), set())
    started = _starts(monkeypatch)
    await request_group_cancel(session, launch)
    await session.commit()
    owner = ("benchmark", benchmark.benchmark_id)
    assert started == [({owner}, {owner})]
    # A second cancel of the ended run asks for nothing more.
    await request_group_cancel(session, launch)
    await session.commit()
    assert started == [({owner}, {owner})]


async def test_a_cancel_that_ends_a_run_reaches_its_listing(
    session, users, monkeypatch
):
    """A cancel's commit asks for the run it ended in a listener registered before
    `_ask_listings`, so the benchmark's listing is asked with it, past the gap."""
    _, benchmark, tasks, _ = await _listed(session)
    run = await _launch(session, benchmark, tasks, tasks)
    done, _ = await _trial(session, run, tasks[0], model=LATE, reward=0.5)
    await _slot(session, run, tasks[0], done)
    going, _ = await _trial(session, run, tasks[-1], model=LATE, failed=True)
    _fail_retryably(going)
    await _slot(session, run, tasks[-1], going)
    assert await _drained(session) == (set(), set())
    started = _starts(monkeypatch)
    await request_group_cancel(session, run)
    await session.commit()
    owner = ("benchmark", benchmark.benchmark_id)
    listing = (analyze_rebuild.LISTING, benchmark.benchmark_id)
    assert started == [({owner, listing}, {owner, listing})]


async def _job(session, run, task, status):
    """A job of *run* on *task* in *status*, with no trial yet."""
    job = await _trialless_job(session, task, status)
    ids = dict(group_id=run.group_id, task_id=task.task_id)
    session.add(RunGroupJob(**ids, job_id=job.job_id))
    await _slot(session, run, task, job)
    return job


async def _paused_run(session, *, running):
    """A run with one scored job held on its board, one job queued and, with *running*,
    one still running; returns the benchmark, its tasks, the run and the running job."""
    benchmark, tasks, _ = await _scored(session, THREE)
    await drain_score_queue(session)
    run = await _launch(session, benchmark, tasks, tasks)
    await _job(session, run, tasks[2], RunStatus.PENDING)
    job = await _job(session, run, tasks[1], RunStatus.RUNNING) if running else None
    scored, _ = await _trial(session, run, tasks[0], model=LATE, reward=0.5)
    await _slot(session, run, tasks[0], scored)
    assert await _drained(session) == (set(), set())
    return benchmark, tasks, run, job


def _submitter(run):
    """The principal who launched *run*, who may pause, resume and cancel it."""
    return Principal(user_id=run.submitted_by, role=Role.CONTRIBUTOR)


async def _pause(session, run):
    """Pause *run* as its submitter does, committing as the route does."""
    await pause_run_group(session, run.group_id, _submitter(run))


async def _cancel(session, run):
    """Cancel *run* as its submitter does, committing as the route does."""
    await cancel_run_group(session, run.group_id, _submitter(run))


async def test_a_pause_locks_every_job_and_asks_once(session, users, monkeypatch):
    """A pause holds a run's queued jobs with no deadline, so its commit ends the run
    for its boards and asks once, after locking every job whose drain could race it."""
    benchmark, _, run, _ = await _paused_run(session, running=False)
    started = _starts(monkeypatch)
    with statement_log(session) as statements:
        await _pause(session, run)
    locks = [i for i, s in enumerate(statements) if "FOR NO KEY UPDATE" in s]
    marks = [i for i, s in enumerate(statements) if "INTO analyze_board_parts" in s]
    assert locks and marks and locks[-1] < marks[0]
    owner = ("benchmark", benchmark.benchmark_id)
    assert started == [({owner}, {owner})]


async def test_a_paused_run_ends_once_with_its_last_launched_job(
    session, users, monkeypatch
):
    """A pause holds only queued jobs, so a run's launched jobs keep it going: the pause
    and the first job's end ask nothing; the last one's end asks once, past the gap."""
    benchmark, tasks, _ = await _scored(
        session, {model: (*rewards, 0.5) for model, rewards in THREE.items()}
    )
    await drain_score_queue(session)
    run = await _launch(session, benchmark, tasks, tasks)
    await _job(session, run, tasks[3], RunStatus.PENDING)
    first = await _job(session, run, tasks[1], RunStatus.RUNNING)
    last = await _job(session, run, tasks[2], RunStatus.RUNNING)
    scored, _ = await _trial(session, run, tasks[0], model=LATE, reward=0.5)
    await _slot(session, run, tasks[0], scored)
    assert await _drained(session) == (set(), set())
    [board] = await _boards(session, benchmark)
    started = _starts(monkeypatch)
    await _pause(session, run)
    first.status = RunStatus.FAILED
    assert await _drained(session, rebuild=False) == (set(), set())
    assert started == []
    marks = await analyze_parts.marks_of(session, [board.board_id])
    assert [why for _, why in marks.values()] == ["score"]
    last.status = RunStatus.SUCCEEDED
    owner = ("benchmark", benchmark.benchmark_id)
    assert await _drained(session, rebuild=False) == ({owner}, {owner})
    marks = await analyze_parts.marks_of(session, [board.board_id])
    assert [why for _, why in marks.values()] == [analyze_parts.DATA]


async def _interrupted(session, job):
    """The worker's requeue of a launch that never recorded its handle."""
    requeue_interrupted_launch(job)


async def _stopped_by_the_pause(session, job):
    """The worker's requeue of a claim the pause stopped before its launch."""
    await defer_unstarted_launch(session, job, error=None, retry_in_seconds=0)


async def _launch_failed(session, job):
    """The worker's requeue of a launch that failed with attempts to spare."""
    await nack(session, job, error="launch failed")


@pytest.mark.parametrize(
    "requeue", [_interrupted, _stopped_by_the_pause, _launch_failed]
)
async def test_a_paused_run_ends_when_its_last_launched_job_is_requeued(
    session, users, monkeypatch, requeue
):
    """A launch the worker returns to the queue waits on the pause like a queued job, so
    its run has nothing launched left and ends for its boards."""
    benchmark, _, run, running = await _paused_run(session, running=True)
    # As admission's claim leaves a job: one attempt charged and a start time.
    running.attempts, running.started_at = 1, datetime.now(UTC)
    started = _starts(monkeypatch)
    await _pause(session, run)
    assert started == []
    await requeue(session, running)
    owner = ("benchmark", benchmark.benchmark_id)
    assert await _drained(session) == ({owner}, {owner})


async def test_a_resumed_run_holds_its_scores_again(session, users, monkeypatch):
    """A resume asks nothing and makes the run going again: a score after it is held
    and asks nothing, so only the run's real end asks."""
    benchmark, tasks, run, _ = await _paused_run(session, running=False)
    owner = ("benchmark", benchmark.benchmark_id)
    started = _starts(monkeypatch)
    await _pause(session, run)
    # The pass the pause's commit started, which clears its mark.
    await rebuild_owner(worker_sessions(session), *owner)
    await resume_run_group(session, run.group_id, _submitter(run))
    assert started == [({owner}, {owner})]
    job, _ = await _trial(session, run, tasks[1], model=LATE, reward=0.25)
    await _slot(session, run, tasks[1], job)
    assert await _drained(session) == (set(), set())
    [board] = await _boards(session, benchmark)
    marks = await analyze_parts.marks_of(session, [board.board_id])
    assert [why for _, why in marks.values()] == ["score"]


async def test_pausing_a_run_with_nothing_open_asks_nothing(
    session, users, monkeypatch
):
    """A pause of a run that has ended asks nothing more: its end already asked."""
    benchmark, _, launch, going = await _going_run(session)
    going.status = RunStatus.SUCCEEDED
    owner = ("benchmark", benchmark.benchmark_id)
    assert await _drained(session) == ({owner}, {owner})
    started = _starts(monkeypatch)
    await _pause(session, launch)
    assert started == []


async def test_a_pause_then_a_cancel_lock_in_one_order_and_each_ask(
    session, users, monkeypatch
):
    """A pause and then a cancel each lock the group, then its jobs, before any board
    mark, the order a job's own drain keeps (its row, then the mark); each asks."""
    benchmark, _, run, _ = await _paused_run(session, running=False)
    started = _starts(monkeypatch)
    for request in (_pause, _cancel):
        with statement_log(session) as statements:
            await request(session, run)
        group = [
            i
            for i, s in enumerate(statements)
            if "FROM run_groups" in s and "FOR UPDATE" in s
        ]
        jobs = [i for i, s in enumerate(statements) if "FOR NO KEY UPDATE" in s]
        marks = [i for i, s in enumerate(statements) if "INTO analyze_board_parts" in s]
        assert group and jobs and marks
        assert group[0] < jobs[0] and jobs[-1] < marks[0]
    owner = ("benchmark", benchmark.benchmark_id)
    assert started == [({owner}, {owner})] * 2


async def _queued(session, owner, run, tasks):
    """Nothing scored or finished yet: one queued job."""
    await _job(session, run, tasks[-1], RunStatus.PENDING)


async def _retrying(session, owner, run, tasks):
    """A scored attempt failed retryably, and its queued replacement is the slot's
    current job, as the retry scheduler writes it."""
    failed, _ = await _trial(session, run, tasks[0], model=LATE, failed=True)
    await _slot(session, run, tasks[0], failed)
    _fail_retryably(failed)
    assert await _drained(session) == (set(), set())
    retry = await _trialless_job(session, tasks[0], RunStatus.PENDING)
    current = await session.scalar(
        sa.select(RunGroupAttemptCurrentExecution).where(
            RunGroupAttemptCurrentExecution.job_id == failed.job_id
        )
    )
    session.add(
        RunGroupAttemptExecution(
            slot_id=current.slot_id,
            group_id=run.group_id,
            task_id=tasks[0].task_id,
            attempt_number=1,
            job_id=retry.job_id,
            predecessor_attempt_number=0,
            predecessor_job_id=failed.job_id,
        )
    )
    await session.flush()
    current.attempt_number, current.job_id = 1, retry.job_id
    await session.flush()


async def _running(session, owner, run, tasks):
    """A queued job, and one whose trial landed while it still runs: results land
    before the status."""
    await _job(session, run, tasks[-1], RunStatus.PENDING)
    job, _ = await _trial(session, run, tasks[0], model=LATE, reward=0.5)
    job.status = RunStatus.RUNNING
    await _slot(session, run, tasks[0], job)
    assert await _drained(session) == (set(), set())


async def _ended(session, owner, run, tasks):
    """Every job finished: the run's end asked, and its pass built."""
    job, _ = await _trial(session, run, tasks[0], model=LATE, reward=0.5)
    await _slot(session, run, tasks[0], job)
    assert await _drained(session) == ({owner}, {owner})


async def _paused_before(session, owner, run, tasks):
    """Paused once over a held score, built, and resumed with nothing scored since."""
    await _retrying(session, owner, run, tasks)
    await _pause(session, run)
    await rebuild_owner(worker_sessions(session), *owner)
    await resume_run_group(session, run.group_id, _submitter(run))


@pytest.mark.parametrize(
    ("state", "mark", "asked"),
    [
        (_queued, None, True),
        (_retrying, analyze_parts.DATA, True),
        (_running, analyze_parts.SCORE, False),
        (_ended, None, False),
        (_paused_before, None, True),
    ],
    ids=[
        "no finished job",
        "queued retries only",
        "a scored running job and a queued one",
        "every job finished",
        "nothing new since the last pause",
    ],
)
async def test_a_pause_builds_only_what_its_run_held(
    session, users, monkeypatch, state, mark, asked
):
    """Once no launched job runs, a pause marks data only the boards and setups a score
    mark holds, asked at once; it asks its listing with them, or alone after its gap."""
    _, benchmark, tasks, _ = await _listed(session)
    owner = ("benchmark", benchmark.benchmark_id)
    listing = (analyze_rebuild.LISTING, benchmark.benchmark_id)
    await rebuild_owner(worker_sessions(session), *owner)
    run = await _launch(session, benchmark, tasks, tasks)
    await state(session, owner, run, tasks)
    # The launch's asks went with its own request's commit; only the pause's remain.
    assert await _drained(session) == (set(), set())
    started = _starts(monkeypatch)
    await _pause(session, run)
    boards = [board.board_id for board in await _boards(session, benchmark)]
    marks = await analyze_parts.marks_of(session, boards)
    built = [mark] * len(boards) if mark else []
    assert [why for _, why in marks.values()] == built
    held = mark == analyze_parts.DATA
    assert (owner in await marked_model_group_owners(session)) is held
    ask = ({owner, listing}, {owner, listing}) if held else ({listing}, set())
    assert started == ([ask] if asked else [])


async def test_a_pause_after_a_resume_builds_only_what_was_scored_since(
    session, users, monkeypatch
):
    """A pause with nothing scored since the last one asks nothing; after one new score
    it marks only the boards that score holds, of every board the run reaches."""
    benchmark, tasks, _ = await _scored(session, THREE)
    elsewhere, others = await _benchmark(session, 2)
    # An earlier run builds the other benchmark's board, whose first build is whole.
    earlier = await _launch(session, elsewhere, others, others)
    for task in others:
        done, _ = await _trial(session, earlier, task, model="model-x")
        await _slot(session, earlier, task, done)
    await session.flush()
    await drain_score_queue(session)
    run = await _launch(session, elsewhere, [tasks[0], *others], [tasks[0], *others])
    scored, _ = await _trial(session, run, tasks[0], model=LATE, reward=0.5)
    await _slot(session, run, tasks[0], scored)
    await _job(session, run, others[1], RunStatus.PENDING)
    assert await _drained(session) == (set(), set())
    await _pause(session, run)
    for owner in {("benchmark", b.benchmark_id) for b in (benchmark, elsewhere)}:
        await rebuild_owner(worker_sessions(session), *owner)
    started = _starts(monkeypatch)
    await resume_run_group(session, run.group_id, _submitter(run))
    await _pause(session, run)
    assert started == []
    await resume_run_group(session, run.group_id, _submitter(run))
    late, _ = await _trial(session, run, others[0], model=LATE, reward=0.25)
    await _slot(session, run, others[0], late)
    assert await _drained(session) == (set(), set())
    await _pause(session, run)
    other = ("benchmark", elsewhere.benchmark_id)
    assert started == [({other}, {other})]
    here = [board.board_id for board in await _boards(session, benchmark)]
    there = [board.board_id for board in await _boards(session, elsewhere)]
    assert not await analyze_parts.marks_of(session, here)
    marks = await analyze_parts.marks_of(session, there)
    assert {why for _, why in marks.values()} == {analyze_parts.DATA}


async def test_a_paused_run_holds_no_statistics(session, users):
    """A score mark that outlived its run builds the statistics whole though a run that
    shares its family is paused, its own ask lost: a pause sets no end to wait for."""
    benchmark, tasks, _, going = await _going_run(session)
    other = await _launch(session, benchmark, tasks, tasks)
    await _job(session, other, tasks[2], RunStatus.PENDING)
    job, _ = await _trial(session, other, tasks[1], model="model-z", reward=0.25)
    await _slot(session, other, tasks[1], job)
    assert await _drained(session, rebuild=False) == (set(), set())
    [held] = await _boards(session, benchmark)
    # Both runs change with no drain: a pause whose ask was lost, and a run's end.
    other.paused_at = FINISHED
    going.status = RunStatus.SUCCEEDED
    await session.flush()
    with statement_log(session) as statements:
        await rebuild_all_marked(worker_sessions(session))
    assert [s for s in statements if any(mark in s for mark in STATISTICS)]
    [whole] = await _boards(session, benchmark)
    assert whole.computed_at > held.computed_at


async def test_cancelling_group_after_group_locks_every_job_before_a_mark(
    session, users, monkeypatch
):
    """Cancelling group after group (a campaign's end) locks every job before it marks a
    board, the order a job's own drain takes, so the two cannot deadlock."""
    benchmark, tasks, launch, _ = await _going_run(session, retrying=True)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    other = await _launch(session, benchmark, tasks, tasks)
    going, _ = await _trial(session, other, tasks[2], model="model-z")
    going.status = RunStatus.RUNNING
    await _slot(session, other, tasks[2], going)
    assert await _drained(session) == (set(), set())
    started = _starts(monkeypatch)
    with statement_log(session) as statements:
        for group in (launch, other):
            await request_group_cancel(session, group)
        await session.commit()
    locks = [i for i, s in enumerate(statements) if "FOR NO KEY UPDATE" in s]
    marks = [i for i, s in enumerate(statements) if "INTO analyze_board_parts" in s]
    assert len(locks) == 2 and marks and locks[-1] < marks[0]
    owner = ("benchmark", benchmark.benchmark_id)
    assert started == [({owner}, {owner})]


async def test_a_rolled_back_cancel_leaves_no_run_to_ask_for(session, users):
    """A cancel that rolls back settled no job, so the session's next commit takes no
    run-end lock for the jobs it recorded."""
    _, _, launch, _ = await _going_run(session, retrying=True)
    await session.commit()
    await request_group_cancel(session, launch)
    await session.rollback()
    await session.execute(sa.select(1))
    with statement_log(session) as statements:
        await session.commit()
    assert not [s for s in statements if "pg_advisory_xact_lock" in s]


async def test_a_savepoint_rolled_back_in_a_cancel_keeps_its_ask(
    session, users, monkeypatch
):
    """A savepoint that rolls back inside a cancel's transaction undoes only its own
    writes, so the cancel's commit still asks for the run it ended."""
    benchmark, tasks, launch, _ = await _going_run(session, retrying=True)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    assert await _drained(session) == (set(), set())
    started = _starts(monkeypatch)
    await request_group_cancel(session, launch)
    savepoint = await session.begin_nested()
    await savepoint.rollback()
    await session.commit()
    owner = ("benchmark", benchmark.benchmark_id)
    assert started == [({owner}, {owner})]


async def test_a_pause_that_rolls_back_builds_nothing_at_the_next_commit(
    session, users, monkeypatch
):
    """A pause whose commit fails paused nothing, so the session's next commit builds
    nothing for its run, and the run's score mark stays held."""
    benchmark, _, run, _ = await _paused_run(session, running=False)
    [board] = await _boards(session, benchmark)
    group_id, board_id, submitter = run.group_id, board.board_id, _submitter(run)
    await session.commit()
    started = _starts(monkeypatch)

    def fail(sync_session):
        """Fail the score projection, which runs before the pause's run is asked for."""
        raise RuntimeError("projection failed")

    with monkeypatch.context() as patch:
        patch.setattr(score_projection, "project_on_commit", fail)
        with pytest.raises(RuntimeError, match="projection failed"):
            await pause_run_group(session, group_id, submitter)
    await session.rollback()
    await session.commit()
    assert started == []
    marks = await analyze_parts.marks_of(session, [board_id])
    assert [why for _, why in marks.values()] == [analyze_parts.SCORE]


async def test_a_run_sharing_one_family_holds_the_board_until_that_run_ends(
    session, users
):
    """A run on another benchmark that scored one of the board's families holds it while
    its only job still going is on a task the board lacks; that run's end builds it."""
    benchmark, tasks, _ = await _scored(session, THREE)
    elsewhere, [off_board] = await _benchmark(session, 1)
    # An earlier run builds the other benchmark's board, whose first build is whole.
    earlier = await _launch(session, elsewhere, [off_board], [off_board])
    done, _ = await _trial(session, earlier, off_board, model="model-x")
    await _slot(session, earlier, off_board, done)
    await session.flush()
    await drain_score_queue(session)
    [before] = await _boards(session, benchmark)
    run = await _launch(
        session, elsewhere, [tasks[0], off_board], [tasks[0], off_board]
    )
    scored, _ = await _trial(session, run, tasks[0], model="model-h", reward=0.75)
    await _slot(session, run, tasks[0], scored)
    going, _ = await _trial(session, run, off_board, model="model-h")
    going.status = RunStatus.RUNNING
    await _slot(session, run, off_board, going)
    await session.flush()
    with statement_log(session) as statements:
        await drain_score_queue(session)
    assert not [s for s in statements if any(mark in s for mark in STATISTICS)]
    [held] = await _boards(session, benchmark)
    assert held.document == before.document
    marks = await analyze_parts.marks_of(session, [held.board_id])
    assert [why for _, why in marks.values()] == ["score"]
    going.status = RunStatus.SUCCEEDED
    await session.flush()
    await drain_score_queue(session)
    # Only a whole build clears the mark (a held pass keeps it); this private board
    # shows only its own runs, so that build may change no number and keep its time.
    assert not await analyze_parts.marks_of(session, [held.board_id])


async def test_one_of_two_overlapping_runs_ending_builds_the_statistics(session, users):
    """Each run's end asks for its build: while another owner's run goes on, the first
    run's end builds and clears the mark, and the other's next score asks nothing."""
    benchmark, tasks, launch, going = await _going_run(session)
    owner = ("benchmark", benchmark.benchmark_id)
    other = await _launch(session, benchmark, tasks, tasks)
    other.submitted_by = STRANGER
    theirs, _ = await _trial(session, other, tasks[1], model="model-h")
    theirs.status = RunStatus.RUNNING
    await _slot(session, other, tasks[1], theirs)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    assert await _drained(session) == (set(), set())
    [held] = await _boards(session, benchmark)
    assert await analyze_parts.marks_of(session, [held.board_id])
    # The first run ends and its end is drained, with their run still going.
    going.status = RunStatus.SUCCEEDED
    assert await _drained(session) == ({owner}, {owner})
    [built] = await _boards(session, benchmark)
    assert built.computed_at > held.computed_at
    assert not await analyze_parts.marks_of(session, [built.board_id])
    late, _ = await _trial(session, other, tasks[0], model="model-h", reward=0.75)
    await _slot(session, other, tasks[0], late)
    with statement_log(session) as statements:
        assert await _drained(session) == (set(), set())
    assert not [s for s in statements if any(mark in s for mark in STATISTICS)]
    [again] = await _boards(session, benchmark)
    assert again.document == built.document
    marks = await analyze_parts.marks_of(session, [again.board_id])
    assert [why for _, why in marks.values()] == ["score"]


async def test_a_placeholders_first_score_in_a_going_run_waits_for_the_runs_end(
    session, users
):
    """A board holding only its mark has no document to keep, yet its going run's score
    asks for nothing; the run's end asks once and builds it whole."""
    benchmark, tasks, launch, going = await _going_run(session)
    [board] = await _boards(session, benchmark)
    await session.execute(
        sa.delete(AnalyzeBoardPart).where(AnalyzeBoardPart.board_id == board.board_id)
    )
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    assert await _drained(session) == (set(), set())
    assert await analyze_parts.built_boards(session, [board.board_id]) == set()
    going.status = RunStatus.SUCCEEDED
    owner = ("benchmark", benchmark.benchmark_id)
    assert await _drained(session) == ({owner}, {owner})
    built = await analyze_parts.built_boards(session, [board.board_id])
    assert built == {board.board_id}


async def test_a_removal_or_a_task_change_in_a_going_run_asks_at_once(session, users):
    """A purge or a task's own change can hide what a board shows, so each asks at once
    though a run on the task is still going, and not as a run's end."""
    benchmark, tasks, launch, _ = await _going_run(session)
    owner = ("benchmark", benchmark.benchmark_id)
    failed, _ = await _trial(
        session, launch, tasks[1], model=LATE, reward=None, failed=True
    )
    await _slot(session, launch, tasks[1], failed)
    assert await _drained(session, rebuild=False) == (set(), set())
    failed.purged_at = FINISHED
    assert await _drained(session, rebuild=False) == ({owner}, set())
    task = tasks[0]
    session.add(ScoreRefreshQueue(task_org=task.org, task_name=task.name, xact_id=0))
    assert await _drained(session, rebuild=False) == ({owner}, set())


async def test_a_setup_a_going_run_scores_stays_clean_until_the_run_ends(
    session, users
):
    """A going run's score marks a model setup's board held and leaves the setup clean,
    so no start pass finds its owner; the run's end marks it dirty and asks once."""
    (
        benchmark,
        tasks,
        run,
        context,
    ) = await _error_on_a_version_only_the_other_group_sampled(session)
    owner = ("benchmark", benchmark.benchmark_id)
    going, _ = await _trial(session, run, tasks[1], model="model-g")
    going.status = RunStatus.RUNNING
    await _slot(session, run, tasks[1], going, target=1)
    later = FINISHED + timedelta(minutes=9)
    job, _ = await _trial(
        session, run, tasks[1], model="model-a", reward=0.5, finished_at=later
    )
    await _slot(session, run, tasks[1], job)
    assert await _drained(session, rebuild=False) == (set(), set())
    await session.refresh(context.row)
    assert not context.row.dirty
    assert owner not in await marked_model_group_owners(session)
    assert await analyze_rebuild.ask_owed_rebuilds(worker_sessions(session)) == 0
    going.status = RunStatus.SUCCEEDED
    assert await _drained(session, rebuild=False) == ({owner}, {owner})
    await session.refresh(context.row)
    assert context.row.dirty
    assert owner in await marked_model_group_owners(session)


async def test_a_held_score_landing_during_a_pass_asks_for_no_further_pass(
    session, users, monkeypatch
):
    """A pass over a going run's board sees that run's next score move the held mark;
    the mark owes nothing, so the pass does not ask to run again."""
    benchmark, tasks, launch, _ = await _going_run(session)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    assert await _drained(session, rebuild=False) == (set(), set())
    late, _ = await _trial(session, launch, tasks[1], model="model-h", reward=0.75)
    await _slot(session, launch, tasks[1], late, target=1)
    read, landed = analyze_stats.scored_changes, []

    async def scored_meanwhile(inner, boards):
        """The run's next job commits just after the pass has read its marks."""
        found = await read(inner, boards)
        if not landed:
            landed.append(late.job_id)
            assert await _drained(session, rebuild=False) == (set(), set())
        return found

    monkeypatch.setattr(analyze_stats, "scored_changes", scored_meanwhile)
    sessions = worker_sessions(session)
    rebuilt = await rebuild_owner(sessions, "benchmark", benchmark.benchmark_id)
    assert landed
    assert rebuilt == RebuildPass()


async def test_a_147_task_run_starts_one_pass(session, users, monkeypatch):
    """PR 01's 147-task board: each job of a run commits alone as it finishes, and only
    the commit that ends the run starts a pass; before, each scored job started one."""
    # Review (#2149, a smaller run covers this in less time) does not hold: the spec's
    # acceptance test 8 is this 147-task run on PR 01's fixture, and the three-job
    # contract is `test_a_going_runs_scores_ask_nothing_and_its_end_asks_once`.
    started: list[tuple[str, object, bool]] = []

    async def starter(kind, owner_id, run_finished) -> None:
        """Count the start instead of calling Temporal."""
        started.append((kind, owner_id, run_finished))

    monkeypatch.setattr(analyze_rebuild, "_starter", starter)
    # Autovacuum counts this test's uncommitted rows as none, and nested loops then
    # rescan whole tables per row (over 9 minutes); hash joins keep the test near 40 s.
    await session.execute(sa.select(sa.func.set_config("enable_nestloop", "off", True)))
    benchmark, tasks, _ = await seed_board_evidence(session, 3, 147)
    await rebuild_all_marked(worker_sessions(session))
    run = await _launch(session, benchmark, tasks, tasks)
    last = await _trialless_job(session, tasks[-1], RunStatus.RUNNING)
    ids = dict(group_id=run.group_id, task_id=tasks[-1].task_id)
    session.add(RunGroupJob(**ids, job_id=last.job_id))
    await _slot(session, run, tasks[-1], last)
    # Each commit starts what it asked for, as the commit hook does.
    for task in tasks[:-1]:
        job, _ = await _trial(session, run, task, model=LATE, reward=0.5)
        await _slot(session, run, task, job)
        start_rebuilds(*await _drained(session, rebuild=False))
    last.status = RunStatus.SUCCEEDED
    start_rebuilds(*await _drained(session, rebuild=False))
    await background.drain_beside()
    assert started == [("benchmark", benchmark.benchmark_id, True)]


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


async def test_a_going_runs_scores_reach_the_listing_at_its_end(session, users):
    """A listing refreshes after each pass a commit asks for, and a going run's scores
    ask none: its leaderboard row holds until the run's end moves it."""
    listing, benchmark, tasks, _ = await _listed(session)
    await _refresh(session, listing)
    run, jobs = await _second_run(session, benchmark, tasks)
    for task, (job, _) in zip(tasks, jobs, strict=True):
        await _slot(session, run, task, job)
    # Its trial lands while the job still runs: results land before the status.
    last = jobs[-1][0]
    last.status = RunStatus.RUNNING
    assert await _passes(session) == set()
    assert (await _parts(session, listing))["leaderboard"]["rows"][0]["rounds"] == 1
    last.status = RunStatus.SUCCEEDED
    assert await _passes(session) == {("benchmark", benchmark.benchmark_id)}
    assert (await _parts(session, listing))["leaderboard"]["rows"][0]["rounds"] == 2


async def _held_parts(session, listing):
    """The listing's analysis and measures parts after a pass over it."""
    await _refresh(session, listing)
    parts = await _parts(session, listing)
    return {part: parts[part] for part in (ANALYSIS, MEASURES)}


async def test_a_pause_refreshes_the_listings_held_parts_and_a_resume_holds_them(
    session, users, monkeypatch
):
    """A run going on a queued job holds the listing's analysis and measures parts, its
    pause refreshes them with the scores so far, and a resume holds them again."""
    listing, benchmark, tasks = await _labelled(session)
    before = await _held_parts(session, listing)
    run = await _group(session, benchmark, tasks[:2])
    done, _ = await _trial(session, run, tasks[0], model="model-g", reward=None)
    await _slot(session, run, tasks[0], done)
    going = await _job(session, run, tasks[1], RunStatus.PENDING)
    await _second_run(session, benchmark, tasks, by=STRANGER, reward=0.9)
    assert await _held_parts(session, listing) == before
    started = _starts(monkeypatch)
    await _pause(session, run)
    [(asked, _)] = started
    assert (analyze_rebuild.LISTING, benchmark.benchmark_id) in asked
    paused = await _held_parts(session, listing)
    assert all(paused[part] != before[part] for part in paused)
    await resume_run_group(session, run.group_id, _submitter(run))
    await _second_run(session, benchmark, tasks, by=STRANGER, reward=0.1, at=2)
    assert await _held_parts(session, listing) == paused
    # The run's end builds the parts, so the scores since the resume were held back.
    going.status = RunStatus.SUCCEEDED
    await session.flush()
    ended = await _held_parts(session, listing)
    assert all(ended[part] != paused[part] for part in ended)


async def test_a_score_mark_is_held_from_its_write(session, users):
    """A going run's score mark owes no pass from its write, with no pass between, and
    nor does the next score; recovery still finds it, and a data mark owes a pass."""
    benchmark, tasks, launch, _ = await _going_run(session)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    assert await _drained(session, rebuild=False) == (set(), set())
    [board] = await _boards(session, benchmark)
    owners = analyze_stats.marked_owners
    assert await owners(session, [board.board_id], owed=True) == set()
    assert len(await owners(session, [board.board_id])) == 1
    scored = [("org", "a", ["d1"])]
    await analyze_parts.mark_boards(
        session, [board.board_id], analyze_parts.SCORE, scored
    )
    assert await owners(session, [board.board_id], owed=True) == set()
    await analyze_parts.mark_boards(session, [board.board_id])
    assert len(await owners(session, [board.board_id], owed=True)) == 1


async def test_the_start_pass_leaves_a_going_runs_board_alone(
    session, users, monkeypatch
):
    """A going run's score owes nothing from its write, so a process's start pass starts
    nobody, with no pass between, until the run's end marks the board again."""
    asked: list[tuple[str, object]] = []

    async def starter(kind, owner_id, _run_finished) -> None:
        """Record the start instead of calling Temporal."""
        asked.append((kind, owner_id))

    monkeypatch.setattr(analyze_rebuild, "_starter", starter)
    benchmark, tasks, launch, going = await _going_run(session)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    assert await _drained(session, rebuild=False) == (set(), set())
    [board] = await _boards(session, benchmark)
    assert len(await analyze_stats.marked_owners(session, [board.board_id])) == 1
    assert await analyze_rebuild.ask_owed_rebuilds(worker_sessions(session)) == 0
    assert asked == []
    going.status = RunStatus.SUCCEEDED
    owner = ("benchmark", benchmark.benchmark_id)
    assert await _drained(session, rebuild=False) == ({owner}, {owner})
    assert await analyze_rebuild.ask_owed_rebuilds(worker_sessions(session)) == 1
    assert asked == [owner]


async def test_the_runs_last_job_builds_the_statistics_once(session, users):
    """The run's end marks the boards it touched, and their pass is a whole build: the
    pairs then count the task the going run added."""
    benchmark, tasks, launch, going = await _going_run(session)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    await session.flush()
    await drain_score_queue(session)
    [held] = await _boards(session, benchmark)
    going.status = RunStatus.SUCCEEDED
    await session.flush()
    await drain_score_queue(session)
    [whole] = await _boards(session, benchmark)
    key = _key(whole.document, LATE)

    def shared(document):
        """How many tasks the board pairs the third model's reward on, at most."""
        return max(
            (
                p["shared"]
                for p in document["pairs"]
                if p["key"] == "reward" and key in (p["a"], p["b"])
            ),
            default=0,
        )

    assert shared(held.document) == 1
    assert shared(whole.document) == 2
    assert whole.computed_at > held.computed_at
    assert not await analyze_parts.marks_of(session, [whole.board_id])


async def test_a_cancelled_last_job_ends_the_run_and_builds_the_statistics(
    session, users
):
    """A run whose last job is cancelled ends like any other: the held board is built
    and its mark cleared, so the notice cannot outlive the run."""
    benchmark, tasks, launch, going = await _going_run(session)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    await session.flush()
    await drain_score_queue(session)
    [held] = await _boards(session, benchmark)
    assert await analyze_parts.marks_of(session, [held.board_id])
    going.status = RunStatus.CANCELLED
    await session.flush()
    await drain_score_queue(session)
    [built] = await _boards(session, benchmark)
    assert built.computed_at > held.computed_at
    key = _key(built.document, LATE)
    [row] = [
        r
        for r in built.document["configs"]
        if (r["config"], r["key"]) == (key, "reward")
    ]
    assert row["n"] == 2
    assert not await analyze_parts.marks_of(session, [built.board_id])


async def test_a_runs_last_job_beside_the_tasks_own_change_ends_the_run(
    session, users, monkeypatch
):
    """A batch holding a task's own change and its run's last job marks the run's
    other families too, so boards without that task still compare again."""
    _, tasks, _, going = await _going_run(session)
    marked: list[set[tuple[str, str]]] = []
    original = analyze_stats.mark_family_boards

    async def spy(active, families, *args, **kwargs):
        """Record the families a drain marks, then mark them."""
        marked.append(set(families))
        return await original(active, families, *args, **kwargs)

    monkeypatch.setattr(analyze_stats, "mark_family_boards", spy)
    going.status = RunStatus.SUCCEEDED
    last = tasks[2]
    session.add(ScoreRefreshQueue(task_org=last.org, task_name=last.name, xact_id=0))
    await session.flush()
    await drain_score_queue(session, rebuild=False)

    assert (tasks[0].org, tasks[0].name) in set().union(*marked)


async def test_a_job_scored_while_a_whole_build_runs_is_held_too(
    session, users, monkeypatch
):
    """A whole build under a data mark clears it though a going run's job scored
    meanwhile; that job is left as a score mark, and the next pass builds nothing."""
    benchmark, tasks, launch, _ = await _going_run(session)
    [board] = await _boards(session, benchmark)
    await analyze_parts.mark_boards(session, [board.board_id])
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    await session.flush()
    read, landed = analyze_stats.scored_changes, []

    async def scored_meanwhile(inner, boards):
        """The job's commit lands just after the build has read its marks."""
        found = await read(inner, boards)
        if not landed:
            landed.append(job.job_id)
            await drain_score_queue(session, rebuild=False)
        return found

    monkeypatch.setattr(analyze_stats, "scored_changes", scored_meanwhile)
    await rebuild_all_marked(worker_sessions(session))
    marks = await analyze_parts.marks_of(session, [board.board_id])
    assert [why for _, why in marks.values()] == ["score"]
    [built] = await _boards(session, benchmark)
    with statement_log(session) as statements:
        await rebuild_all_marked(worker_sessions(session))
    assert not [s for s in statements if any(mark in s for mark in STATISTICS)]
    marks = await analyze_parts.marks_of(session, [board.board_id])
    assert [why for _, why in marks.values()] == ["score"]
    [held] = await _boards(session, benchmark)
    assert held.document == built.document


async def test_a_score_mark_that_outlived_its_run_builds_the_statistics(session, users):
    """A score mark whose run has since ended, with no data mark set for it, is not
    held: the next pass builds the statistics whole and clears the mark."""
    benchmark, tasks, launch, going = await _going_run(session)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    await session.flush()
    await drain_score_queue(session)
    [held] = await _boards(session, benchmark)
    marks = await analyze_parts.marks_of(session, [held.board_id])
    assert [why for _, why in marks.values()] == ["score"]
    # The run ends with no drain, so nothing replaces the score mark with a data mark.
    going.status = RunStatus.SUCCEEDED
    await session.flush()
    with statement_log(session) as statements:
        await rebuild_all_marked(worker_sessions(session))
    assert [s for s in statements if any(mark in s for mark in STATISTICS)]
    [whole] = await _boards(session, benchmark)
    assert whole.computed_at > held.computed_at
    # That pass's commit projected the run's end, which set the data mark a drain sets.
    await rebuild_all_marked(worker_sessions(session))
    assert not await analyze_parts.marks_of(session, [whole.board_id])


async def test_run_activity_reads_more_runs_than_one_statement_binds(session, users):
    """A common task family gathers more runs than asyncpg's 32767 binds, and the
    pass that asks whether one is going must not fail on their count."""
    from uuid import uuid4

    from ge_api.services.run_group_settlement import unsettled

    assert not await unsettled(session, [uuid4() for _ in range(40_000)])


async def test_run_activity_is_asked_in_one_statement(session, users):
    """The pass asks whether a run on these tasks is going at every score, so it must
    not first list every run that ever ran them and then ask about that list."""
    from ge_api.services.run_group_reruns import run_going_on
    from ge_api.services.run_visibility import counted_trials

    _, tasks, _, _ = await _going_run(session)
    family = {(tasks[0].org, tasks[0].name)}
    pool = counted_trials(None)
    with statement_log(session) as statements:
        assert await run_going_on(session, family, pool)
    assert len(statements) == 1
    assert not await run_going_on(session, {("no-org", "no-task")}, pool)
