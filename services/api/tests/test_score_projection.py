"""Stored outcomes match the live eligibility rules, keep every grade, project in the
writing transaction, and never cost a write when the projection fails."""

import asyncio
from datetime import UTC, datetime, timedelta
from time import perf_counter
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from asyncpg.exceptions import DeadlockDetectedError
from custom_benchmark_rounds_api_support import (
    OWNER,
    _benchmark,
    _group,
    _replaced_slot,
    _trial,
)
from run_groups_api_support import USER, _request
from run_groups_api_support import _benchmark as _route_benchmark
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_attempt_outcome_ingest import _trial_result

from ge_api.db.tables import (
    Job,
    JobOutcome,
    JobSubmission,
    RunGroupAttemptExecution,
    RunListAsk,
    ScoreRefreshQueue,
    Task,
    Trial,
    TrialGrade,
    TrialOutcome,
    TrialReward,
    User,
)
from ge_api.services import analyze_stats, score_projection
from ge_api.services.lock_order import LockOrderError, reach
from ge_api.services.results import ingest_job_result
from ge_api.services.retained_metrics import (
    RETAINED_METRIC_FIELDS,
    RETAINED_METRIC_LABELS,
    retained_metric_columns,
)
from ge_api.services.score_projection import (
    compute_family,
    lineage_jobs,
    project_family,
    projection_differences,
)
from ge_api.testing import as_user, drain_score_queue, plan_modes_seen
from ge_core.harbor.attempt_outcome import NO_ANSWER, REFUSAL, SCORE_REASON_KEY
from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY
from ge_core.models.trial import CostMeasurementSource, RewardStatus
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus

JOBS_READ_MARKER = "SELECT job_submissions.job_id, job_submissions.status ="


async def test_projection_write_uses_key_index(session):
    """The real write can probe the projection primary key for each incoming row."""
    table = sa.Table(
        "projection_index_probe",
        sa.MetaData(),
        sa.Column("trial_id", sa.Integer, primary_key=True),
        sa.Column("metric_key", sa.Integer, primary_key=True),
        sa.Column("value", sa.String, nullable=True),
    )
    await session.execute(
        sa.text(
            "CREATE TEMPORARY TABLE projection_index_probe "
            "(trial_id integer NOT NULL, metric_key integer NOT NULL, value varchar, "
            "PRIMARY KEY (trial_id, metric_key)) ON COMMIT DROP"
        )
    )
    await session.execute(sa.text("SET LOCAL enable_seqscan = off"))

    class ExplainSession:
        """Explain the statement the write helper actually executes."""

        plan: list[str]

        async def execute(self, statement):
            """Run PostgreSQL's planner on the helper's complete insert statement."""
            sql = statement.compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
            self.plan = list((await session.scalars(sa.text(f"EXPLAIN {sql}"))).all())

    explain = ExplainSession()
    model = type("ProjectionIndexProbe", (), {"__table__": table})
    await score_projection._write_projection(
        explain, model, {(1, 2): {"trial_id": 1, "metric_key": 2, "value": "a"}}
    )
    plan = "\n".join(explain.plan)
    print(f"PROJECTION_INDEX_PLAN\n{plan}", flush=True)
    assert "Seq Scan on projection_index_probe" not in plan
    index_cond = next((line for line in explain.plan if "Index Cond:" in line), "")
    print(f"INDEX_CONDITION_WITNESS={index_cond}", flush=True)
    assert "trial_id =" in index_cond and "metric_key =" in index_cond
    assert (
        "Index Scan using projection_index_probe_pkey on projection_index_probe" in plan
    )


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


async def test_a_job_spanning_two_families_stays_eligible_in_each(session, users):
    """Eligibility counts every trial of the job, including another family's.
    Each family's stored row still counts only the trials of that family."""
    benchmark, tasks = await _benchmark(session, 2)
    group = await _group(session, benchmark, tasks)
    job, home = await _trial(session, group, tasks[0], reward=0.4)
    session.add(
        Trial(
            trial_id=uuid4(),
            job_id=job.job_id,
            trial_name=f"trial-{uuid4().hex[:8]}",
            started_at=home.started_at,
            finished_at=home.finished_at,
            task_id=tasks[1].task_id,
            task_name=tasks[1].name,
            task_digest=tasks[1].digest,
            agent_name=home.agent_name,
            model_name=home.model_name,
            model_provider=home.model_provider,
            evaluation_config=home.evaluation_config,
            evaluation_config_digest=home.evaluation_config_digest,
            submitted_by=home.submitted_by,
            credential_source=home.credential_source,
            harbor_payload=dict(home.harbor_payload),
        )
    )
    await session.execute(
        sa.update(Job).where(Job.job_id == job.job_id).values(n_total_trials=2)
    )
    await session.flush()
    for task in tasks:
        await project_family(session, task.org, task.name)
        stored = await session.get(JobOutcome, (job.job_id, task.org, task.name))
        assert stored.eligible
        assert stored.trial_count == 1


def test_job_eligibility_is_read_once_per_job():
    """The shared completed-run rule is one materialized job read.
    A per-trial count would scan a large job once for every trial."""
    sql = str(
        score_projection._family_statement("acme", "task", None).compile(
            dialect=postgresql.dialect()
        )
    )
    folded = " ".join(sql.split())
    assert "job_inventory" not in folded
    assert "family_jobs AS MATERIALIZED" in folded


async def test_a_succeeded_job_with_no_counted_trial_stays_ineligible(session, users):
    """A full inventory of one uncounted trial does not make the job eligible.
    The stored job row stays ineligible when that trial never counts."""
    _benchmark_row, task, group = await _family(session)
    job, trial = await _trial(session, group, task, reward=0.0, tokens=(0, 0, 0))
    trial.harbor_payload = {**trial.harbor_payload, SCORE_REASON_KEY: NO_ANSWER}
    await session.flush()
    await project_family(session, task.org, task.name)
    assert not (await _outcome(session, trial)).eligible
    stored = await session.get(JobOutcome, (job.job_id, task.org, task.name))
    assert stored is not None and not stored.eligible


async def test_a_job_keeps_its_outcome_when_its_trials_are_in_another_family(
    session, users
):
    """The submitted family still stores the job when every trial landed elsewhere.
    Dropping that job deletes the stored row and writes nothing back."""
    _benchmark_row, tasks = await _benchmark(session, 2)
    group = await _group(session, _benchmark_row, tasks)
    job, trial = await _trial(session, group, tasks[0], reward=0.4)
    await session.execute(
        sa.update(Trial)
        .where(Trial.trial_id == trial.trial_id)
        .values(
            task_id=tasks[1].task_id,
            task_name=tasks[1].name,
            task_digest=tasks[1].digest,
        )
    )
    await session.flush()
    await project_family(session, tasks[0].org, tasks[0].name)
    stored = await session.get(JobOutcome, (job.job_id, tasks[0].org, tasks[0].name))
    assert stored is not None
    assert stored.trial_count == 0
    assert stored.eligible


async def test_a_graded_trial_counts_beside_a_sibling_whose_environment_failed(
    session, users
):
    """An environment that failed to build voids only its own trial; the job and its
    graded trial still count."""
    _benchmark_row, task, group = await _family(session)
    job, graded = await _trial(session, group, task, reward=0.4)
    broken = Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        trial_name=f"trial-{uuid4().hex[:8]}",
        started_at=graded.started_at,
        finished_at=graded.finished_at,
        task_id=task.task_id,
        task_name=task.name,
        task_digest=graded.task_digest,
        agent_name=graded.agent_name,
        model_name=graded.model_name,
        model_provider=graded.model_provider,
        evaluation_config=graded.evaluation_config,
        evaluation_config_digest=graded.evaluation_config_digest,
        exception_type="TaskImageBuildError",
        submitted_by=graded.submitted_by,
        credential_source=graded.credential_source,
        harbor_payload=dict(graded.harbor_payload),
    )
    session.add(broken)
    await session.execute(
        sa.update(Job).where(Job.job_id == job.job_id).values(n_total_trials=2)
    )
    await session.flush()
    await project_family(session, task.org, task.name)
    counted = await _outcome(session, graded)
    assert counted.eligible and counted.score_reward == 0.4
    failed = await _outcome(session, broken)
    assert failed.ungraded and not failed.eligible
    assert (await session.get(JobOutcome, (job.job_id, task.org, task.name))).eligible


