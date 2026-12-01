"""A run marks only the shared boards that may count it (issue 1830): a mark and its
reason reach every reader, so another account's private run must mark none of them."""

from decimal import Decimal
from uuid import uuid4

import pytest
import sqlalchemy as sa
from analyze_board_support import _boards, _scored
from analyze_hold_during_run_support import LATE, _going_run
from custom_benchmark_rounds_api_support import ADMIN, STRANGER, _benchmark, _trial
from custom_benchmark_rounds_api_support import _group as _run_group
from dataset_reads_api_support import CURATOR, READER, _run, _score
from fork_run_returns_support import _fork
from test_analyze_board_public import _board, _dataset, _group, _round
from test_custom_benchmark_leaderboard import _launch
from test_leaderboard_model_lifetime import _setup
from test_leaderboard_model_refresh import _current, _settings
from test_run_ends import _slot

from ge_api.db.tables import (
    AnalyzeDatasetJudgeStats,
    AnalyzeDatasetStats,
    JobSubmission,
    LeaderboardModelSettings,
    RunGroup,
    RunGroupJob,
    RunGroupTask,
    ScoreRefreshQueue,
    Task,
    Trial,
)
from ge_api.services import analyze_parts
from ge_api.services.analyze_rebuild import rebuild_all_marked
from ge_api.services.analyze_stats import mark_family_boards
from ge_api.services.run_ends import ask_after_retry_decisions
from ge_api.services.score_projection import QUEUE_COLUMNS, drain
from ge_api.testing import as_user, drain_score_queue, stored_setup, worker_sessions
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


@pytest.mark.parametrize("owner_only", [True, False])
async def test_a_datasets_judge_pairing_is_marked_only_by_runs_the_pool_reads(
    session, users, owner_only
):
    """The judge pairing pairs public groups' boards, so it counts the community pool:
    another account's owner-only run leaves it clean, a public one marks it."""
    dataset, members, _ = await _dataset(session)
    await _group(session, dataset, members)
    await _round(session, members)
    await drain_score_queue(session)
    # A pairing that found graders, as `_store_judge` keeps it; this round has none.
    judge = AnalyzeDatasetJudgeStats(dataset_id=dataset, trial_ids=[], run_group_ids=[])
    session.add(judge)
    await session.flush()
    await session.refresh(judge)
    job = await _run(
        session, members[0], status=RunStatus.SUCCEEDED, submitted_by=STRANGER
    )
    trial = await _score(session, job, members[0], seed="late", config_version="1.0.0")
    if owner_only:
        await _private(session, job, trial)
    await drain_score_queue(session, rebuild=False)
    paired = await analyze_parts.marks_of(session, [judge.board_id])
    assert bool(paired) is not owner_only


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


async def test_a_private_retry_marks_the_board_storing_its_lineage(session, users):
    """A retry's projection rewrites its whole lineage, so a board storing the first
    attempt is marked even when the retry is one its builder may not read."""
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members)
    (_, first), _ = await _round(session, members)
    await drain_score_queue(session)
    stored = await _board(session, dataset, group)
    retry = await _run(
        session, members[0], status=RunStatus.SUCCEEDED, submitted_by=STRANGER
    )
    retry.retry_of_job_id = first
    trial = await _score(
        session, retry, members[0], seed="retry", config_version="1.0.0"
    )
    await _private(session, retry, trial)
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


async def _two_benchmarks(session):
    """The scored benchmark and a second one over one more task, all of them public."""
    benchmark, tasks, _ = await _scored(session)
    other, extra = await _benchmark(session, 1)
    await _public(session, [*tasks, *extra])
    await drain_score_queue(session)
    return benchmark, tasks, other, extra[0]


async def test_runs_ending_together_mark_only_boards_holding_a_counted_trial(
    session, users
):
    """One call names every job of the runs that ended: a board holding only the task
    of the private run stays clean although the public run's job is in the call."""
    benchmark, tasks, other, extra = await _two_benchmarks(session)
    seen = await _run_group(session, other, [extra], submitted_by=STRANGER)
    public, _ = await _trial(session, seen, extra, submitted_by=STRANGER)
    unseen = await _run_group(session, benchmark, tasks[:1], submitted_by=STRANGER)
    hidden, trial = await _trial(session, unseen, tasks[0], submitted_by=STRANGER)
    await _private(session, hidden, trial)
    families = {(extra.org, extra.name), (tasks[0].org, tasks[0].name)}
    await mark_family_boards(session, families, jobs=[public.job_id, hidden.job_id])
    assert await _marked(session, benchmark) == {}


