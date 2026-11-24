"""A member edit stops the work of the campaign tiles it removes.

Covers each queued attempt and pending retry, the Batch handle's view of a
started or stopping agent, and the race with a retry being queued.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from run_groups_api_support import USER
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_campaign_cells import (
    RETRYABLE,
    _finish,
    _fresh_campaign,
    _land,
    _replacement,
    _trial,
)
from test_campaigns_api import _cells, _other_run, _range
from test_campaigns_custom_api import _community, _seed_committed, _start
from test_campaigns_member_edits import _order, _tiles
from test_round_completion_api import OTHER

from ge_api.db.tables import (
    JobSubmission,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    RunnerHandle,
)
from ge_api.deps import get_session
from ge_api.services.campaign_reconcile import reconcile_campaigns
from ge_api.services.run_group_retries import schedule_automatic_run_group_retries
from ge_api.testing import as_user
from ge_core.gcp_batch.handle import BatchPhase, GcpBatchHandle, PhaseRecord
from ge_core.ports.runner import RunStatus


async def test_a_removed_claimed_tasks_run_lands_without_a_tile(
    client, session, users, fake_catalogs
) -> None:
    """A claimed task's tile leaves with its member while its run keeps running, and the
    run landing later finishes nothing on the campaign."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    job_id = (await _cells(session, started["campaign_id"]))[0].job_id
    job = await session.get(JobSubmission, job_id)
    assert job is not None
    # A reference makes the RUNNING job a started one, which the edit must leave be.
    job.status, job.external_ref = RunStatus.RUNNING, "started"
    await session.commit()
    await _order(client, benchmark_id, tasks[1:], tasks)

    assert await _stamped(session, {job_id}) == set()
    await _land(session, await session.get(JobSubmission, job_id), reward=1.0)

    assert await _tiles(session, started["campaign_id"]) == [
        (0, tasks[1], "claimed"),
        (1, tasks[2], "open"),
    ]
    campaign = await _fresh_campaign(session, started)
    assert (campaign.task_total, campaign.finished_count) == (2, 0)


async def test_removing_a_claimed_task_cancels_its_pledged_job(
    client, session, users, fake_catalogs
) -> None:
    """A filling campaign's claimed task an admin removes has its held job cancelled, so
    the campaign firing never starts it; the claim that stays keeps its job."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    removed, kept = [
        cell.job_id for cell in await _cells(session, started["campaign_id"])
    ][:2]

    await _order(client, benchmark_id, tasks[1:], tasks)

    assert (await _fresh_campaign(session, started)).status == "filling"
    cancels = dict(
        (
            await session.execute(
                sa.select(JobSubmission.job_id, JobSubmission.cancel_requested_at)
                .where(JobSubmission.job_id.in_([removed, kept]))
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    assert cancels[removed] is not None
    assert cancels[kept] is None


async def _stamped(session, job_ids) -> set[UUID]:
    """Those of *job_ids* asked to stop, read fresh."""
    return set(
        await session.scalars(
            sa.select(JobSubmission.job_id)
            .where(
                JobSubmission.job_id.in_(job_ids),
                JobSubmission.cancel_requested_at.is_not(None),
            )
            .execution_options(populate_existing=True)
        )
    )


async def _task_jobs(session, started: dict, task_id: UUID) -> set[UUID]:
    """The current job of each attempt slot the start's group holds for *task_id*."""
    return set(
        await session.scalars(
            sa.select(RunGroupAttemptCurrentExecution.job_id)
            .join(
                RunGroupAttemptSlot,
                RunGroupAttemptSlot.slot_id == RunGroupAttemptCurrentExecution.slot_id,
            )
            .where(
                RunGroupAttemptSlot.group_id == UUID(started["group_id"]),
                RunGroupAttemptSlot.task_id == task_id,
            )
            .execution_options(populate_existing=True)
        )
    )


