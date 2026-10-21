"""Stored outcomes match the live eligibility rules, keep every grade, and recover
from projector failures."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_custom_benchmark_rounds_api import _benchmark, _group, _trial

from ge_api.db.tables import (
    Job,
    JobOutcome,
    JobSubmission,
    ScoreRefreshQueue,
    ScoreRefreshState,
    Trial,
    TrialGrade,
    TrialOutcome,
    TrialReward,
)
from ge_api.services import score_projection
from ge_api.services.retained_metrics import (
    RETAINED_METRIC_FIELDS,
    RETAINED_METRIC_LABELS,
    retained_metric_columns,
)
from ge_api.services.score_projection import (
    MAX_ATTEMPTS,
    project_family,
    project_once,
    projection_differences,
)
from ge_core.harbor.attempt_outcome import NO_ANSWER, SCORE_REASON_KEY
from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY
from ge_core.models.trial import CostMeasurementSource, RewardStatus
from ge_core.ports.runner import RunStatus


def _sessions(session):
    """Worker sessions that share the test's rolled-back connection."""
    return async_sessionmaker(
        bind=session.bind,
        expire_on_commit=False,
        autoflush=False,
        join_transaction_mode="create_savepoint",
    )


async def _family(session):
    """One benchmark task and a launch group for it."""
    benchmark, tasks = await _benchmark(session, 1)
    return benchmark, tasks[0], await _group(session, benchmark, tasks)


async def _outcome(session, trial) -> TrialOutcome:
    """The stored outcome row of `trial`."""
    return await session.scalar(
        sa.select(TrialOutcome)
        .where(TrialOutcome.trial_id == trial.trial_id)
        .execution_options(populate_existing=True)
    )


async def _regrade(session, group, task, original, *, reward, status, at):
    """A grader rerun of `original`, as `ensure_regrade_job` records one."""
    job, trial = await _trial(session, group, task, reward=None, member=False)
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job.job_id)
        .values(retry_of_trial_id=original.trial_id, submitted_at=at, status=status)
    )
    session.add(
        TrialReward(
            trial_id=trial.trial_id,
            dimension="reward",
            value=reward,
            status=RewardStatus.SCORED if reward is not None else RewardStatus.ERRORED,
            # Ingest's shape for a grader that gave up: message, kind and attempts.
            **(
                {}
                if reward is not None
                else {"error": "judge timed out", "kind": "aggregate", "attempts": 3}
            ),
        )
    )
    await session.flush()
    return job, trial


async def test_succeeded_graded_job_is_stored_eligible_with_both_rewards(
    session, users
):
    """A complete run counts, and its job row carries the run list's best reward."""
    _benchmark_row, task, group = await _family(session)
    job, trial = await _trial(session, group, task, reward=0.25)
    session.add(
        TrialReward(
            trial_id=trial.trial_id, dimension="style", value=0.9, status="scored"
        )
    )
    await session.flush()
    await project_family(session, task.org, task.name)
    outcome = await _outcome(session, trial)
    assert outcome.eligible and outcome.authoritative
    assert outcome.outcome_class == "scored"
    assert (outcome.score_reward, outcome.display_reward) == (0.25, 0.25)
    assert outcome.root_trial_id == trial.trial_id
    assert outcome.order_started_at is not None
    stored_job = await session.get(JobOutcome, (job.job_id, task.org, task.name))
    assert stored_job.eligible and stored_job.best_display_reward == 0.25
    assert (stored_job.trial_count, stored_job.graded_count) == (1, 1)


async def test_running_job_and_short_inventory_are_not_eligible(session, users):
    """A job counts only once acknowledged and only with every trial persisted."""
    _benchmark_row, task, group = await _family(session)
    running, running_trial = await _trial(session, group, task, reward=1.0)
    short, short_trial = await _trial(session, group, task, reward=1.0)
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == running.job_id)
        .values(status=RunStatus.RUNNING)
    )
    await session.execute(
        sa.update(Job).where(Job.job_id == short.job_id).values(n_total_trials=2)
    )
    await project_family(session, task.org, task.name)
    for trial, job in ((running_trial, running), (short_trial, short)):
        assert not (await _outcome(session, trial)).eligible
        assert not (
            await session.get(JobOutcome, (job.job_id, task.org, task.name))
        ).eligible