async def test_a_private_run_ending_on_a_retry_decision_marks_no_board(session, users):
    """A run that ends on a retry decision marks its boards there, by the same rule."""
    benchmark, tasks, _ = await _scored(session)
    await _public(session, tasks)
    await drain_score_queue(session)
    run = await _run_group(session, benchmark, tasks[:1], submitted_by=STRANGER)
    job, trial = await _trial(session, run, tasks[0], submitted_by=STRANGER)
    await _slot(session, run, tasks[0], job)
    await _private(session, job, trial)
    await ask_after_retry_decisions(session, [job.job_id])
    assert await _marked(session, benchmark) == {}


async def test_a_task_change_beside_a_private_runs_end_marks_only_that_task(
    session, users
):
    """A family-wide row marks its own task's boards, and the run its job closes still
    marks only the boards that may count that run."""
    benchmark, tasks, other, extra = await _two_benchmarks(session)
    run = await _run_group(session, other, [tasks[0], extra], submitted_by=STRANGER)
    for task in (tasks[0], extra):
        job, trial = await _trial(session, run, task, submitted_by=STRANGER)
        await _slot(session, run, task, job)
        await _private(session, job, trial)
    session.add(ScoreRefreshQueue(task_org=extra.org, task_name=extra.name, xact_id=0))
    await session.flush()
    rows = await session.execute(
        sa.select(*QUEUE_COLUMNS).where(
            ScoreRefreshQueue.task_org == extra.org,
            ScoreRefreshQueue.task_name == extra.name,
        )
    )
    await drain(session, rows.all())
    assert await _marked(session, benchmark) == {}


@pytest.mark.parametrize(
    ("kind", "creator", "submitter", "owner_only", "dirty"),
    [
        ("custom", READER, STRANGER, True, False),
        ("custom", READER, READER, True, True),
        ("public", ADMIN, STRANGER, True, False),
        ("public", ADMIN, STRANGER, False, True),
    ],
)
async def test_a_dataset_setup_is_marked_only_by_runs_its_builder_counts(
    session, users, kind, creator, submitter, owner_only, dirty
):
    """A personal setup is built as its creator and a public one from the community
    pool, so each is marked only by a run that builder reads."""
    dataset, members, _ = await _dataset(session)
    await drain_score_queue(session)
    # The setup saves the run's task with its family, as a save stores it.
    saved = {str(members[0].task_id): [members[0].org, members[0].name]}
    settings = LeaderboardModelSettings(
        dataset_id=dataset,
        kind=kind,
        created_by=creator,
        definition={"task_ids": list(saved), "task_families": saved},
        dirty=False,
    )
    session.add(settings)
    await session.flush()
    job = await _run(
        session, members[0], status=RunStatus.SUCCEEDED, submitted_by=submitter
    )
    trial = await _score(session, job, members[0], seed="late", config_version="1.0.0")
    if owner_only:
        await _private(session, job, trial)
    await drain_score_queue(session, rebuild=False)
    assert (await _current(session, settings)).dirty is dirty


async def test_a_private_run_going_holds_no_board_once_its_scoring_run_ended(
    session, users
):
    """A hold waits only for runs the board counts: once the scoring run ended with no
    drain, another account's private run still going leaves the pass to build whole."""
    benchmark, tasks, launch, going = await _going_run(session)
    other = await _launch(session, benchmark, tasks, tasks)
    other.submitted_by = STRANGER
    theirs, hidden = await _trial(
        session, other, tasks[1], model="model-h", submitted_by=STRANGER
    )
    theirs.status = RunStatus.RUNNING
    await _slot(session, other, tasks[1], theirs)
    await _private(session, theirs, hidden)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    await session.flush()
    await drain_score_queue(session, rebuild=False)
    [before] = await _boards(session, benchmark)
    going.status = RunStatus.SUCCEEDED
    await session.flush()
    await rebuild_all_marked(worker_sessions(session))
    [after] = await _boards(session, benchmark)
    assert after.computed_at > before.computed_at
    # The ended run's own data mark may follow the build; a second pass clears it.
    await rebuild_all_marked(worker_sessions(session))
    assert not await analyze_parts.marks_of(session, [after.board_id])