async def test_a_no_answer_sibling_stays_uncounted_in_a_job_that_counts(session, users):
    """A job counts on its graded trial; its scored no-answer sibling still does not."""
    _benchmark_row, task, group = await _family(session)
    job, graded = await _trial(session, group, task, reward=0.4)
    _other, blank = await _trial(session, group, task, reward=0.0)
    blank.harbor_payload = {**blank.harbor_payload, SCORE_REASON_KEY: NO_ANSWER}
    blank.job_id = job.job_id
    await session.execute(
        sa.update(Job).where(Job.job_id == job.job_id).values(n_total_trials=2)
    )
    await session.flush()
    await project_family(session, task.org, task.name)
    assert (await _outcome(session, graded)).eligible
    assert not (await _outcome(session, blank)).eligible


async def test_a_no_answer_after_agent_output_counts_as_a_zero(session, users):
    """An agent that produced output but no answer scores its 0; one with no output
    tokens (a refusal before generation) stays uncounted."""
    _benchmark_row, task, group = await _family(session)
    _worked_job, worked = await _trial(
        session, group, task, reward=0.0, tokens=(13948, 2304, 7970)
    )
    worked.harbor_payload = {**worked.harbor_payload, SCORE_REASON_KEY: NO_ANSWER}
    _refused_job, refused = await _trial(
        session, group, task, reward=0.0, tokens=(0, 0, 0)
    )
    refused.harbor_payload = {**refused.harbor_payload, SCORE_REASON_KEY: NO_ANSWER}
    await session.flush()
    await project_family(session, task.org, task.name)
    counted = await _outcome(session, worked)
    assert counted.no_answer and counted.eligible and counted.score_reward == 0.0
    uncounted = await _outcome(session, refused)
    assert uncounted.no_answer and not uncounted.eligible


async def test_a_no_answer_whose_step_reports_output_counts_as_a_zero(session, users):
    """One unmeasured step leaves a multi-step output total NULL (54 production trials,
    2026-11-01); the step that reports output still shows the agent worked."""
    _benchmark_row, task, group = await _family(session)
    _job, trial = await _trial(session, group, task, reward=0.0)
    trial.harbor_payload = {
        **trial.harbor_payload,
        SCORE_REASON_KEY: NO_ANSWER,
        "step_results": [
            {
                "step_name": "security",
                "agent_result": {
                    "n_input_tokens": 6903906,
                    "n_cache_tokens": 6625792,
                    "n_output_tokens": 13105,
                },
            },
            {
                "step_name": "tests",
                "agent_result": {
                    "n_input_tokens": None,
                    "n_cache_tokens": None,
                    "n_output_tokens": None,
                },
            },
        ],
    }
    await session.flush()
    await project_family(session, task.org, task.name)
    counted = await _outcome(session, trial)
    assert trial.n_output_tokens is None
    assert counted.no_answer and counted.eligible and counted.score_reward == 0.0


async def test_a_void_siblings_reward_is_not_the_jobs_best_reward(session, users):
    """A counted job shows its counted trials' best reward, never a voided sibling's."""
    _benchmark_row, task, group = await _family(session)
    job, _graded = await _trial(session, group, task, reward=0.4)
    _other, voided = await _trial(session, group, task, reward=0.9)
    voided.job_id = job.job_id
    session.add(
        TrialReward(
            trial_id=voided.trial_id,
            dimension="style",
            value=None,
            status=RewardStatus.ERRORED,
            error="judge timed out",
            kind="aggregate",
            attempts=3,
        )
    )
    await session.execute(
        sa.update(Job).where(Job.job_id == job.job_id).values(n_total_trials=2)
    )
    await session.flush()
    await project_family(session, task.org, task.name)
    stored = await session.get(JobOutcome, (job.job_id, task.org, task.name))
    assert stored.eligible and stored.best_display_reward == 0.4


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

    _refused_job, refused = await _trial(session, group, task, reward=0.0)
    refused.harbor_payload = {**refused.harbor_payload, SCORE_REASON_KEY: REFUSAL}
    await session.flush()
    await project_family(session, task.org, task.name)
    refusal = await _outcome(session, refused)
    assert refusal.refusal and not refusal.no_answer
    assert refusal.outcome_class == "scored"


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


async def _commit(session):
    """Commit through an app session sharing the test transaction, as a request or
    the worker does, so its before-commit hook projects the queued changes."""
    async with _sessions(session)() as committing, committing.begin():
        await committing.execute(sa.select(1))


async def _queued(session, task):
    """The queue rows still held for `task`'s family."""
    return (
        await session.scalars(
            sa.select(ScoreRefreshQueue)
            .where(ScoreRefreshQueue.task_name == task.name)
            .execution_options(populate_existing=True)
        )
    ).all()


async def test_a_commit_projects_its_changes_and_clears_the_queue(session, users):
    """The writer's own commit projects the run it wrote; no queue row outlives it."""
    _benchmark_row, task, group = await _family(session)
    _job, trial = await _trial(session, group, task, reward=0.5)
    assert await _queued(session, task)
    await _commit(session)
    assert await _queued(session, task) == []
    assert (await _outcome(session, trial)).eligible


async def test_a_change_left_unflushed_until_commit_is_projected(session, users):
    """App sessions do not autoflush, and the commit's own flush runs after
    `before_commit`; the projection flushes first so a pending change is not missed."""
    _benchmark_row, task, group = await _family(session)
    _job, trial = await _trial(session, group, task, reward=0.5)
    await _commit(session)
    async with _sessions(session)() as writer, writer.begin():
        reward = await writer.get(TrialReward, (trial.trial_id, "reward"))
        reward.value = 0.9
    assert await _queued(session, task) == []
    assert (await _outcome(session, trial)).score_reward == 0.9


async def test_a_savepoint_release_waits_for_the_commit(session, users):
    """Releasing a savepoint fires `before_commit` too; only the outer commit projects,
    so a writer that nests savepoints projects its changes once."""
    _benchmark_row, task, group = await _family(session)
    async with _sessions(session)() as writer, writer.begin():
        async with writer.begin_nested():
            _job, trial = await _trial(writer, group, task, reward=0.5)
        assert await _queued(writer, task)
        assert await _outcome(writer, trial) is None
    assert await _queued(session, task) == []
    assert (await _outcome(session, trial)).eligible


async def test_a_failed_projection_keeps_the_write_and_the_next_change_retries_it(
    session, users, monkeypatch
):
    """A projector bug marks the family's queue rows instead of failing the commit;
    the next change to the family projects it all."""
    _benchmark_row, task, group = await _family(session)
    _job, trial = await _trial(session, group, task, reward=0.5)
    working = score_projection.compute_family

    async def broken(*_args, **_kwargs):
        """Fail the way a bad source row would."""
        raise RuntimeError("bad source row")

    monkeypatch.setattr(score_projection, "compute_family", broken)
    await _commit(session)
    failed = await _queued(session, task)
    assert failed
    assert all(row.failed_at and "bad source row" in row.last_error for row in failed)
    assert await session.get(Trial, trial.trial_id) is not None
    assert await _outcome(session, trial) is None
    monkeypatch.setattr(score_projection, "compute_family", working)
    _second_job, second = await _trial(session, group, task, reward=0.7)
    await _commit(session)
    assert await _queued(session, task) == []
    assert (await _outcome(session, trial)).eligible
    assert (await _outcome(session, second)).eligible