async def test_errored_grade_is_void_and_no_answer_is_flagged(session, users):
    """An errored dimension voids the trial; a no-answer is scored but not counted."""
    _benchmark_row, task, group = await _family(session)
    _errored_job, errored = await _trial(session, group, task, reward=0.5)
    session.add(
        TrialReward(
            trial_id=errored.trial_id,
            dimension="style",
            value=None,
            status=RewardStatus.ERRORED,
            error="judge timed out",
            kind="aggregate",
            attempts=3,
        )
    )
    _blank_job, blank = await _trial(session, group, task, reward=0.0)
    blank.harbor_payload = {**blank.harbor_payload, SCORE_REASON_KEY: NO_ANSWER}
    await session.flush()
    await project_family(session, task.org, task.name)
    void = await _outcome(session, errored)
    assert (void.outcome_class, void.eligible) == ("void", False)
    no_answer = await _outcome(session, blank)
    assert no_answer.no_answer and not no_answer.eligible
    assert no_answer.outcome_class == "scored"


async def test_failed_regrade_is_stored_and_the_earlier_grade_still_counts(
    session, users
):
    """A failed grade is a row on its run; the run keeps its last good grade."""
    _benchmark_row, task, group = await _family(session)
    _job, original = await _trial(session, group, task, reward=0.4)
    _regrade_job, failed = await _regrade(
        session,
        group,
        task,
        original,
        reward=None,
        status=RunStatus.FAILED,
        at=datetime.now(UTC),
    )
    await project_family(session, task.org, task.name)
    assert (await _outcome(session, original)).eligible
    regraded = await _outcome(session, failed)
    assert regraded.root_trial_id == original.trial_id and not regraded.eligible
    grades = {
        row.grade_trial_id: row
        for row in await session.scalars(
            sa.select(TrialGrade).where(TrialGrade.run_trial_id == original.trial_id)
        )
    }
    assert set(grades) == {original.trial_id, failed.trial_id}
    assert grades[failed.trial_id].status == RewardStatus.ERRORED
    assert grades[original.trial_id].counted
    assert not grades[failed.trial_id].counted


async def test_latest_successful_regrade_counts_and_earlier_grades_stay(session, users):
    """Two regrades add two grades to one run; the later submission is counted."""
    _benchmark_row, task, group = await _family(session)
    _job, original = await _trial(session, group, task, reward=0.2)
    now = datetime.now(UTC)
    _first_job, first = await _regrade(
        session,
        group,
        task,
        original,
        reward=0.6,
        status=RunStatus.SUCCEEDED,
        at=now,
    )
    _second_job, second = await _regrade(
        session,
        group,
        task,
        original,
        reward=0.9,
        status=RunStatus.SUCCEEDED,
        at=now + timedelta(minutes=1),
    )
    await project_family(session, task.org, task.name)
    counted = (
        await session.scalars(
            sa.select(TrialOutcome).where(
                TrialOutcome.root_trial_id == original.trial_id,
                TrialOutcome.eligible,
            )
        )
    ).all()
    assert [row.trial_id for row in counted] == [second.trial_id]
    assert counted[0].score_reward == 0.9
    runs = await session.scalars(
        sa.select(sa.func.count(sa.distinct(TrialOutcome.root_trial_id))).where(
            TrialOutcome.task_name == task.name
        )
    )
    assert runs.one() == 1
    grade_count = await session.scalar(
        sa.select(sa.func.count()).where(TrialGrade.run_trial_id == original.trial_id)
    )
    assert grade_count == 3
    assert not (await _outcome(session, first)).eligible


async def test_agent_rerun_is_its_own_run_and_purge_removes_eligibility(session, users):
    """An agent retry is a new run, not a grade; a purged job never counts."""
    _benchmark_row, task, group = await _family(session)
    first_job, first = await _trial(session, group, task, reward=0.1)
    _rerun_job, rerun = await _trial(
        session, group, task, reward=0.8, retry_of=first_job
    )
    _purged_job, purged = await _trial(session, group, task, reward=1.0)
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == purged.job_id)
        .values(purged_at=sa.func.now())
    )
    await project_family(session, task.org, task.name)
    assert (await _outcome(session, rerun)).root_trial_id == rerun.trial_id
    assert (await _outcome(session, first)).root_trial_id == first.trial_id
    assert not (await _outcome(session, purged)).eligible