async def test_a_mixed_run_end_marks_only_boards_comparing_a_counted_trial(
    session, users
):
    """One call ends a public run on the second task and another account's private run
    on the first: a group or setup comparing only the first stays clean."""
    dataset, members, _ = await _dataset(session)
    first = await _group(session, dataset, members[:1])
    second = await _group(session, dataset, members[1:])
    await _round(session, members)
    await drain_score_queue(session)
    alone = {str(members[0].task_id): [members[0].org, members[0].name]}
    setup = LeaderboardModelSettings(
        dataset_id=dataset,
        kind="public",
        created_by=ADMIN,
        definition={"task_ids": list(alone), "task_families": alone},
        dirty=False,
    )
    session.add(setup)
    await session.flush()
    seen = await _run(
        session, members[1], status=RunStatus.SUCCEEDED, submitted_by=STRANGER
    )
    await _score(session, seen, members[1], seed="seen", config_version="1.0.0")
    hidden = await _run(
        session, members[0], status=RunStatus.SUCCEEDED, submitted_by=STRANGER
    )
    trial = await _score(session, hidden, members[0], seed="h", config_version="1.0.0")
    await _private(session, hidden, trial)
    families = {(task.org, task.name) for task in members}
    await mark_family_boards(session, families, jobs=[seen.job_id, hidden.job_id])
    boards = [await _board(session, dataset, group) for group in (first, second)]
    marks = await analyze_parts.marks_of(session, [b.board_id for b in boards])
    assert set(marks) == {boards[1].board_id}
    assert not (await _current(session, setup)).dirty


async def test_an_uncounted_page_sample_turning_owner_only_still_marks_its_board(
    session, users
):
    """A sample the page shows but the board does not count sits only in its
    `page_trial_ids`; when it leaves the builder's view the board is still marked."""
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members)
    (first, _), _ = await _round(session, members)
    await drain_score_queue(session)
    stored = await _board(session, dataset, group)
    assert first in stored.page_trial_ids
    # The page keeps it as an uncounted sample: on the page, not among the counted.
    await session.execute(
        sa.update(AnalyzeDatasetStats)
        .where(AnalyzeDatasetStats.board_id == stored.board_id)
        .values(trial_ids=sa.func.array_remove(AnalyzeDatasetStats.trial_ids, first))
    )
    await session.execute(
        sa.update(Trial).where(Trial.trial_id == first).values(owner_only=True)
    )
    await drain_score_queue(session, rebuild=False)
    assert await analyze_parts.marks_of(session, [stored.board_id])


async def test_a_later_score_on_a_returned_fork_marks_the_parents_group_board(
    client, session, users
):
    """A returned fork's trial is filed under the fork's family, but the parent's group
    counts it, so a score landing after the return marks that group's board."""
    dataset, members, _ = await _dataset(session, tasks=1)
    group = await _group(session, dataset, members)
    await _round(session, members, rewards=(1.0,))
    fork = await _fork(session, members[0])
    returned = await client.post(
        f"/forks/{fork.task_id}/return-runs", headers=as_user(CURATOR)
    )
    assert returned.status_code == 200, returned.text
    await drain_score_queue(session)
    stored = await _board(session, dataset, group)
    assert not await analyze_parts.marks_of(session, [stored.board_id])
    job = await _run(session, fork, status=RunStatus.SUCCEEDED)
    await _score(session, job, fork, seed="after-return", config_version="1.0.0")
    await drain_score_queue(session, rebuild=False)
    assert await analyze_parts.marks_of(session, [stored.board_id])


async def test_a_run_ending_on_a_private_job_still_marks_for_its_earlier_public_one(
    session, users
):
    """The run-end mark is asked over every job of the run: an earlier public job on
    the board's task marks it although the job that closes the run is private."""
    benchmark, tasks, _ = await _scored(session)
    await _public(session, tasks)
    await drain_score_queue(session)
    run = await _run_group(session, benchmark, tasks[:2], submitted_by=STRANGER)
    seen, _ = await _trial(session, run, tasks[0], submitted_by=STRANGER)
    await _slot(session, run, tasks[0], seen)
    last, hidden = await _trial(session, run, tasks[1], submitted_by=STRANGER)
    last.status = RunStatus.RUNNING
    await _slot(session, run, tasks[1], last)
    await _private(session, last, hidden)
    await drain_score_queue(session, rebuild=False)
    # The public job's own score mark, cleared as a build would clear it.
    for board_id, (seen_digest, _) in (await _marked(session, benchmark)).items():
        await analyze_parts.clear_mark(session, board_id, seen_digest)
    assert await _marked(session, benchmark) == {}
    last.status = RunStatus.SUCCEEDED
    await session.flush()
    await drain_score_queue(session, rebuild=False)
    assert await _marked(session, benchmark)