# Review (Devin) does not hold: the rollback that releases a lock and its record is
# `test_a_rolled_back_savepoints_lock_is_forgotten_and_asked_again` and, with a real
# advisory lock, a lower-owner test in `test_transaction_lock_order.py` (STA-107 cut).
def _deadlocked_family_locks(monkeypatch, times: int) -> list[int]:
    """Make the first *times* family lock calls fail as a deadlock does; returns a
    list that gains one item per call."""
    real = score_projection.lock_families
    calls: list[int] = []

    async def flaky(session, families):
        """Raise the driver's deadlock error for the first calls, then lock as usual."""
        calls.append(1)
        if len(calls) <= times:
            raise DBAPIError(
                "SELECT pg_advisory_xact_lock(hashtext(k))",
                {},
                DeadlockDetectedError("deadlock detected"),
            )
        await real(session, families)

    monkeypatch.setattr(score_projection, "lock_families", flaky)
    return calls


async def test_a_family_lock_that_keeps_failing_keeps_the_write_and_queues_the_rows(
    session, users, monkeypatch
):
    """A deadlock on the drain's family lock leaves its rows queued and stamped, as the
    per-family savepoint did; the caller's write commits."""
    _benchmark_row, task, group = await _family(session)
    _job, trial = await _trial(session, group, task, reward=0.5)
    calls = _deadlocked_family_locks(monkeypatch, score_projection.TRANSIENT_ATTEMPTS)

    await _commit(session)

    assert len(calls) == score_projection.TRANSIENT_ATTEMPTS
    failed = await _queued(session, task)
    assert failed
    assert all(row.failed_at and "deadlock" in row.last_error for row in failed)
    assert await session.get(Trial, trial.trial_id) is not None
    assert await _outcome(session, trial) is None
    monkeypatch.undo()
    _second_job, second = await _trial(session, group, task, reward=0.7)
    await _commit(session)
    assert await _queued(session, task) == []
    assert (await _outcome(session, trial)).eligible
    assert (await _outcome(session, second)).eligible


async def test_a_family_lock_that_fails_once_is_retried_and_the_family_projects(
    session, users, monkeypatch
):
    """The drain's family lock runs under `_isolated`, so one transient failure is
    retried and the family projects in the same commit."""
    _benchmark_row, task, group = await _family(session)
    _job, trial = await _trial(session, group, task, reward=0.5)
    _deadlocked_family_locks(monkeypatch, 1)

    await _commit(session)

    assert await _queued(session, task) == []
    assert (await _outcome(session, trial)).eligible


async def test_a_family_whose_lock_failed_is_not_locked_again_at_commit(
    session, users, monkeypatch
):
    """Rows a pre-lock projection failed on their family lock wait for the next change;
    the commit does not lock the family after the marks began."""
    _benchmark_row, task, group = await _family(session)
    _job, trial = await _trial(session, group, task, reward=0.5)
    calls = _deadlocked_family_locks(monkeypatch, score_projection.TRANSIENT_ATTEMPTS)

    async with _sessions(session)() as committing, committing.begin():
        await score_projection.project_before_locks(committing)
        reach(committing, "marks", "board")

    assert len(calls) == score_projection.TRANSIENT_ATTEMPTS
    rows = await _queued(session, task)
    assert rows and all(row.failed_at for row in rows)
    assert await _outcome(session, trial) is None
    monkeypatch.undo()
    _second_job, second = await _trial(session, group, task, reward=0.7)
    await _commit(session)
    assert await _queued(session, task) == []
    assert (await _outcome(session, trial)).eligible
    assert (await _outcome(session, second)).eligible


def _fails_once(monkeypatch, module, name: str) -> list[int]:
    """Make *module*'s *name* raise once, as a bad source row does, then run as usual;
    returns a list that gains one item per call."""
    real = getattr(module, name)
    calls: list[int] = []

    async def once(*args, **kwargs):
        """Raise on the first call, then call the real function."""
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("bad source row")
        return await real(*args, **kwargs)

    monkeypatch.setattr(module, name, once)
    return calls


async def _commit_after_a_follow(session, write):
    """Run *write* in an app session, project before its locks, reach campaigns as a
    member mark's follow does, then commit; returns the write and the commit's error."""
    written, error = None, None
    try:
        async with _sessions(session)() as committing, committing.begin():
            written = await write(committing)
            await score_projection.project_before_locks(committing)
            reach(committing, "campaigns", "campaign")
    except LockOrderError as exc:
        if written is None:
            raise
        error = exc
    return written, error


async def test_a_family_whose_projection_failed_is_not_projected_again_at_commit(
    session, users, monkeypatch
):
    """Rows whose projection failed before the locks wait for the next change; the
    commit does not mark the family's boards after a follow reached campaigns."""
    _benchmark_row, task, group = await _family(session)
    calls = _fails_once(monkeypatch, score_projection, "project_family")

    async def write(committing):
        """The request's own write: one graded trial of the family."""
        return (await _trial(committing, group, task, reward=0.5))[1]

    trial, error = await _commit_after_a_follow(session, write)

    kept = await session.get(Trial, trial.trial_id)
    assert (error, kept is not None) == (None, True)
    assert len(calls) == 1
    rows = await _queued(session, task)
    assert rows and all(row.failed_at for row in rows)
    assert await _outcome(session, trial) is None
    _second_job, second = await _trial(session, group, task, reward=0.7)
    await _commit(session)
    assert await _queued(session, task) == []
    assert (await _outcome(session, trial)).eligible
    assert (await _outcome(session, second)).eligible


async def test_a_reused_session_retries_the_rows_its_failed_drain_left(
    session, users, monkeypatch
):
    """A session whose drain failed retries those rows in its next transaction, so
    the failed set ends with the transaction that failed them."""
    _benchmark_row, task, group = await _family(session)
    calls = _fails_once(monkeypatch, score_projection, "project_family")

    async with _sessions(session)() as reused:
        async with reused.begin():
            trial = (await _trial(reused, group, task, reward=0.5))[1]
            await score_projection.project_before_locks(reused)
        assert len(calls) == 1
        rows = await _queued(session, task)
        assert rows and all(row.failed_at for row in rows)
        async with reused.begin():
            second = (await _trial(reused, group, task, reward=0.7))[1]

    assert await _queued(session, task) == []
    assert (await _outcome(session, trial)).eligible
    assert (await _outcome(session, second)).eligible


async def test_a_skipped_family_whose_marks_failed_is_not_marked_again_at_commit(
    session, users, monkeypatch
):
    """A family with nothing to score whose board marks failed waits for the next
    change; the commit does not mark it again after a follow reached campaigns."""
    calls = _fails_once(monkeypatch, analyze_stats, "mark_family_boards")

    (_benchmark_row, task, group), error = await _commit_after_a_follow(
        session, lambda committing: _family(committing)
    )

    kept = await session.get(Task, task.task_id)
    assert (error, kept is not None) == (None, True)
    assert len(calls) == 1
    rows = await _queued(session, task)
    assert rows and all(row.failed_at for row in rows)
    _job, trial = await _trial(session, group, task, reward=0.5)
    await _commit(session)
    assert await _queued(session, task) == []
    assert (await _outcome(session, trial)).eligible


async def test_the_start_up_pass_projects_rows_another_transaction_left(session, users):
    """A queue row an older release or a migration left (another transaction's) is
    projected by the control worker's start-up pass, which repairs the stored row."""
    from ge_api.services.score_projection import project_queued

    _benchmark_row, task, group = await _family(session)
    _job, trial = await _trial(session, group, task, reward=0.5)
    await _commit(session)
    await session.execute(
        sa.update(TrialOutcome)
        .where(TrialOutcome.trial_id == trial.trial_id)
        .values(score_reward=0.1)
    )
    session.add(ScoreRefreshQueue(task_org=task.org, task_name=task.name, xact_id=0))
    await session.flush()
    assert await project_queued(_sessions(session)) >= 1
    assert await _queued(session, task) == []
    assert (await _outcome(session, trial)).score_reward == 0.5