async def test_project_once_drains_the_queue(session, users):
    """The worker projects every queued family and leaves no queue or state rows."""
    _benchmark_row, task, group = await _family(session)
    _job, trial = await _trial(session, group, task, reward=0.5)
    while await project_once(_sessions(session)):
        pass
    assert (
        await session.scalar(sa.select(sa.func.count(ScoreRefreshQueue.queue_id))) == 0
    )
    assert (
        await session.scalar(sa.select(sa.func.count(ScoreRefreshState.task_org))) == 0
    )
    assert (await _outcome(session, trial)).eligible


async def test_failing_family_retries_then_waits_for_a_new_change(
    session, users, monkeypatch
):
    """Each failure is logged and backed off; the fifth consumes the queued
    changes and marks the family failed until something new is written."""
    _benchmark_row, task, group = await _family(session)
    await _trial(session, group, task, reward=0.5)

    async def broken(*_args, **_kwargs):
        """Fail the way a bad source row would."""
        raise RuntimeError("bad source row")

    monkeypatch.setattr(score_projection, "compute_family", broken)
    await session.execute(
        sa.delete(ScoreRefreshQueue).where(ScoreRefreshQueue.task_name != task.name)
    )
    for _attempt in range(MAX_ATTEMPTS):
        await session.execute(
            sa.update(ScoreRefreshState).values(available_at=sa.func.now())
        )
        assert await project_once(_sessions(session))
    state = await session.scalar(
        sa.select(ScoreRefreshState).execution_options(populate_existing=True)
    )
    assert state.attempts == MAX_ATTEMPTS and state.failed_at is not None
    assert "bad source row" in state.last_error
    assert (
        await session.scalar(sa.select(sa.func.count(ScoreRefreshQueue.queue_id))) == 0
    )
    assert not await project_once(_sessions(session))


async def test_a_new_change_revives_a_failed_family(session, users):
    """A failed family is projected again on its next write, attempts reset."""
    _benchmark_row, task, group = await _family(session)
    await session.execute(sa.delete(ScoreRefreshQueue))
    session.add(
        ScoreRefreshState(
            task_org=task.org,
            task_name=task.name,
            attempts=MAX_ATTEMPTS,
            failed_at=datetime.now(UTC),
            last_error="RuntimeError: bad source row",
        )
    )
    await session.flush()
    assert not await project_once(_sessions(session))
    _job, trial = await _trial(session, group, task, reward=0.5)
    while await project_once(_sessions(session)):
        pass
    assert (await _outcome(session, trial)).eligible
    assert await session.get(ScoreRefreshState, (task.org, task.name)) is None


async def test_drift_check_finds_a_hand_edited_row_and_skips_queued_families(
    session, users
):
    """The check compares every stored field and leaves queued families alone."""
    _benchmark_row, task, group = await _family(session)
    _job, trial = await _trial(session, group, task, reward=0.5)
    await project_family(session, task.org, task.name)
    await session.execute(sa.delete(ScoreRefreshQueue))
    family = [(task.org, task.name)]
    assert await projection_differences(session, family) == ([], 0)
    await session.execute(
        sa.update(TrialOutcome)
        .where(TrialOutcome.trial_id == trial.trial_id)
        .values(score_reward=0.1)
    )
    differences, skipped = await projection_differences(session, family)
    assert skipped == 0
    assert [(d.table, d.field, d.stored, d.expected) for d in differences] == [
        ("trial_outcomes", "score_reward", 0.1, 0.5)
    ]
    session.add(ScoreRefreshQueue(task_org=task.org, task_name=task.name))
    await session.flush()
    assert await projection_differences(session, family) == ([], 1)


def test_stored_retained_columns_are_the_aggregated_fields():
    """A new retained-usage field fails here until stored outcomes keep it too."""
    stored = [
        column.name.removeprefix("retained_")
        for column in TrialOutcome.__table__.columns
        if column.name.startswith("retained_")
    ]
    assert stored == [*RETAINED_METRIC_FIELDS, *RETAINED_METRIC_LABELS]