async def test_removing_a_claimed_task_cancels_every_attempt_it_queued(
    client, session, users, fake_catalogs
) -> None:
    """A two-attempt start runs both in one job, and its automatic retry queues one job
    per attempt while the tile names one; removing the task cancels both."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, {**run, "n_attempts": 2})
    [shared] = await _task_jobs(session, started, tasks[0])
    job = await session.get(JobSubmission, shared)
    assert job is not None
    failed = [
        await _trial(session, job, reward=None, exception="RateLimitError")
        for _ in range(2)
    ]
    await _finish(session, job, RunStatus.FAILED, **RETRYABLE)
    for trial in failed:
        await _replacement(session, job, trial)
    removed = await _task_jobs(session, started, tasks[0])
    kept = await _task_jobs(session, started, tasks[1])
    assert len(removed) == 2

    await _order(client, benchmark_id, tasks[1:], tasks)

    assert await _stamped(session, removed | kept) == removed


def _batch_handle(state: str, running_at: datetime | None = None) -> str:
    """A GCP Batch handle whose one agent VM is in *state*, since *running_at*."""
    return GcpBatchHandle(
        job_id=uuid4(),
        project="p",
        region="us-east1",
        bucket="b",
        phase=BatchPhase.AGENT,
        agent=PhaseRecord(job_name="ge-x-agent", state=state, running_at=running_at),
    ).model_dump_json()


async def test_removing_a_task_spares_a_started_run_and_stops_a_waiting_one(
    client, session, users, fake_catalogs
) -> None:
    """Of two tasks dropped together, the job admitted but still waiting for Batch
    capacity stops; the one whose agent runs keeps going and lands without a tile."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    waiting_id, running_id = [
        cell.job_id for cell in await _cells(session, started["campaign_id"])
    ][:2]
    waiting = await session.get(JobSubmission, waiting_id)
    running = await session.get(JobSubmission, running_id)
    assert waiting is not None and running is not None
    for job, state in ((waiting, "SCHEDULED"), (running, "RUNNING")):
        job.status, job.environment = RunStatus.RUNNING, "gcpbatch"
        job.external_ref = _batch_handle(state)
    await session.commit()

    await _order(client, benchmark_id, tasks[2:], tasks)

    assert await _stamped(session, {waiting_id}) == {waiting_id}
    assert await _stamped(session, {running_id}) == set()
    await _land(session, await session.get(JobSubmission, running_id), reward=1.0)
    assert (await _fresh_campaign(session, started)).finished_count == 0