async def test_the_start_up_pass_labels_a_refusal_an_older_worker_left_unlabeled(
    session, users
):
    """A stored refusal with a false outcome bit and no queue row (an older worker
    drained the migration's) is queued and rebuilt by the start-up pass."""
    from ge_api.services.score_projection import project_queued, queue_refusal_labels

    _benchmark_row, task, group = await _family(session)
    _job, trial = await _trial(session, group, task, reward=0.0)
    trial.harbor_payload = {**trial.harbor_payload, SCORE_REASON_KEY: REFUSAL}
    await session.flush()
    await _commit(session)
    assert (await _outcome(session, trial)).refusal
    await session.execute(
        sa.update(TrialOutcome)
        .where(TrialOutcome.trial_id == trial.trial_id)
        .values(refusal=False)
    )
    assert await _queued(session, task) == []
    # The queue rows' own commit projects them, so the count is not this test's check.
    await project_queued(_sessions(session))
    assert (await _outcome(session, trial)).refusal
    assert await queue_refusal_labels(_sessions(session)) == 0


async def test_the_counted_trial_migration_repairs_rows_the_old_rule_stored(
    session, users
):
    """Rows stored while one failed trial voided its whole job are queued by the
    migration and rebuilt by the start-up pass."""
    from pathlib import Path
    from runpy import run_path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    from ge_api.services.score_projection import project_queued

    _benchmark_row, task, group = await _family(session)
    _job, trial = await _trial(session, group, task, reward=0.4)
    await _commit(session)
    await session.execute(
        sa.update(TrialOutcome)
        .where(TrialOutcome.trial_id == trial.trial_id)
        .values(eligible=False)
    )
    revision = run_path(
        str(
            Path(__file__).parents[1]
            / "migrations/versions/20261025_count_graded_trials.py"
        )
    )

    def upgrade(connection):
        """Apply the data migration on the test's connection."""
        with Operations.context(MigrationContext.configure(connection)):
            revision["upgrade"]()

    await session.run_sync(lambda sync: upgrade(sync.connection()))
    assert await _queued(session, task) != []
    assert await project_queued(_sessions(session)) >= 1
    assert (await _outcome(session, trial)).eligible


async def test_the_no_answer_migration_repairs_rows_the_old_rule_stored(session, users):
    """A worked no-answer stored as uncounted before the rule changed is queued by the
    migration and rebuilt by the start-up pass."""
    from pathlib import Path
    from runpy import run_path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    from ge_api.services.score_projection import project_queued

    _benchmark_row, task, group = await _family(session)
    _job, trial = await _trial(
        session, group, task, reward=0.0, tokens=(13948, 2304, 7970)
    )
    trial.harbor_payload = {**trial.harbor_payload, SCORE_REASON_KEY: NO_ANSWER}
    await session.flush()
    await _commit(session)
    await session.execute(
        sa.update(TrialOutcome)
        .where(TrialOutcome.trial_id == trial.trial_id)
        .values(eligible=False)
    )
    revision = run_path(
        str(
            Path(__file__).parents[1]
            / "migrations/versions/20261101_no_answer_counts.py"
        )
    )

    def upgrade(connection):
        """Apply the data migration on the test's connection."""
        with Operations.context(MigrationContext.configure(connection)):
            revision["upgrade"]()

    await session.run_sync(lambda sync: upgrade(sync.connection()))
    assert await _queued(session, task) != []
    assert await project_queued(_sessions(session)) >= 1
    assert (await _outcome(session, trial)).eligible


async def test_a_start_up_pass_stopped_before_its_marks_leaves_the_family_queued(
    session, users, monkeypatch
):
    """A family's queue rows go with its projection and marks in one savepoint, so a
    pass a worker shutdown stops in between leaves the family for the next."""
    from ge_api.services import analyze_stats
    from ge_api.services.score_projection import project_queued

    _benchmark_row, task, group = await _family(session)
    await _trial(session, group, task, reward=0.5)
    await _commit(session)
    session.add(ScoreRefreshQueue(task_org=task.org, task_name=task.name, xact_id=0))
    await session.flush()

    async def stopped(*_args, **_kwargs):
        """Stop as the worker's shutdown cancels the start-up pass."""
        raise asyncio.CancelledError

    monkeypatch.setattr(analyze_stats, "mark_family_boards", stopped)
    with pytest.raises(asyncio.CancelledError):
        await project_queued(_sessions(session))
    assert [row.failed_at for row in await _queued(session, task)] == [None]


async def test_cost_authority_migration_preserves_other_score_triggers(isolated_engine):
    """The watch round-trip keeps prior trial fields and the benchmark queue rule."""
    from pathlib import Path
    from runpy import run_path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    revision = run_path(
        str(
            Path(__file__).parents[1]
            / "migrations/versions/20261127_score_cost_authority.py"
        )
    )

    def round_trip(connection):
        """Restore only the prior trials watch, then put the new one back."""
        trigger = sa.text(
            "SELECT pg_get_triggerdef(oid) FROM pg_trigger"
            " WHERE tgname = 'score_refresh_update'"
            " AND tgrelid = CAST(:table AS regclass)"
        )
        queue = sa.text(
            "SELECT pg_get_functiondef('queue_score_refresh()'::regprocedure)"
        )
        before_trial = connection.scalar(trigger, {"table": "trials"})
        before_benchmark = connection.scalar(trigger, {"table": "custom_benchmarks"})
        before_queue = connection.scalar(queue)
        assert "cost_measurement_source" in before_trial
        with Operations.context(MigrationContext.configure(connection)):
            revision["downgrade"]()
            without = connection.scalar(trigger, {"table": "trials"})
            assert "cost_measurement_source" not in without
            assert "harbor_payload" in without and "owner_only" in without
            revision["upgrade"]()
        assert connection.scalar(trigger, {"table": "trials"}) == before_trial
        assert (
            connection.scalar(trigger, {"table": "custom_benchmarks"})
            == before_benchmark
        )
        assert connection.scalar(queue) == before_queue

    async with isolated_engine.begin() as connection:
        await connection.run_sync(round_trip)


async def test_the_migration_keeps_a_failed_family_stale_in_the_queue(isolated_engine):
    """The old loop's failed families move into the queue, still failed, before its
    state table goes, so they read as stale until the start-up pass projects them."""
    from pathlib import Path
    from runpy import run_path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    revision = run_path(
        str(
            Path(__file__).parents[1]
            / "migrations/versions/20261022_in_transaction_scores.py"
        )
    )

    stored = run_path(
        str(
            Path(__file__).parents[1]
            / "migrations/versions/20261027_stored_leaderboard_page.py"
        )
    )

    live = run_path(
        str(
            Path(__file__).parents[1]
            / "migrations/versions/20261103_live_changes_notify.py"
        )
    )

    pages = run_path(
        str(
            Path(__file__).parents[1]
            / "migrations/versions/20261107_live_leaderboard_pages.py"
        )
    )

    header = run_path(
        str(
            Path(__file__).parents[1]
            / "migrations/versions/20261127_live_rounds_header_built.py"
        )
    )

    progress = run_path(
        str(
            Path(__file__).parents[1]
            / "migrations/versions/20261107_drop_studio_progress.py"
        )
    )

    def round_trip(connection):
        """Downgrade, record a failed family the old way, upgrade again."""
        with Operations.context(MigrationContext.configure(connection)):
            # The live-change trigger watches Studio's progress columns, which a later
            # revision dropped, so that one comes off first and goes back last.
            progress["downgrade"]()
            # The live-change triggers watch the queue's failed_at, which the
            # revision under test drops, so they come off first and go back last.
            live["downgrade"]()
            # The later leaderboard-wake revisions come off before the stored-page
            # one and go back after it, as a real downgrade orders them.
            header["downgrade"]()
            pages["downgrade"]()
            # The comparison triggers this revision repoints exist only below the
            # stored-page revision, which dropped them.
            stored["downgrade"]()
            revision["downgrade"]()
            connection.execute(
                sa.text(
                    "INSERT INTO score_refresh_state (task_org, task_name, attempts, "
                    "failed_at, last_error) VALUES ('org', 'stale', 5, now(), 'boom'), "
                    "('org', 'leased', 1, NULL, NULL)"
                )
            )
            revision["upgrade"]()
            stored["upgrade"]()
            pages["upgrade"]()
            header["upgrade"]()
            live["upgrade"]()
            progress["upgrade"]()
        return connection.execute(
            sa.text(
                "SELECT task_org, task_name, job_id, failed_at IS NOT NULL, last_error "
                "FROM score_refresh_queue"
            )
        ).all()

    # The earlier revisions run multi-statement SQL, which asyncpg cannot prepare.
    url = isolated_engine.url.render_as_string(hide_password=False)
    engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
    try:
        with engine.begin() as connection:
            rows = round_trip(connection)
    finally:
        engine.dispose()
    assert rows == [("org", "stale", None, True, "boom")]


