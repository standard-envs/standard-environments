"""Source writes queue their task family for re-projection in the same transaction."""

from collections import Counter
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import (
    OWNER,
    STRANGER,
    _benchmark,
    _group,
    _trial,
)

from ge_api.db.tables import (
    JobSubmission,
    ScoreRefreshQueue,
    TaskShare,
    Trial,
    TrialCriterionResult,
    TrialMetricProjection,
    TrialReward,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_core.models.trial import RewardStatus
from ge_core.ports.runner import RunStatus


async def _queued(session) -> Counter[tuple[str, str]]:
    """How many queued changes each family has."""
    rows = await session.execute(
        sa.select(ScoreRefreshQueue.task_org, ScoreRefreshQueue.task_name)
    )
    return Counter(tuple(row) for row in rows.all())


async def _queued_rows(session) -> list[tuple[str, str, UUID | None, bool]]:
    """Every queued change: family, job (None for the family) and whether an insert
    queued it."""
    rows = await session.execute(
        sa.select(
            ScoreRefreshQueue.task_org,
            ScoreRefreshQueue.task_name,
            ScoreRefreshQueue.job_id,
            ScoreRefreshQueue.queued_by_insert,
        )
    )
    return [(r.task_org, r.task_name, r.job_id, r.queued_by_insert) for r in rows]


async def _seeded(session):
    """One graded run of one task, then an empty queue."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks)
    job, trial = await _trial(session, group, tasks[0], reward=0.5)
    await session.execute(sa.delete(ScoreRefreshQueue))
    return tasks[0], group, job, trial


async def test_trial_insert_queues_its_family_and_rollback_leaves_nothing(
    session, users
):
    """The queue row is part of the writing transaction."""
    task, group, *_ = await _seeded(session)
    savepoint = await session.begin_nested()
    await _trial(session, group, task, reward=1.0)
    assert set(await _queued(session)) == {(task.org, task.name)}
    await savepoint.rollback()
    assert await _queued(session) == {}
    await _trial(session, group, task, reward=1.0)
    assert set(await _queued(session)) == {(task.org, task.name)}


async def test_status_update_queues_and_progress_update_does_not(session, users):
    """Only columns the projection reads queue a family on UPDATE."""
    task, _group_row, job, _trial_row = await _seeded(session)
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job.job_id)
        .values(wait_reason="capacity")
    )
    assert await _queued(session) == {}
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job.job_id)
        .values(status=RunStatus.FAILED)
    )
    assert set(await _queued(session)) == {(task.org, task.name)}


async def test_regrade_and_each_later_change_append_a_queue_row(session, users):
    """A regrade queues the family it grades, and every later write adds a row, so
    a projector that read the earlier rows leaves the new one queued."""
    task, group, _job, trial = await _seeded(session)
    regrade, regrade_trial = await _trial(
        session, group, task, reward=None, member=False
    )
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == regrade.job_id)
        .values(retry_of_trial_id=trial.trial_id)
    )
    first = (await _queued(session))[(task.org, task.name)]
    session.add(
        TrialReward(
            trial_id=regrade_trial.trial_id,
            dimension="reward",
            value=None,
            status=RewardStatus.ERRORED,
            error="judge timed out",
            kind="aggregate",
            attempts=3,
        )
    )
    await session.flush()
    assert (await _queued(session))[(task.org, task.name)] == first + 1


async def test_purge_and_reward_change_queue_the_family(session, users):
    """A purge and an in-place reward rewrite both change what a run counts."""
    task, _group_row, job, trial = await _seeded(session)
    await session.execute(
        sa.update(TrialReward)
        .where(TrialReward.trial_id == trial.trial_id)
        .values(value=0.75)
    )
    assert (task.org, task.name) in await _queued(session)
    await session.execute(sa.delete(ScoreRefreshQueue))
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job.job_id)
        .values(purged_at=sa.func.now())
    )
    assert (task.org, task.name) in await _queued(session)


async def test_unrelated_task_column_and_other_family_queue_nothing(session, users):
    """A title edit and another family's write leave this family alone."""
    task, *_ = await _seeded(session)
    await session.execute(
        sa.text("UPDATE tasks SET title = 'renamed' WHERE task_id = :task"),
        {"task": task.task_id},
    )
    assert await _queued(session) == {}
    _other_benchmark, others = await _benchmark(session, 1)
    queued = await _queued(session)
    assert (task.org, task.name) not in queued
    assert (others[0].org, others[0].name) in queued


@pytest.mark.parametrize("table", ["trials", "trial_rewards"])
async def test_delete_queues_the_family(session, users, table):
    """Removing a trial or its grade re-projects the family it belonged to."""
    task, _group_row, _job, trial = await _seeded(session)
    model = Trial if table == "trials" else TrialReward
    await session.execute(sa.delete(model).where(model.trial_id == trial.trial_id))
    assert (task.org, task.name) in await _queued(session)


async def test_two_open_writers_queue_one_family_without_waiting(engine):
    """Writers only append, so a second transaction never waits on the first's row
    (an upsert per family would block it until the first commits)."""
    family = {"org": "concurrent-org", "name": f"family-{uuid4().hex[:6]}"}
    insert = sa.text(
        "INSERT INTO score_refresh_queue(task_org, task_name) VALUES (:org, :name)"
    )
    async with engine.connect() as first, engine.connect() as second:
        await first.begin()
        await second.begin()
        await first.execute(insert, family)
        await second.execute(sa.text("SET LOCAL lock_timeout = '1s'"))
        await second.execute(insert, family)
        await first.rollback()
        await second.rollback()


async def test_trace_projection_and_criterion_writes_queue_the_family(session, users):
    """Metric values read both tables, so inserts, real edits and deletes queue."""
    task, _group_row, _job, trial = await _seeded(session)
    projection = TrialMetricProjection(
        trial_id=trial.trial_id,
        source_revision="rev",
        extractor_version=4,
        document={"trace_status": "unavailable"},
    )
    session.add(projection)
    await session.flush()
    assert set(await _queued(session)) == {(task.org, task.name)}
    await session.execute(sa.delete(ScoreRefreshQueue))
    await session.execute(
        sa.update(TrialMetricProjection)
        .where(TrialMetricProjection.trial_id == trial.trial_id)
        .values(document={"trace_status": "available"})
    )
    assert set(await _queued(session)) == {(task.org, task.name)}
    await session.execute(sa.delete(ScoreRefreshQueue))
    criterion = TrialCriterionResult(
        trial_id=trial.trial_id,
        dimension="reward",
        criterion_id="c1",
        score=1.0,
        passed=True,
        status="scored",
    )
    session.add(criterion)
    await session.flush()
    assert set(await _queued(session)) == {(task.org, task.name)}
    await session.execute(sa.delete(ScoreRefreshQueue))
    await session.execute(
        sa.update(TrialCriterionResult)
        .where(TrialCriterionResult.criterion_id == "c1")
        .values(reasoning="only the explanation changed")
    )
    assert await _queued(session) == {}
    await session.execute(
        sa.delete(TrialCriterionResult).where(TrialCriterionResult.criterion_id == "c1")
    )
    assert set(await _queued(session)) == {(task.org, task.name)}


@pytest.mark.parametrize(
    ("table", "values"),
    [
        (Trial, {"agent_name": "grok-build"}),
        (Trial, {"artifacts_digest": "sha256:" + "a" * 64}),
        (JobSubmission, {"output_dir": "gs://bucket/jobs/elsewhere"}),
    ],
)
async def test_columns_the_stored_metric_values_read_queue_on_update(
    session, users, table, values
):
    """Tool classes read agent_name and a trace's revision reads the digest and dir."""
    task, _group_row, job, trial = await _seeded(session)
    key = table.trial_id if table is Trial else table.job_id
    await session.execute(
        sa.update(table)
        .where(key == (trial.trial_id if table is Trial else job.job_id))
        .values(**values)
    )
    assert set(await _queued(session)) == {(task.org, task.name)}


async def test_a_trial_joining_a_job_queues_every_family_in_that_job(session, users):
    """A job's trial count decides whether job-wide gateway usage is a trial's own,
    so a trial added to (or removed from) a job re-queues the job's other families."""
    benchmark, tasks = await _benchmark(session, 2)
    group = await _group(session, benchmark, tasks)
    job, trial = await _trial(session, group, tasks[0], reward=0.5)
    await session.execute(sa.delete(ScoreRefreshQueue))
    other = Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        trial_name=f"trial-{uuid4().hex[:8]}",
        task_id=tasks[1].task_id,
        task_name=tasks[1].name,
        task_digest=tasks[1].digest,
        agent_name="codex",
        model_name=trial.model_name,
        model_provider="openai",
        submitted_by=trial.submitted_by,
        credential_source=trial.credential_source,
        harbor_payload={},
    )
    session.add(other)
    await session.flush()
    families = {(t.org, t.name) for t in tasks}
    assert set(await _queued(session)) == families
    await session.execute(sa.delete(ScoreRefreshQueue))
    await session.execute(sa.delete(Trial).where(Trial.trial_id == other.trial_id))
    assert set(await _queued(session)) == families