async def test_removing_a_task_whose_job_awaits_its_retry_cancels_the_retry(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """A removed task's failed job the automatic scheduler has not decided on is asked
    to stop, so no replacement runs, and the edit asks for its run's end at once."""
    from ge_api.services import run_ends

    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    [failed] = await _task_jobs(session, started, tasks[0])
    job = await session.get(JobSubmission, failed)
    assert job is not None
    await _finish(session, job, RunStatus.FAILED, **RETRYABLE)
    asked: set[UUID] = set()
    ask = run_ends.ask_after_retry_decisions

    async def recorded(session, jobs) -> None:
        """Note the jobs whose run end is asked, then ask."""
        asked.update(jobs)
        await ask(session, jobs)

    monkeypatch.setattr(run_ends, "ask_after_retry_decisions", recorded)

    await _order(client, benchmark_id, tasks[1:], tasks)

    assert await _stamped(session, [failed]) == {failed}
    assert failed in asked


async def test_removing_a_reopened_task_cancels_the_retry_its_group_queued(
    client, session, users, fake_catalogs
) -> None:
    """A task its group's retry re-queued after the campaign gave it back has no tile
    group, so the edit finds the retry through the campaign's group by task id."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    group_id = UUID(started["group_id"])
    [failed] = await _task_jobs(session, started, tasks[0])
    job = await session.get(JobSubmission, failed)
    assert job is not None
    await _finish(session, job, RunStatus.FAILED, **RETRYABLE)
    await session.execute(
        sa.update(RunGroupAttemptExecution)
        .where(RunGroupAttemptExecution.job_id == failed)
        .values(
            automatic_retry_decision="retry_count_exhausted",
            automatic_retry_evaluated_at=datetime.now(UTC),
        )
    )
    await session.commit()
    await reconcile_campaigns(session)
    assert (await _cells(session, started["campaign_id"]))[0].state == "open"
    retried = await client.post(
        f"/run-groups/{group_id}/retry",
        headers=as_user(USER),
        json={"idempotency_key": "reopened-retry", "max_replacements": 2},
    )
    assert retried.status_code == 202, retried.text
    [replacement] = await _task_jobs(session, started, tasks[0])

    await _order(client, benchmark_id, tasks[1:], tasks)

    assert await _stamped(session, {replacement}) == {replacement}


async def test_removing_a_task_spares_an_agent_the_durable_handle_shows_running(
    client, session, users, fake_catalogs
) -> None:
    """Batch stores a RUNNING agent before the worker projects its reference, so the
    edit reads the durable handle and lets that run finish."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    job_id = (await _cells(session, started["campaign_id"]))[0].job_id
    job = await session.get(JobSubmission, job_id)
    assert job is not None
    job.status, job.environment = RunStatus.RUNNING, "gcpbatch"
    job.external_ref = _batch_handle("SCHEDULED")
    session.add(
        RunnerHandle(
            job_id=job_id, provider="gcpbatch", handle=_batch_handle("RUNNING")
        )
    )
    await session.commit()

    await _order(client, benchmark_id, tasks[1:], tasks)

    assert await _stamped(session, {job_id}) == set()


def _grader_handle(state: str = "RUNNING") -> str:
    """A GCP Batch handle whose job has moved to its grader, in *state*."""
    return GcpBatchHandle(
        job_id=uuid4(),
        project="p",
        region="us-east1",
        bucket="b",
        phase=BatchPhase.GRADER,
        agent=PhaseRecord(job_name="ge-x-agent", state="SUCCEEDED"),
        grader=PhaseRecord(job_name="ge-x-grader", state=state),
    ).model_dump_json()


async def test_removing_a_task_spares_a_grader_the_durable_handle_shows_running(
    client, session, users, fake_catalogs
) -> None:
    """A Batch job that moved to its grader stores that handle before the reference, so
    removing the task spares a score already being graded."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    job_id = (await _cells(session, started["campaign_id"]))[0].job_id
    job = await session.get(JobSubmission, job_id)
    assert job is not None
    job.status, job.environment, job.external_ref = RunStatus.RUNNING, "gcpbatch", None
    session.add(
        RunnerHandle(job_id=job_id, provider="gcpbatch", handle=_grader_handle())
    )
    await session.commit()

    await _order(client, benchmark_id, tasks[1:], tasks)

    assert await _stamped(session, {job_id}) == set()


async def test_removing_a_task_stops_an_agent_batch_is_cancelling(
    client, session, users, fake_catalogs
) -> None:
    """Batch cancels a stalled placement and places another, so a durable handle that is
    stopping is not a started run; the edit stops the replacement before it launches."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    job_id = (await _cells(session, started["campaign_id"]))[0].job_id
    job = await session.get(JobSubmission, job_id)
    assert job is not None
    job.status, job.environment = RunStatus.RUNNING, "gcpbatch"
    job.external_ref = _batch_handle("SCHEDULED")
    session.add(
        RunnerHandle(
            job_id=job_id,
            provider="gcpbatch",
            handle=_batch_handle("CANCELLATION_IN_PROGRESS"),
        )
    )
    await session.commit()

    await _order(client, benchmark_id, tasks[1:], tasks)

    assert await _stamped(session, {job_id}) == {job_id}


async def test_removing_a_task_spares_a_grader_batch_is_replacing(
    client, session, users, fake_catalogs
) -> None:
    """Batch cancels a stalled grader placement and places another once the agent has
    finished, so the edit leaves the trial to be graded."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    job_id = (await _cells(session, started["campaign_id"]))[0].job_id
    job = await session.get(JobSubmission, job_id)
    assert job is not None
    job.status, job.environment, job.external_ref = RunStatus.RUNNING, "gcpbatch", None
    session.add(
        RunnerHandle(
            job_id=job_id,
            provider="gcpbatch",
            handle=_grader_handle("CANCELLATION_IN_PROGRESS"),
        )
    )
    await session.commit()

    await _order(client, benchmark_id, tasks[1:], tasks)

    assert await _stamped(session, {job_id}) == set()


async def test_removing_a_task_stops_an_agent_batch_is_replacing_after_it_ran(
    client, session, users, fake_catalogs
) -> None:
    """A started agent Batch cancels for a quota wait and places again, so the edit
    stops the job rather than letting a replacement run on the removed task."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    job_id = (await _cells(session, started["campaign_id"]))[0].job_id
    job = await session.get(JobSubmission, job_id)
    assert job is not None
    job.status, job.environment = RunStatus.RUNNING, "gcpbatch"
    job.external_ref = _batch_handle("SCHEDULED")
    session.add(
        RunnerHandle(
            job_id=job_id,
            provider="gcpbatch",
            handle=_batch_handle(
                "CANCELLATION_IN_PROGRESS", datetime(2026, 1, 1, tzinfo=UTC)
            ),
        )
    )
    await session.commit()

    await _order(client, benchmark_id, tasks[1:], tasks)

    assert await _stamped(session, {job_id}) == {job_id}


async def test_removing_a_task_stops_a_placement_batch_cancelled(
    client, session, users, fake_catalogs
) -> None:
    """A stalled placement Batch finished cancelling is stopped too, before its next
    placement can launch on the removed task."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    job_id = (await _cells(session, started["campaign_id"]))[0].job_id
    job = await session.get(JobSubmission, job_id)
    assert job is not None
    job.status, job.environment = RunStatus.RUNNING, "gcpbatch"
    job.external_ref = _batch_handle("SCHEDULED")
    session.add(
        RunnerHandle(
            job_id=job_id, provider="gcpbatch", handle=_batch_handle("CANCELLED")
        )
    )
    await session.commit()

    await _order(client, benchmark_id, tasks[1:], tasks)

    assert await _stamped(session, {job_id}) == {job_id}


async def test_removing_a_task_reads_the_durable_handle_over_a_started_projection(
    client, session, users, fake_catalogs
) -> None:
    """A projected RUNNING agent can be stale while the durable handle shows the
    placement cancelled and to be replaced, so the handle decides and the job stops."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    job_id = (await _cells(session, started["campaign_id"]))[0].job_id
    job = await session.get(JobSubmission, job_id)
    assert job is not None
    job.status, job.environment = RunStatus.RUNNING, "gcpbatch"
    job.external_ref = _batch_handle("RUNNING")
    session.add(
        RunnerHandle(
            job_id=job_id,
            provider="gcpbatch",
            handle=_batch_handle(
                "CANCELLATION_IN_PROGRESS", datetime(2026, 1, 1, tzinfo=UTC)
            ),
        )
    )
    await session.commit()

    await _order(client, benchmark_id, tasks[1:], tasks)

    assert await _stamped(session, {job_id}) == {job_id}


async def test_removing_a_task_cancels_a_retry_an_earlier_group_queued(
    client, session, users, fake_catalogs
) -> None:
    """A retry its owner queued after the campaign gave the task back is cancelled even
    once another join holds the reopened tile."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    group_id = UUID(started["group_id"])
    [failed] = await _task_jobs(session, started, tasks[0])
    job = await session.get(JobSubmission, failed)
    assert job is not None
    await _finish(session, job, RunStatus.FAILED, **RETRYABLE)
    await session.execute(
        sa.update(RunGroupAttemptExecution)
        .where(RunGroupAttemptExecution.job_id == failed)
        .values(
            automatic_retry_decision="retry_count_exhausted",
            automatic_retry_evaluated_at=datetime.now(UTC),
        )
    )
    await session.commit()
    await reconcile_campaigns(session)
    retried = await client.post(
        f"/run-groups/{group_id}/retry",
        headers=as_user(USER),
        json={"idempotency_key": "reopened-retry", "max_replacements": 2},
    )
    assert retried.status_code == 202, retried.text
    [replacement] = await _task_jobs(session, started, tasks[0])
    joined = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(await _other_run(client, session, run), 0, 0, "join"),
        headers=as_user(OTHER),
    )
    assert joined.status_code == 202, joined.text
    claim = (await _cells(session, started["campaign_id"]))[0]
    assert (claim.task_id, str(claim.group_id)) == (
        tasks[0],
        joined.json()["group_id"],
    )

    await _order(client, benchmark_id, tasks[1:], tasks)

    assert await _stamped(session, {replacement, claim.job_id}) == {
        replacement,
        claim.job_id,
    }


async def test_removing_a_task_while_its_retry_is_queued_cancels_the_retry(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
) -> None:
    """An edit that removes a task while the scheduler queues its failed job's retry
    waits for that retry to commit, then asks the replacement to stop."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    async with factory() as seed:
        await _seed_committed(seed)
        await seed.commit()
        benchmark_id, run, tasks = await _community(
            client, seed, fake_catalogs, count=3
        )
        started = await _start(client, benchmark_id, run)
        [failed] = await _task_jobs(seed, started, tasks[0])
        job = await seed.get(JobSubmission, failed)
        assert job is not None
        await _finish(seed, job, RunStatus.FAILED, **RETRYABLE)

    async with factory() as scheduler:
        result = await schedule_automatic_run_group_retries(
            scheduler, now=datetime.now(UTC), limit=1, source_job_ids=[failed]
        )
        assert result.created == 1
        [replacement] = await _task_jobs(scheduler, started, tasks[0])
        edit = asyncio.create_task(_order(client, benchmark_id, tasks[1:], tasks))
        await _until_a_backend_waits(isolated_engine)
        await scheduler.commit()
    await asyncio.wait_for(edit, 60)

    async with factory() as check:
        assert replacement in await _stamped(check, [replacement])


async def _until_a_backend_waits(engine) -> None:
    """Return once a connection to the test database waits on a row lock."""
    # Review finding shown invalid (polling): Postgres signals no event when a backend
    # starts a lock wait, so this test-only, deadline-bound read is a one-shot wait
    # under Code rule 11, as in test_additional_gradings and test_migration_retry.
    deadline = asyncio.get_running_loop().time() + 30
    while True:
        async with engine.connect() as conn:
            waiting = await conn.scalar(
                sa.text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            )
        if waiting:
            return
        assert asyncio.get_running_loop().time() < deadline, "the edit never waited"
        await asyncio.sleep(0.01)


async def test_a_task_an_admin_removed_is_not_retried_in_its_campaign(
    client, session, users, fake_catalogs
) -> None:
    """A removed member's tile leaves the live campaign, so a retry of the group runs
    only the failed task that is still a member."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=2)
    started = await _start(client, benchmark_id, run)
    group_id = UUID(started["group_id"])
    for job in await session.scalars(
        sa.select(JobSubmission)
        .join(
            RunGroupAttemptExecution,
            RunGroupAttemptExecution.job_id == JobSubmission.job_id,
        )
        .where(RunGroupAttemptExecution.group_id == group_id)
    ):
        job.status = job.terminal_status = RunStatus.FAILED
        job.failure_stage = "agent"
        job.failure_reason = "runner_transport"
        job.failure_retryable = True
    await session.execute(
        sa.update(RunGroupAttemptExecution)
        .where(RunGroupAttemptExecution.group_id == group_id)
        .values(
            automatic_retry_decision="retry_count_exhausted",
            automatic_retry_evaluated_at=datetime.now(UTC),
        )
    )
    await session.commit()
    await _order(client, benchmark_id, tasks[1:], tasks)
    removed, kept = [await _task_jobs(session, started, task) for task in tasks]

    retried = await client.post(
        f"/run-groups/{group_id}/retry",
        headers=as_user(USER),
        json={"idempotency_key": "campaign-retry", "max_replacements": 2},
    )

    assert retried.status_code == 202, retried.text
    assert (retried.json()["created_count"], retried.json()["skipped_count"]) == (1, 1)
    assert await _task_jobs(session, started, tasks[0]) == removed
    assert (await _task_jobs(session, started, tasks[1])).isdisjoint(kept)