async def test_a_lock_conflict_is_retried_in_the_same_commit(
    session, users, monkeypatch
):
    """A deadlock or lock timeout is retried at once, so the commit still projects."""
    _benchmark_row, task, group = await _family(session)
    _job, trial = await _trial(session, group, task, reward=0.5)
    working = score_projection.project_changes
    calls = []

    class Deadlock(Exception):
        """asyncpg's error as SQLAlchemy's adapter wraps it, SQLSTATE attached."""

        sqlstate = "40P01"

    async def flaky(*args, **kwargs):
        """Lose the first attempt to a deadlock, then project."""
        calls.append(args)
        if len(calls) == 1:
            raise DBAPIError("SELECT 1", {}, Deadlock("deadlock detected"))
        return await working(*args, **kwargs)

    monkeypatch.setattr(score_projection, "project_changes", flaky)
    await _commit(session)
    assert len(calls) == 2
    assert await _queued(session, task) == []
    assert (await _outcome(session, trial)).eligible


async def test_a_new_run_leaves_the_earlier_runs_rows_alone(session, users):
    """Adding round 2 re-projects only its own lineage: round 1's row is untouched."""
    _benchmark_row, task, group = await _family(session)
    _job, first = await _trial(session, group, task, reward=0.4)
    await _commit(session)
    await session.execute(
        sa.update(TrialOutcome)
        .where(TrialOutcome.trial_id == first.trial_id)
        .values(score_reward=0.123)
    )
    _second_job, second = await _trial(session, group, task, reward=0.9)
    await _commit(session)
    assert (await _outcome(session, first)).score_reward == 0.123
    assert (await _outcome(session, second)).score_reward == 0.9


@pytest.mark.parametrize("scoped", [False, True])
async def test_projection_does_not_reread_jobs(session, users, scoped):
    """Job eligibility comes from the family read, so the old jobs statement is absent.
    The caller's planner mode stays where this test set it."""
    _benchmark_row, task, group = await _family(session)
    job, trial = await _trial(session, group, task, reward=0.25)
    scope = [job.job_id] if scoped else None
    await session.execute(sa.text("SET LOCAL plan_cache_mode = force_generic_plan"))

    with plan_modes_seen(session, JOBS_READ_MARKER) as modes:
        projection = await compute_family(session, task.org, task.name, scope)

    assert modes == []
    assert projection.outcomes[trial.trial_id]["score_reward"] == 0.25
    assert await session.scalar(sa.text("SHOW plan_cache_mode")) == "force_generic_plan"


async def test_a_folded_jobs_read_is_not_a_separate_statement(session, users):
    """Nothing sends the old jobs statement, so the family read is not aborted by it.
    The caller's planner mode stays where this test set it."""
    _benchmark_row, task, _group_row = await _family(session)
    await session.execute(sa.text("SET LOCAL plan_cache_mode = force_generic_plan"))
    engine = session.bind.engine.sync_engine
    seen: list[str] = []

    def fail_jobs_read(_conn, _cursor, statement, params, _context, _many):
        """Abort the transaction if the old jobs statement comes back."""
        if statement.startswith(JOBS_READ_MARKER):
            seen.append(statement)
            return "SELECT 1 / 0", ()
        return statement, params

    sa.event.listen(engine, "before_cursor_execute", fail_jobs_read, retval=True)
    try:
        await compute_family(session, task.org, task.name)
    finally:
        sa.event.remove(engine, "before_cursor_execute", fail_jobs_read)

    assert seen == []
    assert await session.scalar(sa.text("SHOW plan_cache_mode")) == "force_generic_plan"


async def test_projecting_one_lineage_matches_projecting_the_family(session, users):
    """For every job, its lineage's projection holds exactly the family projection's
    rows for those jobs, and the lineages together cover the family."""
    _benchmark_row, task, group = await _family(session)
    now = datetime.now(UTC)
    first_job, original = await _trial(session, group, task, reward=0.2)
    await _regrade(
        session, group, task, original, reward=0.6, status=RunStatus.SUCCEEDED, at=now
    )
    await _regrade(
        session,
        group,
        task,
        original,
        reward=None,
        status=RunStatus.FAILED,
        at=now + timedelta(minutes=1),
    )
    await _trial(session, group, task, reward=0.8, retry_of=first_job)
    _purged_job, purged = await _trial(session, group, task, reward=1.0)
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == purged.job_id)
        .values(purged_at=sa.func.now())
    )
    await _trial(session, group, task, reward=0.3)
    full = await compute_family(session, task.org, task.name)
    covered: set = set()
    for job in {row["job_id"] for row in full.outcomes.values()}:
        scope = await lineage_jobs(session, [job])
        part = await compute_family(session, task.org, task.name, scope)
        for table in ("outcomes", "grades", "jobs", "metric_values"):
            got, want = getattr(part, table), getattr(full, table)
            assert got == {key: want[key] for key in got}, table
        covered |= set(part.outcomes)
    assert covered == set(full.outcomes)


async def test_a_group_replacement_projects_the_execution_it_superseded(session, users):
    """A slot replacement names its predecessor only on its execution row; its lineage
    takes that job too, so the superseded run's row matches the family projection."""
    _benchmark_row, task, group = await _family(session)
    graded = await _replaced_slot(session, group, task, errored=True, reward=0.6)
    predecessor = await session.scalar(
        sa.select(RunGroupAttemptExecution.predecessor_job_id).where(
            RunGroupAttemptExecution.job_id == graded.job_id
        )
    )
    scope = await lineage_jobs(session, [graded.job_id])
    assert predecessor in scope
    full = await compute_family(session, task.org, task.name)
    part = await compute_family(session, task.org, task.name, scope)
    superseded = {k for k, row in full.outcomes.items() if row["job_id"] == predecessor}
    assert superseded
    assert {k: part.outcomes[k] for k in superseded} == {
        k: full.outcomes[k] for k in superseded
    }


async def test_start_up_reprojects_usage_holding_an_unstarted_receipt(session, users):
    """Usage stored before a never-started execution counted as no spend still lists
    that execution's empty receipt; the score worker's start re-projects the family
    once, and a second start finds nothing."""
    from test_leaderboard_usage import _failed_execution_payload

    from ge_api.services.score_projection import (
        project_queued,
        queue_unstarted_receipts,
    )

    _benchmark_row, task, group = await _family(session)
    graded = await _replaced_slot(
        session, group, task, errored=True, reward=0.6, tokens=(200, 160, 20), cost=2
    )
    predecessor = await session.scalar(
        sa.select(Trial)
        .join(RunGroupAttemptExecution, RunGroupAttemptExecution.job_id == Trial.job_id)
        .where(RunGroupAttemptExecution.attempt_number == 0)
    )
    predecessor.harbor_payload = _failed_execution_payload(None)
    await session.flush()
    await _commit(session)
    usage = (await _outcome(session, graded)).usage
    root_receipts = usage["usage_receipts"]
    assert [r["receipt_trial_id"] for r in root_receipts] == [str(graded.trial_id)]
    # The old rule kept the never-started execution as an empty receipt.
    empty = {
        "receipt_trial_id": str(predecessor.trial_id),
        "retained_metrics": predecessor.harbor_payload[RETAINED_METRICS_KEY],
        "source_input_tokens": None,
        "source_output_tokens": None,
        "source_cached_input_tokens": None,
        "source_cost_usd": None,
    }
    stale = {
        **usage,
        "usage_receipts": sorted(
            [*root_receipts, empty], key=lambda r: r["receipt_trial_id"]
        ),
    }
    await session.execute(
        sa.update(TrialOutcome)
        .where(TrialOutcome.trial_id == graded.trial_id)
        .values(usage=stale)
    )
    await project_queued(_sessions(session))
    repaired = (await _outcome(session, graded)).usage["usage_receipts"]
    assert [r["receipt_trial_id"] for r in repaired] == [str(graded.trial_id)]
    assert await queue_unstarted_receipts(_sessions(session)) == 0