async def test_a_task_share_grant_and_revoke_queue_the_family_but_can_edit_does_not(
    session, users
):
    """A share row decides who may read the family's runs, so its insert and delete
    queue the family; `can_edit` decides nothing a viewer reads."""
    task, *_ = await _seeded(session)
    mine = TaskShare.task_id == task.task_id
    session.add(TaskShare(task_id=task.task_id, user_id=STRANGER, granted_by=OWNER))
    await session.flush()
    assert await _queued_rows(session) == [(task.org, task.name, None, True)]
    await session.execute(sa.delete(ScoreRefreshQueue))
    await session.execute(sa.update(TaskShare).where(mine).values(can_edit=True))
    assert await _queued_rows(session) == []
    await session.execute(sa.delete(TaskShare).where(mine))
    assert await _queued_rows(session) == [(task.org, task.name, None, False)]


async def test_a_benchmark_share_grant_queues_each_member_family_and_a_revoke_none(
    session, users
):
    """A benchmark share's insert queues each member's family; `can_edit` and a delete
    queue none, since a viewer who loses a member reads the live page."""
    benchmark, tasks = await _benchmark(session, 2)
    await session.execute(sa.delete(ScoreRefreshQueue))
    mine = CustomBenchmarkShare.benchmark_id == benchmark.benchmark_id
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id, user_id=STRANGER, granted_by=OWNER
        )
    )
    await session.flush()
    assert set(await _queued_rows(session)) == {
        (task.org, task.name, None, True) for task in tasks
    }
    await session.execute(sa.delete(ScoreRefreshQueue))
    await session.execute(
        sa.update(CustomBenchmarkShare).where(mine).values(can_edit=True)
    )
    assert await _queued_rows(session) == []
    await session.execute(sa.delete(CustomBenchmarkShare).where(mine))
    assert await _queued_rows(session) == []


async def test_a_publish_queues_each_member_family_as_added_and_an_unpublish_nothing(
    session, users
):
    """A publish only adds readers, so its rows wait for the drain like an insert's; an
    unpublish queues nothing, since the stored page's read check covers it."""
    benchmark, tasks = await _benchmark(session, 2)
    await session.execute(sa.delete(ScoreRefreshQueue))
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    benchmark.published_by = users["admin"]
    await session.flush()
    assert set(await _queued_rows(session)) == {
        (task.org, task.name, None, True) for task in tasks
    }
    await session.execute(sa.delete(ScoreRefreshQueue))
    benchmark.visibility = "private"
    benchmark.published_at = None
    benchmark.published_by = None
    await session.flush()
    assert await _queued_rows(session) == []
