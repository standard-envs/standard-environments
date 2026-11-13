"""A run marks only the shared boards that may count it (issue 1830): a mark and its
reason reach every reader, so another account's private run must mark none of them."""

import pytest
import sqlalchemy as sa
from test_analyze_board import _boards, _scored
from test_analyze_board_public import _board, _dataset, _group, _round
from test_custom_benchmark_rounds_api import STRANGER, _trial
from test_custom_benchmark_rounds_api import _group as _run_group
from test_dataset_reads_api import READER, _run, _score
from test_leaderboard_model_refresh import _current, _settings
from test_watched_groups import _slot

from ge_api.db.tables import JobSubmission, Task, Trial
from ge_api.services import analyze_parts
from ge_api.services.analyze_rebuild import rebuild_all_marked
from ge_api.services.watched_groups import ask_after_retry_decisions
from ge_api.testing import drain_score_queue, worker_sessions
from ge_core.models.task import TaskVisibility
from ge_core.ports.runner import RunStatus


async def _private(session, job: JobSubmission, trial: Trial) -> None:
    """Make a run owner-only, as a private skill overlay's run is recorded."""
    job.harbor_job_config = {"owner_only": True}
    trial.owner_only = True
    await session.flush()


async def _public(session, tasks) -> None:
    """Publish the benchmark's tasks, so any account may run them and read the runs."""
    await session.execute(
        sa.update(Task)
        .where(Task.task_id.in_([t.task_id for t in tasks]))
        .values(visibility=TaskVisibility.BENCHMARK)
    )


async def _marked(session, benchmark) -> dict:
    """The marks on a benchmark's stored boards, by board id."""
    boards = await _boards(session, benchmark)
    return await analyze_parts.marks_of(session, [b.board_id for b in boards])


@pytest.mark.parametrize(("owner_only", "marked"), [(True, False), (False, True)])
async def test_another_accounts_run_marks_a_benchmark_board_only_when_counted(
    session, users, owner_only, marked
):
    """The board is built as its owner, who cannot read another account's owner-only
    run; a public run on the same task still marks it."""
    benchmark, tasks, group = await _scored(session)
    await _public(session, tasks)
    await drain_score_queue(session)
    job, trial = await _trial(
        session, group, tasks[0], model="model-s", member=False, submitted_by=STRANGER
    )
    if owner_only:
        await _private(session, job, trial)
    await drain_score_queue(session, rebuild=False)
    assert bool(await _marked(session, benchmark)) is marked


async def test_another_accounts_private_run_holds_no_score_mark_and_ends_unseen(
    session, users
):
    """While its run is going a private job sets no score mark (PR 1828's notice), and
    the run's end sets no data mark either, on a board that cannot count it."""
    benchmark, tasks, _ = await _scored(session)
    await _public(session, tasks)
    await drain_score_queue(session)
    run = await _run_group(session, benchmark, tasks[:2], submitted_by=STRANGER)
    going, held = await _trial(session, run, tasks[0], submitted_by=STRANGER)
    going.status = RunStatus.RUNNING
    await _slot(session, run, tasks[0], going)
    ended, scored = await _trial(session, run, tasks[1], submitted_by=STRANGER)
    await _slot(session, run, tasks[1], ended)
    await _private(session, going, held)
    await _private(session, ended, scored)
    await drain_score_queue(session, rebuild=False)
    assert await _marked(session, benchmark) == {}
    going.status = RunStatus.SUCCEEDED
    await session.flush()
    await drain_score_queue(session, rebuild=False)
    assert await _marked(session, benchmark) == {}
    await ask_after_retry_decisions(session, [going.job_id])
    assert await _marked(session, benchmark) == {}


async def test_the_owners_own_run_still_marks_its_board_when_it_ends(session, users):
    """The run-end mark still reaches a board its builder may read: the owner's run."""
    benchmark, tasks, _ = await _scored(session)
    await drain_score_queue(session)
    run = await _run_group(session, benchmark, tasks[:1])
    job, _ = await _trial(session, run, tasks[0], model="model-o")
    await _slot(session, run, tasks[0], job)
    await drain_score_queue(session, rebuild=False)
    assert await _marked(session, benchmark)


@pytest.mark.parametrize(
    ("kind", "creator", "submitter", "owner_only", "marked"),
    [
        ("public", None, STRANGER, True, False),
        ("public", None, STRANGER, False, True),
        ("custom", READER, STRANGER, True, False),
        ("custom", READER, READER, True, True),
    ],
)
async def test_a_dataset_groups_board_is_marked_only_by_runs_it_may_count(
    session, users, kind, creator, submitter, owner_only, marked
):
    """A public group counts the community pool, a custom one its creator's view, so
    an owner-only run marks only its submitter's own custom group."""
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members, kind=kind, creator=creator)
    await _round(session, members)
    await drain_score_queue(session)
    stored = await _board(session, dataset, group)
    job = await _run(
        session, members[0], status=RunStatus.SUCCEEDED, submitted_by=submitter
    )
    trial = await _score(session, job, members[0], seed="late", config_version="1.0.0")
    if owner_only:
        await _private(session, job, trial)
    await drain_score_queue(session, rebuild=False)
    marks = await analyze_parts.marks_of(session, [stored.board_id])
    assert bool(marks) is marked


async def test_a_counted_trial_turning_owner_only_still_marks_its_board(session, users):
    """A board already storing the trial is marked when it leaves the builder's view,
    so its readers stop reading it on the next build."""
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members)
    (first, _), _ = await _round(session, members)
    await drain_score_queue(session)
    stored = await _board(session, dataset, group)
    await session.execute(
        sa.update(Trial).where(Trial.trial_id == first).values(owner_only=True)
    )
    await drain_score_queue(session, rebuild=False)
    assert await analyze_parts.marks_of(session, [stored.board_id])


async def test_another_accounts_private_run_leaves_a_model_setup_clean(session, users):
    """A benchmark setup is built as the owner, so another account's owner-only run
    neither dirties nor marks it."""
    benchmark, tasks, group = await _scored(session)
    await _public(session, tasks)
    settings, _ = await _settings(session, benchmark, tasks)
    await drain_score_queue(session)
    await rebuild_all_marked(worker_sessions(session))
    assert not (await _current(session, settings)).dirty
    job, trial = await _trial(
        session, group, tasks[0], member=False, submitted_by=STRANGER
    )
    await _private(session, job, trial)
    await drain_score_queue(session, rebuild=False)
    assert not (await _current(session, settings)).dirty