async def test_two_commits_to_one_family_both_land(isolated_engine):
    """Two transactions writing runs of one task at once both project, in turn."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        benchmark, tasks = await _benchmark(seed, 1)
        group = await _group(seed, benchmark, tasks)
        await seed.commit()

    async def ingest(reward: float):
        """Write one run in its own transaction and commit it."""
        async with factory() as writer:
            _job, trial = await _trial(writer, group, tasks[0], reward=reward)
            await writer.commit()
            return trial

    trials = await asyncio.gather(ingest(0.3), ingest(0.6))
    async with factory() as check:
        stored = (
            await check.scalars(
                sa.select(TrialOutcome).where(
                    TrialOutcome.trial_id.in_([t.trial_id for t in trials])
                )
            )
        ).all()
        assert sorted(row.score_reward for row in stored) == [0.3, 0.6]
        assert all(row.eligible for row in stored)
        assert await _queued(check, tasks[0]) == []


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


async def test_stored_usage_lists_receipts_in_a_stable_order(session, users):
    """A run's receipts are stored sorted by trial id, so an unchanged family projects
    the same usage whatever order the database returns them in."""
    _benchmark_row, task, group = await _family(session)
    job, failed = await _trial(session, group, task, reward=None, failed=True)
    attempts = [failed]
    for _ in range(4):
        job, failed = await _trial(
            session, group, task, reward=None, failed=True, retry_of=job, member=False
        )
        attempts.append(failed)
    # Each failed attempt ran its agent first, so it records an agent window.
    for failed in attempts:
        failed.harbor_payload = {
            **failed.harbor_payload,
            "agent_execution": {
                "started_at": failed.started_at.isoformat(),
                "finished_at": failed.finished_at.isoformat(),
            },
        }
    await _trial(session, group, task, reward=0.5, retry_of=job, member=False)
    await project_family(session, task.org, task.name)
    stored = await session.scalars(
        sa.select(TrialOutcome.usage).where(TrialOutcome.task_name == task.name)
    )
    [usage] = [value for value in stored if value]
    receipts = [r["receipt_trial_id"] for r in usage["usage_receipts"]]
    assert len(receipts) == 6
    assert receipts == sorted(receipts)


async def test_a_family_whose_retained_usage_sums_an_earlier_attempt_is_queued_once(
    session, users
):
    """A run whose stored retained usage still sums an earlier attempt, as projected
    before 2026-11-03, queues its family at start-up; re-projected, it queues none."""
    from ge_api.services.score_projection import project_queued, queue_lineage_retained

    benchmark, tasks = await _benchmark(session, 2)
    group = await _group(session, benchmark, tasks)
    job, failed = await _trial(
        session, group, tasks[0], reward=None, failed=True, tokens=(100, 80, 10), cost=1
    )
    failed.harbor_payload = {
        **failed.harbor_payload,
        "agent_execution": {
            "started_at": failed.started_at.isoformat(),
            "finished_at": failed.finished_at.isoformat(),
        },
        RETAINED_METRICS_KEY: {"total_trajectories": 1, "known_prompt_tokens": 100},
    }
    _, counted = await _trial(
        session, group, tasks[0], reward=0.5, retry_of=job, member=False
    )
    counted.harbor_payload = {
        **counted.harbor_payload,
        RETAINED_METRICS_KEY: {"total_trajectories": 1, "known_prompt_tokens": 40},
    }
    await _trial(session, group, tasks[1], reward=1.0)
    await _commit(session)
    sessions = _sessions(session)
    stored = await _outcome(session, counted)
    assert stored.retained_known_prompt_tokens == 40
    assert await queue_lineage_retained(sessions) == 0
    # The older projector summed the earlier attempt's 100 prompt tokens in as well.
    await session.execute(
        sa.update(TrialOutcome)
        .where(TrialOutcome.trial_id == counted.trial_id)
        .values(retained_known_prompt_tokens=stored.retained_known_prompt_tokens + 100)
    )
    await _commit(session)
    await project_queued(sessions)
    assert (await _outcome(session, counted)).retained_known_prompt_tokens == 40
    assert await _queued(session, tasks[0]) == []
    assert await queue_lineage_retained(sessions) == 0


async def test_a_start_up_repair_projects_each_family_in_its_own_commit(
    session, users, monkeypatch
):
    """The start-up passes queue one family per commit, so no transaction projects them
    all: 70 families held one transaction for 7 minutes on 2026-11-03."""
    from ge_api.db.tables import Task

    benchmark, tasks = await _benchmark(session, 2)
    group = await _group(session, benchmark, tasks)
    for task in tasks:
        await _trial(session, group, task, reward=0.5)
    await _commit(session)
    held: list[set[tuple[str, str]]] = []
    project = score_projection.drain

    async def recording(drained, queued):
        held.append({(row.task_org, row.task_name) for row in queued})
        return await project(drained, queued)

    monkeypatch.setattr(score_projection, "drain", recording)
    stale = sa.select(Task.org, Task.name).where(
        Task.name.in_([task.name for task in tasks])
    )
    assert await score_projection._queue_families(_sessions(session), stale) == 2
    assert held == [{(task.org, task.name)} for task in tasks] or held == [
        {(task.org, task.name)} for task in reversed(tasks)
    ]
    assert [await _queued(session, task) for task in tasks] == [[], []]


async def test_a_lineage_whose_stored_retained_differs_only_in_coverage_is_queued(
    session, users
):
    """Stored retained usage that matches the counted receipt's tokens but not its
    inventory flag, as an earlier attempt's lineage left it, still queues the family."""
    from ge_api.services.score_projection import project_queued, queue_lineage_retained

    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks)
    job, failed = await _trial(
        session, group, tasks[0], reward=None, failed=True, tokens=(100, 80, 10), cost=1
    )
    failed.harbor_payload = {
        **failed.harbor_payload,
        "agent_execution": {
            "started_at": failed.started_at.isoformat(),
            "finished_at": failed.finished_at.isoformat(),
        },
    }
    _, counted = await _trial(
        session, group, tasks[0], reward=0.5, retry_of=job, member=False
    )
    counted.harbor_payload = {
        **counted.harbor_payload,
        RETAINED_METRICS_KEY: {"total_trajectories": 1, "known_prompt_tokens": 40},
    }
    await _commit(session)
    sessions = _sessions(session)
    original = (await _outcome(session, counted)).retained_missing_trajectory_inventory
    assert await queue_lineage_retained(sessions) == 0
    # The earlier attempt had no inventory, so the lineage summary was marked partial.
    await session.execute(
        sa.update(TrialOutcome)
        .where(TrialOutcome.trial_id == counted.trial_id)
        .values(retained_missing_trajectory_inventory=not original)
    )
    await _commit(session)
    await project_queued(sessions)
    repaired = await _outcome(session, counted)
    assert repaired.retained_missing_trajectory_inventory == original
    assert await queue_lineage_retained(sessions) == 0