async def test_a_run_ending_on_a_private_jobs_retry_decision_marks_for_its_public_one(
    session, users
):
    """The retry-decision run end is asked over every job of the run too: an earlier
    public job marks the board although the decided job is private."""
    benchmark, tasks, _ = await _scored(session)
    await _public(session, tasks)
    await drain_score_queue(session)
    run = await _run_group(session, benchmark, tasks[:2], submitted_by=STRANGER)
    seen, _ = await _trial(session, run, tasks[0], submitted_by=STRANGER)
    await _slot(session, run, tasks[0], seen)
    last, hidden = await _trial(session, run, tasks[1], submitted_by=STRANGER)
    await _slot(session, run, tasks[1], last)
    await _private(session, last, hidden)
    await drain_score_queue(session, rebuild=False)
    # The jobs' own marks, cleared as a build would clear them.
    for board_id, (seen_digest, _) in (await _marked(session, benchmark)).items():
        await analyze_parts.clear_mark(session, board_id, seen_digest)
    assert await _marked(session, benchmark) == {}
    await ask_after_retry_decisions(session, [last.job_id])
    assert await _marked(session, benchmark)


async def test_the_owners_private_run_dirties_its_benchmark_setup(session, users):
    """A benchmark setup is built as the owner, so the owner's own run marks it, even
    an owner-only one that no other account may read."""
    benchmark, tasks, _ = await _scored(session)
    settings, _ = await _settings(session, benchmark, tasks)
    await drain_score_queue(session)
    await rebuild_all_marked(worker_sessions(session))
    assert not (await _current(session, settings)).dirty
    run = await _run_group(session, benchmark, tasks[:1])
    job, trial = await _trial(session, run, tasks[0], model="model-o")
    await _slot(session, run, tasks[0], job)
    await _private(session, job, trial)
    await drain_score_queue(session, rebuild=False)
    assert (await _current(session, settings)).dirty


async def _private_dataset_run(session, dataset, task):
    """Another account's owner-only run on *dataset*, its one job on *task* still
    going, with the trial it has landed so far."""
    digest = "sha256:" + "f" * 64
    run = RunGroup(
        dataset_id=dataset,
        dataset_manifest_digest=digest,
        submitted_by=STRANGER,
        idempotency_key=uuid4().hex,
        request_digest=digest,
        task_set_digest=digest,
        n_attempts=1,
        selected_task_count=1,
        target_count=1,
        retry_max_retries=0,
        retry_spend_ceiling_usd=Decimal(0),
        planned_trial_count=1,
        environment="docker",
        owner_only=True,
    )
    session.add(run)
    await session.flush()
    session.add(
        RunGroupTask(
            group_id=run.group_id,
            ordinal=0,
            task_id=task.task_id,
            task_digest=task.digest,
            archive_digest=task.archive_digest,
        )
    )
    job = await _run(session, task, status=RunStatus.RUNNING, submitted_by=STRANGER)
    session.add(
        RunGroupJob(group_id=run.group_id, task_id=task.task_id, job_id=job.job_id)
    )
    trial = await _score(session, job, task, seed="hidden", config_version="1.0.0")
    await _private(session, job, trial)
    await _slot(session, run, task, job)


@pytest.mark.parametrize(("kind", "creator"), [("public", None), ("custom", READER)])
async def test_a_private_run_going_holds_no_dataset_group_board(
    session, users, kind, creator
):
    """A dataset group's statistics wait only for runs its builder counts: another
    account's private run still going leaves a counted score to build whole."""
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members, kind=kind, creator=creator)
    await _round(session, members)
    await drain_score_queue(session)
    await _private_dataset_run(session, dataset, members[0])
    await drain_score_queue(session)
    board = (await _board(session, dataset, group)).board_id
    # A counted score on the private run's task, as the drain marks a dataset board.
    task = members[0]
    scored = [(task.org, task.name, [task.digest])]
    await analyze_parts.mark_boards(session, [board], analyze_parts.SCORE, scored)
    await session.flush()
    await rebuild_all_marked(worker_sessions(session))
    # A held board keeps its score mark; one built whole clears it.
    assert not await analyze_parts.marks_of(session, [board])


async def test_a_stored_trial_turning_owner_only_marks_its_dataset_setup(
    session, users
):
    """A public setup storing a trial its pool can no longer count is marked, and its
    next build leaves the trial out."""
    _, context = await _setup(session, "public", evidence=True)
    stored = await stored_setup(session, context.row)
    # Both of its model groups store the round's one trial.
    [first] = set(stored.trial_ids)
    await session.execute(
        sa.update(Trial).where(Trial.trial_id == first).values(owner_only=True)
    )
    await drain_score_queue(session, rebuild=False)
    assert (await _current(session, context.row)).dirty
    await rebuild_all_marked(worker_sessions(session))
    assert first not in (await stored_setup(session, context.row)).trial_ids