def test_every_aggregated_retained_column_is_stored():
    """Each column a round aggregates from a lineage's retained metrics, labels
    included, has a stored column, so the stored reader can rebuild that object."""
    lineage = sa.table(
        "lineage",
        sa.column("retained_metrics", JSONB),
        sa.column("cost_usd", sa.Float),
    )
    aggregated = {column.name for column in retained_metric_columns(lineage)}
    stored = {c.name for c in TrialOutcome.__table__.columns}
    assert aggregated <= stored


def test_stored_pricing_basis_lists_each_basis_in_a_fixed_order():
    """A lineage with several pricing bases stores them sorted, so re-projecting an
    unchanged family writes the same label and the projection check stays clean."""
    from sqlalchemy.dialects import postgresql

    lineage = sa.table(
        "lineage",
        sa.column("retained_metrics", JSONB),
        sa.column("cost_usd", sa.Float),
    )
    basis = next(
        column
        for column in retained_metric_columns(lineage)
        if column.name == "retained_pricing_basis"
    )
    sql = str(basis.compile(dialect=postgresql.dialect()))
    assert "string_agg(DISTINCT" in sql and " ORDER BY " in sql


async def test_retained_labels_survive_projection(session, users):
    """Recorded job-cost authority and pricing provenance are stored with the totals."""
    _benchmark_row, task, group = await _family(session)
    _job, trial = await _trial(session, group, task, reward=1.0)
    trial.cost_usd = 1.5
    trial.cost_measurement_source = CostMeasurementSource.HARBOR_CONTEXT
    trial.harbor_payload = {
        **trial.harbor_payload,
        RETAINED_METRICS_KEY: {
            "total_trajectories": 1,
            "known_cost_usd": 1.5,
            "cost_usd_covered_trajectories": 1,
            "recorded_cost_scope": "job",
            "pricing_basis": "catalog rates",
        },
    }
    await session.flush()
    await project_family(session, task.org, task.name)
    outcome = await _outcome(session, trial)
    assert outcome.retained_recorded_cost_scope == "job"
    assert outcome.retained_pricing_basis == "catalog rates"
    assert outcome.retained_missing_trajectory_inventory is False


async def test_purged_job_is_not_stored_eligible(session, users):
    """A purge removes the job from counts, as the live readers already decide."""
    _benchmark_row, task, group = await _family(session)
    job, _trial_row = await _trial(session, group, task, reward=1.0)
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job.job_id)
        .values(purged_at=sa.func.now())
    )
    await project_family(session, task.org, task.name)
    stored = await session.scalar(
        sa.select(JobOutcome).where(JobOutcome.job_id == job.job_id)
    )
    assert not stored.eligible


async def test_imported_job_without_task_id_is_stored_per_family(session, users):
    """An imported job carries no task_id and may hold several tasks' trials; each
    family stores its own row for the job, and a job change queues every one."""
    _benchmark_row, tasks = await _benchmark(session, 2)
    group = await _group(session, _benchmark_row, tasks)
    job, first = await _trial(session, group, tasks[0], reward=1.0)
    _other_job, second = await _trial(session, group, tasks[1], reward=0.5)
    second.job_id = job.job_id
    await session.flush()
    await session.execute(
        sa.update(Job).where(Job.job_id == job.job_id).values(n_total_trials=2)
    )
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job.job_id)
        .values(task_id=None)
    )
    await session.execute(sa.delete(ScoreRefreshQueue))
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job.job_id)
        .values(status=RunStatus.FAILED)
    )
    queued = set(
        (
            await session.execute(
                sa.select(ScoreRefreshQueue.task_org, ScoreRefreshQueue.task_name)
            )
        ).all()
    )
    assert queued == {(task.org, task.name) for task in tasks}
    for task in tasks:
        await project_family(session, task.org, task.name)
    rows = (
        await session.scalars(
            sa.select(JobOutcome).where(JobOutcome.job_id == job.job_id)
        )
    ).all()
    assert sorted((row.task_name, row.trial_count) for row in rows) == sorted(
        (task.name, 1) for task in tasks
    )