async def test_a_lineage_whose_unknown_receipt_marked_it_partial_is_repaired(
    session, users
):
    """A started earlier launch with no trial is stored as a receipt with no id; the
    old rule summed it into the lineage's inventory, so start-up repairs that set."""
    from ge_api.services.score_projection import project_queued, queue_lineage_retained

    _benchmark_row, task, group = await _family(session)
    graded = await _replaced_slot(
        session, group, task, reward=0.6, tokens=(200, 160, 20), cost=2
    )
    graded.harbor_payload = {
        **graded.harbor_payload,
        RETAINED_METRICS_KEY: {"total_trajectories": 1, "known_prompt_tokens": 40},
    }
    await _commit(session)
    sessions = _sessions(session)
    stored = await _outcome(session, graded)
    original = stored.retained_missing_trajectory_inventory
    # As `usage_by_root` stored a started, trial-less launch under the old rule.
    unknown = {
        "receipt_trial_id": None,
        "retained_metrics": dict.fromkeys(
            stored.usage["usage_receipts"][0]["retained_metrics"]
        ),
        "source_input_tokens": None,
        "source_output_tokens": None,
        "source_cached_input_tokens": None,
        "source_cost_usd": None,
    }
    await session.execute(
        sa.update(TrialOutcome)
        .where(TrialOutcome.trial_id == graded.trial_id)
        .values(
            usage={
                **stored.usage,
                "usage_receipts": [*stored.usage["usage_receipts"], unknown],
            },
            retained_missing_trajectory_inventory=not original,
        )
    )
    await _commit(session)
    await project_queued(sessions)
    repaired = await _outcome(session, graded)
    assert repaired.retained_missing_trajectory_inventory == original
    assert await queue_lineage_retained(sessions) == 0


def _count_projections(monkeypatch):
    """Record each family `project_changes` is asked to project."""
    asked: list[tuple[str, str, object]] = []
    working = score_projection.project_changes

    async def counting(session, changes):
        """Note the changes, then project them as usual."""
        asked.extend(changes)
        return await working(session, changes)

    monkeypatch.setattr(score_projection, "project_changes", counting)
    return asked


async def test_a_family_with_stored_rows_but_no_trials_still_projects(session, users):
    """A family whose last trial went keeps its stored job rows until a projection
    clears them, so the no-data skip must still project it."""
    _benchmark_row, task, group = await _family(session)
    _job, trial = await _trial(session, group, task, reward=0.5)
    await _commit(session)
    stored = select_job_outcomes(task)
    assert await session.scalar(stored) == 1
    await session.execute(sa.delete(Trial).where(Trial.trial_id == trial.trial_id))
    await session.execute(sa.delete(ScoreRefreshQueue))
    await session.execute(
        sa.text("UPDATE tasks SET version = version + 1 WHERE task_id = :id"),
        {"id": task.task_id},
    )
    await _commit(session)
    assert await _queued(session, task) == []
    assert await session.scalar(stored) == 0


async def test_a_family_with_a_source_job_but_no_rows_still_projects(
    session, users, monkeypatch
):
    """A repair requeue of a family whose job has no trial and no stored row must
    project, so the zero-trial job row it lacks gets written."""
    _benchmark_row, task, group = await _family(session)
    _job, trial = await _trial(session, group, task, reward=0.5)
    await _commit(session)
    await session.execute(sa.delete(Trial).where(Trial.trial_id == trial.trial_id))
    await session.execute(sa.delete(JobOutcome))
    await session.execute(sa.delete(ScoreRefreshQueue))
    await _commit(session)
    asked = _count_projections(monkeypatch)
    await score_projection.requeue_families(session, [(task.org, task.name)])
    await _commit(session)
    assert {(org, name) for org, name, _job in asked} == {(task.org, task.name)}


async def test_a_queue_row_naming_a_job_is_never_skipped(session, users, monkeypatch):
    """A row naming a job projects even for a family with no trial or Harbor job, as
    the drain follows that job's campaign cells and comparisons."""
    _benchmark_row, task, group = await _family(session)
    job, trial = await _trial(session, group, task, reward=0.5)
    await _commit(session)
    await session.execute(sa.delete(Trial).where(Trial.trial_id == trial.trial_id))
    await session.execute(sa.delete(JobOutcome))
    await session.execute(sa.delete(ScoreRefreshQueue))
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job.job_id)
        .values(kind="trial_analyze")
    )
    await session.execute(
        sa.insert(ScoreRefreshQueue).values(
            task_org=task.org, task_name=task.name, job_id=job.job_id
        )
    )
    asked = _count_projections(monkeypatch)
    await _commit(session)
    assert set(asked) == {(task.org, task.name, job.job_id)}


def select_job_outcomes(task):
    """The summed trial counts of the stored job rows of `task`'s family."""
    return (
        sa.select(sa.func.coalesce(sa.func.sum(JobOutcome.trial_count), 0))
        .select_from(JobOutcome)
        .where(JobOutcome.task_org == task.org, JobOutcome.task_name == task.name)
    )


async def test_a_task_commit_projects_only_the_family_holding_a_trial(
    session, users, monkeypatch
):
    """Three families change in one commit and one holds a trial: only it projects,
    and the other two leave no queue row."""
    benchmark, tasks = await _benchmark(session, 3)
    group = await _group(session, benchmark, tasks[:1])
    await _trial(session, group, tasks[0], reward=0.5)
    asked = _count_projections(monkeypatch)
    await _commit(session)
    assert {(org, name) for org, name, _job in asked} == {(tasks[0].org, tasks[0].name)}
    for task in tasks:
        assert await _queued(session, task) == []


async def test_a_bulk_publish_of_families_without_trials_projects_nothing(
    session, users, monkeypatch
):
    """Fifty new task families, none holding a trial, are never projected and leave
    no queue rows."""
    _benchmark_row, tasks = await _benchmark(session, 50)
    asked = _count_projections(monkeypatch)
    await _commit(session)
    assert asked == []
    left = await session.scalar(
        sa.select(sa.func.count())
        .select_from(ScoreRefreshQueue)
        .where(ScoreRefreshQueue.task_name.in_([task.name for task in tasks]))
    )
    assert left == 0


async def test_unchanged_projection_keeps_its_computed_values(client, session, users):
    """Family and lineage reprojections retain the values computed for their scope."""
    dataset_id, tasks = await _route_benchmark(session, count=1)
    job_ids = []
    for index in range(20):
        request = _request(dataset_id, tasks, key=f"agent5-projection-witness-{index}")
        request["run"]["n_attempts"] = 1
        response = await client.post("/run-groups", json=request, headers=as_user(USER))
        assert response.status_code == 202, response.text
        job_id = UUID(response.json()["children"][0]["job_id"])
        job_ids.append(job_id)
        trial_id = uuid4()
        rewards = {"reward": 1.0, **{f"quality_{n}": 0.5 for n in range(21)}}
        result = _trial_result(trial_id, usage=412, rewards=rewards)
        await ingest_job_result(
            session,
            job_id,
            {"id": str(uuid4()), "n_total_trials": 1, "trial_results": [result]},
            submitted_by=USER,
            _task_id_overrides={trial_id: tasks[0].task_id},
        )
        job = await session.get(JobSubmission, job_id)
        assert job is not None
        job.status = RunStatus.SUCCEEDED
    await session.flush()
    await drain_score_queue(session, rebuild=False)
    task = tasks[0]
    initial = await project_family(session, task.org, task.name)
    assert all((initial.outcomes, initial.grades, initial.jobs, initial.metric_values))
    print(
        f"TIMED_ROWS outcomes={len(initial.outcomes)} grades={len(initial.grades)} "
        f"jobs={len(initial.jobs)} metric_values={len(initial.metric_values)}",
        flush=True,
    )
    assert len(initial.outcomes) == 20
    scope = await lineage_jobs(session, [job_ids[0]])
    assert job_ids[0] in scope
    for label, jobs in (("family", None), ("lineage", scope)):
        timings = []
        for _ in range(3):
            started = perf_counter()
            await project_family(session, task.org, task.name, jobs)
            timings.append((perf_counter() - started) * 1000)
        print(f"WARM scope={label} elapsed_ms={timings}", flush=True)
    await session.execute(sa.delete(ScoreRefreshQueue))
    assert await projection_differences(session, [(task.org, task.name)]) == ([], 0)


async def _projection_versions(session, trial_ids, job_ids):
    """Read each stored row's business values and Postgres tuple-version markers."""
    specs = (
        ("trial_outcomes", ("trial_id",), "trial_id", trial_ids),
        ("trial_grades", ("grade_trial_id",), "grade_trial_id", trial_ids),
        ("trial_metric_values", ("trial_id", "metric_key"), "trial_id", trial_ids),
        ("job_outcomes", ("job_id", "task_org", "task_name"), "job_id", job_ids),
    )
    versions = {}
    for table, keys, lookup, ids in specs:
        key_sql = ", ".join(f"t.{key}" for key in keys)
        query = sa.text(
            f"SELECT {key_sql}, t.xmin::text, t.xmax::text, "
            f"to_jsonb(t) - 'projected_at' FROM {table} t "
            f"WHERE t.{lookup} = ANY(:ids)"
        ).bindparams(sa.bindparam("ids", type_=sa.ARRAY(sa.Uuid)))
        found = (await session.execute(query, {"ids": ids})).all()
        versions[table] = {
            tuple(row[: len(keys)]): tuple(row[len(keys) :]) for row in found
        }
    return versions


@pytest.mark.parametrize("scope", ["family", "lineage"])
async def test_unchanged_score_drain_preserves_row_versions(isolated_engine, scope):
    """A committed score ask changes only one outcome version per affected job."""
    from ge_api.services.payload_patch import patch_payload

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        benchmark, tasks = await _benchmark(seed, 1)
        group = await _group(seed, benchmark, tasks)
        jobs_and_trials = [
            await _trial(seed, group, tasks[0], reward=0.5) for _ in range(2)
        ]
        job, first = jobs_and_trials[0]
        sibling = Trial(
            trial_id=uuid4(),
            job_id=job.job_id,
            trial_name=f"trial-{uuid4().hex[:8]}",
            started_at=first.started_at,
            finished_at=first.finished_at,
            task_id=first.task_id,
            task_name=first.task_name,
            task_digest=first.task_digest,
            agent_name=first.agent_name,
            model_name=first.model_name,
            model_provider=first.model_provider,
            evaluation_config=first.evaluation_config,
            evaluation_config_digest=first.evaluation_config_digest,
            submitted_by=first.submitted_by,
            credential_source=first.credential_source,
            harbor_payload=dict(first.harbor_payload),
        )
        seed.add(sibling)
        seed.add(TrialReward(trial_id=sibling.trial_id, dimension="reward", value=0.5))
        await seed.execute(
            sa.update(Job)
            .where(Job.job_id == job.job_id)
            .values(n_total_trials=2, n_completed_trials=2)
        )
        await seed.commit()
        await seed.execute(
            sa.update(TrialOutcome)
            .where(TrialOutcome.trial_id == first.trial_id)
            .values(
                projected_at=sa.func.clock_timestamp() - sa.text("interval '2 days'")
            )
        )
        await seed.execute(
            sa.update(TrialOutcome)
            .where(TrialOutcome.trial_id == sibling.trial_id)
            .values(
                projected_at=sa.func.clock_timestamp() - sa.text("interval '1 day'")
            )
        )
        await seed.commit()
    job_ids = [job.job_id for job, _ in jobs_and_trials]
    trial_to_job = {trial.trial_id: job.job_id for job, trial in jobs_and_trials}
    trial_to_job[sibling.trial_id] = job_ids[0]
    trial_ids = list(trial_to_job)
    maxima = (
        sa.select(TrialOutcome.job_id, sa.func.max(TrialOutcome.projected_at))
        .where(TrialOutcome.job_id.in_(job_ids))
        .group_by(TrialOutcome.job_id)
    )
    async with factory() as reader:
        before = await _projection_versions(reader, trial_ids, job_ids)
        before_maxima = {
            job_id: value for job_id, value in (await reader.execute(maxima))
        }
        sibling_time = await reader.scalar(
            sa.select(TrialOutcome.projected_at).where(
                TrialOutcome.trial_id == sibling.trial_id
            )
        )
        first_time = await reader.scalar(
            sa.select(TrialOutcome.projected_at).where(
                TrialOutcome.trial_id == first.trial_id
            )
        )
        asks_before = set(await reader.scalars(sa.select(RunListAsk.ask_id)))
    assert all(before.values()), {table: len(rows) for table, rows in before.items()}
    assert (
        sibling_time is not None
        and first_time is not None
        and sibling_time > first_time
    )
    assert before_maxima[job_ids[0]] == sibling_time
    async with factory() as writer:
        if scope == "family":
            await score_projection.requeue_families(
                writer, [(tasks[0].org, tasks[0].name)]
            )
        else:
            trial = await writer.get(Trial, jobs_and_trials[0][1].trial_id)
            assert trial is not None
            await patch_payload(writer, trial, {"_ge_reasoning_efforts": ["medium"]})
        await writer.commit()
    async with factory() as reader:
        after = await _projection_versions(reader, trial_ids, job_ids)
        after_maxima = {
            job_id: value for job_id, value in (await reader.execute(maxima))
        }
        asks_after = set(await reader.scalars(sa.select(RunListAsk.ask_id)))
    for table in before:
        assert before[table].keys() == after[table].keys(), (scope, table, "row keys")
        for key in before[table]:
            assert before[table][key][2] == after[table][key][2], (scope, table, key)
    changed = {
        table: [
            key
            for key in before[table]
            if before[table][key][:2] != after[table][key][:2]
        ]
        for table in before
    }
    print(f"VERSION_WITNESS scope={scope} changed={changed}", flush=True)
    for table in ("trial_grades", "trial_metric_values", "job_outcomes"):
        assert changed[table] == [], (scope, table, changed[table])
    changed_trials = [key[0] for key in changed["trial_outcomes"]]
    expected_jobs = set(job_ids if scope == "family" else job_ids[:1])
    assert len(changed_trials) == len(expected_jobs)
    assert {trial_to_job[trial] for trial in changed_trials} == expected_jobs
    for trial_id in changed_trials:
        assert (
            before["trial_outcomes"][(trial_id,)][0]
            != after["trial_outcomes"][(trial_id,)][0]
        )
    if scope == "family":
        assert asks_after == asks_before
    print(f"VERSION_ASSERTIONS_CONFIRMED scope={scope}", flush=True)
    for job_id in expected_jobs:
        assert after_maxima[job_id] > before_maxima[job_id], (scope, job_id)
    for job_id in set(job_ids) - expected_jobs:
        assert after_maxima[job_id] == before_maxima[job_id], (scope, job_id)


async def test_changed_and_removed_rewards_preserve_the_other_jobs_projection(
    session, users
):
    """Reprojection updates and removes changed rows while keeping sibling rows."""
    _benchmark_row, task, group = await _family(session)
    first_job, first = await _trial(session, group, task, reward=0.5)
    _second_job, second = await _trial(session, group, task, reward=0.75)
    await project_family(session, task.org, task.name)
    job_reward = sa.select(JobOutcome.best_display_reward).where(
        JobOutcome.job_id == first_job.job_id,
        JobOutcome.task_org == task.org,
        JobOutcome.task_name == task.name,
    )
    assert await session.scalar(job_reward) == 0.5
    sibling_at = await session.scalar(
        sa.select(TrialOutcome.projected_at).where(
            TrialOutcome.trial_id == second.trial_id
        )
    )
    reward = await session.get(TrialReward, (first.trial_id, "reward"))
    assert reward is not None
    reward.value = 0.25
    await session.flush()
    await project_family(session, task.org, task.name)
    assert (await _outcome(session, first)).score_reward == 0.25
    assert (await _outcome(session, second)).score_reward == 0.75
    print("TRIAL_REWARD_UPDATE_CONFIRMED", flush=True)
    assert await session.scalar(job_reward) == 0.25
    await session.delete(reward)
    await session.flush()
    await project_family(session, task.org, task.name)
    await session.execute(sa.delete(ScoreRefreshQueue))
    assert await projection_differences(session, [(task.org, task.name)]) == ([], 0)
    assert await session.get(TrialGrade, first.trial_id) is None
    assert (await _outcome(session, first)).score_reward is None
    assert await session.scalar(job_reward) is None
    assert (await _outcome(session, second)).projected_at == sibling_at