async def test_errored_regrade_in_a_succeeded_job_keeps_the_earlier_grade(
    session, users
):
    """The job finished but its grader gave up: the run keeps its last good grade,
    so neither the original nor the regrade drops out of the counts."""
    _benchmark_row, task, group = await _family(session)
    job, original = await _trial(session, group, task, reward=0.4)
    _regrade_job, errored = await _regrade(
        session,
        group,
        task,
        original,
        reward=None,
        status=RunStatus.SUCCEEDED,
        at=datetime.now(UTC),
    )
    await project_family(session, task.org, task.name)
    assert (await _outcome(session, original)).eligible
    assert not (await _outcome(session, errored)).eligible
    stored_job = await session.get(JobOutcome, (job.job_id, task.org, task.name))
    assert stored_job.eligible and stored_job.best_display_reward == 0.4


async def test_errors_are_stored_ungraded_and_only_counted_runs_store_usage(
    session, users
):
    """Run scores' error rate and leaderboard usage both read the stored row."""
    _benchmark_row, task, group = await _family(session)
    _ok_job, ok = await _trial(session, group, task, reward=1.0)
    _errored_job, errored = await _trial(session, group, task, reward=0.5)
    session.add(
        TrialReward(
            trial_id=errored.trial_id,
            dimension="style",
            value=None,
            status=RewardStatus.ERRORED,
            error="judge timed out",
            kind="aggregate",
            attempts=3,
        )
    )
    failed_job, failed = await _trial(session, group, task, reward=None)
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == failed_job.job_id)
        .values(status=RunStatus.FAILED)
    )
    await session.flush()
    await project_family(session, task.org, task.name)
    counted = await _outcome(session, ok)
    assert counted.eligible and not counted.ungraded
    assert "usage_receipts" in counted.usage
    for trial in (errored, failed):
        error = await _outcome(session, trial)
        assert error.ungraded and not error.eligible
        assert error.usage is None


async def test_a_large_new_family_projects_under_stale_planner_statistics(
    session, users
):
    """A family's first big job projects in seconds while the planner still believes
    the tables are nearly empty, as it does before autovacuum next analyzes them."""
    _benchmark_row, task, group = await _family(session)
    job, trial = await _trial(session, group, task, reward=0.5)
    await session.execute(
        sa.text("ANALYZE trials, trial_rewards, job_submissions, jobs, tasks")
    )
    template = {
        column.key: getattr(trial, column.key)
        for column in Trial.__table__.columns
        if column.key not in ("trial_id", "trial_name")
    }
    added = [uuid4() for _ in range(4999)]
    await session.execute(
        sa.insert(Trial),
        [
            {**template, "trial_id": trial_id, "trial_name": f"large-{index}"}
            for index, trial_id in enumerate(added)
        ],
    )
    await session.execute(
        sa.insert(TrialReward),
        [
            {
                "trial_id": trial_id,
                "dimension": "reward",
                "value": 0.5,
                "status": RewardStatus.SCORED,
            }
            for trial_id in added
        ],
    )
    await session.execute(
        sa.update(Job)
        .where(Job.job_id == job.job_id)
        .values(n_total_trials=5000, n_completed_trials=5000)
    )
    await session.execute(sa.text("SET LOCAL statement_timeout = '30s'"))
    projection = await project_family(session, task.org, task.name)
    assert len(projection.outcomes) == 5000


async def test_stored_usage_lists_receipts_in_a_stable_order(session, users):
    """A run's receipts are stored sorted by trial id, so an unchanged family projects
    the same usage whatever order the database returns them in."""
    _benchmark_row, task, group = await _family(session)
    job, _first = await _trial(session, group, task, reward=None, failed=True)
    for _ in range(4):
        job, _retry = await _trial(
            session, group, task, reward=None, failed=True, retry_of=job, member=False
        )
    await _trial(session, group, task, reward=0.5, retry_of=job, member=False)
    await project_family(session, task.org, task.name)
    stored = await session.scalars(
        sa.select(TrialOutcome.usage).where(TrialOutcome.task_name == task.name)
    )
    [usage] = [value for value in stored if value]
    receipts = [r["receipt_trial_id"] for r in usage["usage_receipts"]]
    assert len(receipts) == 6
    assert receipts == sorted(receipts)
