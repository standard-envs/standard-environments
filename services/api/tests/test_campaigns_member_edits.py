"""Live campaigns on a published custom benchmark follow its member edits: tiles open,
leave, renumber and pair by version, and an emptied benchmark's campaign ends."""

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
from test_campaigns_api import ADMIN, _cells, _other_run, _range
from test_campaigns_custom_api import (
    _community,
    _hold_launches,
    _push_fix,
    _seed_committed,
    _start,
)
from test_round_completion_api import OTHER

from ge_api.db.tables import (
    Campaign,
    CanonicalDatasetTask,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    RunnerHandle,
    Task,
)
from ge_api.deps import get_session
from ge_api.routers import campaigns as campaigns_router
from ge_api.services import campaigns as campaigns_service
from ge_api.services.campaign_reconcile import reconcile_campaigns
from ge_api.services.run_group_retries import schedule_automatic_run_group_retries
from ge_api.testing import as_user
from ge_core.gcp_batch.handle import BatchPhase, GcpBatchHandle, PhaseRecord
from ge_core.ports.runner import RunStatus


async def _order(client, benchmark_id: str, keep, expected) -> None:
    """Save *keep* as the member list, read as *expected*, as the admin owner."""
    edited = await client.put(
        f"/custom-benchmarks/{benchmark_id}/tasks",
        json={
            "task_ids": [str(task_id) for task_id in keep],
            "expected_task_ids": [str(task_id) for task_id in expected],
        },
        headers=as_user(ADMIN),
    )
    assert edited.status_code == 200, edited.text


async def _tiles(session, campaign_id) -> list[tuple[int, UUID, str]]:
    """Each tile's ordinal, task and state, in order, read fresh."""
    return [(c.ordinal, c.task_id, c.state) for c in await _cells(session, campaign_id)]


async def test_a_join_replayed_after_its_tasks_left_reports_its_launch(
    client, session, users, fake_catalogs
) -> None:
    """A join repeated under its key after an admin dropped every task it claimed
    replays its group: the count it launched, and a range resuming at its start."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, run)
    url = f"/campaigns/{started['campaign_id']}/joins"
    body = _range(await _other_run(client, session, run), 2, 3, "join")
    joined = await client.post(url, json=body, headers=as_user(OTHER))
    assert joined.status_code == 202, joined.text
    await _order(client, benchmark_id, tasks[:2] + tasks[4:], tasks)

    replayed = await client.post(url, json=body, headers=as_user(OTHER))

    assert replayed.status_code == 202, replayed.text
    assert replayed.json() == {**joined.json(), "claimed": 2, "last_ordinal": 1}


async def test_an_admin_edit_reaches_the_tiles_a_join_claims(
    client, session, users, fake_catalogs
) -> None:
    """An admin drops and reorders members mid-campaign; the tiles follow the new list,
    and a join claims what is open in that order over the new membership."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, run)
    kept = list(reversed(tasks[:5]))

    await _order(client, benchmark_id, kept, tasks)

    assert await _tiles(session, started["campaign_id"]) == [
        (ordinal, task_id, "claimed" if task_id in tasks[:2] else "open")
        for ordinal, task_id in enumerate(kept)
    ]
    assert (await _fresh_campaign(session, started)).task_total == 5
    joined = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(await _other_run(client, session, run), 0, 4, "join"),
        headers=as_user(OTHER),
    )
    assert joined.status_code == 202, joined.text
    assert (joined.json()["claimed"], joined.json()["last_ordinal"]) == (3, 2)
    assert {state for *_, state in await _tiles(session, started["campaign_id"])} == {
        "claimed"
    }
    groups = [
        await session.get(RunGroup, UUID(started["group_id"])),
        await session.get(RunGroup, UUID(joined.json()["group_id"])),
    ]
    assert groups[0].dataset_manifest_digest != groups[1].dataset_manifest_digest
    removed = await client.get(f"/tasks/{tasks[5]}", headers=as_user(OTHER))
    assert removed.status_code == 404, removed.text


async def test_an_open_campaign_follows_a_member_edit(
    client, session, users, fake_catalogs
) -> None:
    """A campaign already running when an admin edits its benchmark follows the list
    too: the dropped tasks' tiles leave, the rest renumber, and it stays open."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    fired = await client.post(
        "/campaigns",
        json=_range(
            run,
            0,
            1,
            "start",
            custom_benchmark_id=benchmark_id,
            run_immediately=True,
        ),
        headers=as_user(USER),
    )
    assert fired.status_code == 202, fired.text
    started = fired.json()
    assert (await _fresh_campaign(session, started)).status == "open"

    await _order(client, benchmark_id, [tasks[1], tasks[0], tasks[3]], tasks)

    assert await _tiles(session, started["campaign_id"]) == [
        (0, tasks[1], "claimed"),
        (1, tasks[0], "claimed"),
        (2, tasks[3], "open"),
    ]
    campaign = await _fresh_campaign(session, started)
    assert (campaign.status, campaign.task_total, campaign.claimed_count) == (
        "open",
        3,
        2,
    )


async def test_a_removed_finished_task_leaves_the_campaigns_score(
    client, session, users, fake_catalogs
) -> None:
    """A finished task an admin drops leaves the campaign's total, count and score, and
    the kept tiles renumber from 0 in the benchmark's new order."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    claimed = (await _cells(session, started["campaign_id"]))[:2]
    for cell, reward in zip(claimed, (1.0, 0.0), strict=True):
        job = await session.get(JobSubmission, cell.job_id)
        await _land(session, job, reward=reward)

    await _order(client, benchmark_id, tasks[1:], tasks)

    assert await _tiles(session, started["campaign_id"]) == [
        (0, tasks[1], "finished"),
        (1, tasks[2], "open"),
    ]
    campaign = await _fresh_campaign(session, started)
    assert (campaign.task_total, campaign.finished_count, campaign.score_so_far) == (
        2,
        1,
        0.0,
    )


async def test_dropping_the_last_unfinished_task_completes_the_campaign(
    client, session, users, fake_catalogs
) -> None:
    """With every kept task finished, the removal that drops the open one completes the
    campaign."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    for cell in (await _cells(session, started["campaign_id"]))[:2]:
        await _land(session, await session.get(JobSubmission, cell.job_id), reward=1.0)

    await _order(client, benchmark_id, tasks[:2], tasks)

    campaign = await _fresh_campaign(session, started)
    assert (campaign.status, campaign.task_total, campaign.finished_count) == (
        "complete",
        2,
        2,
    )


async def test_dropping_every_member_ends_the_campaign(
    client, session, users, fake_catalogs
) -> None:
    """An admin who empties the benchmark ends its live campaign as closing it would:
    its groups cancel, so no held pledge starts, and its tiles and score stay."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    cells = await _cells(session, started["campaign_id"])
    scored, waiting = cells[0].job_id, cells[1].job_id
    await _land(session, await session.get(JobSubmission, scored), reward=1.0)

    await _order(client, benchmark_id, [], tasks)

    await _assert_ended_with_groups_cancelled(session, started, waiting)
    assert await _tiles(session, started["campaign_id"]) == [
        (0, tasks[0], "finished"),
        (1, tasks[1], "claimed"),
        (2, tasks[2], "open"),
    ]
    campaign = await _fresh_campaign(session, started)
    assert (campaign.task_total, campaign.finished_count, campaign.score_so_far) == (
        3,
        1,
        1.0,
    )


async def test_deleting_the_last_member_version_ends_the_campaign(
    client, session, users, fake_catalogs
) -> None:
    """A version delete that leaves the benchmark no task ends its live campaign as an
    emptying member edit does, cancelling the pledges the edit before left waiting."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    waiting = (await _cells(session, started["campaign_id"]))[0].job_id
    await _order(client, benchmark_id, tasks[2:], tasks)
    # The fixture's Library dataset also holds it, which a delete refuses.
    await session.execute(
        sa.delete(CanonicalDatasetTask).where(CanonicalDatasetTask.task_id == tasks[2])
    )
    await session.commit()

    deleted = await client.post(
        f"/tasks/{tasks[2]}/delete", json={}, headers=as_user(ADMIN)
    )

    assert deleted.status_code == 200, deleted.text
    await _assert_ended_with_groups_cancelled(session, started, waiting)
    assert await _tiles(session, started["campaign_id"]) == [(0, tasks[2], "open")]


async def _assert_ended_with_groups_cancelled(session, started, job_id: UUID) -> None:
    """The campaign ended, and its starter's group and the unstarted *job_id* in it are
    cancelled, so the job never runs once the campaign stops filling."""
    campaign = await _fresh_campaign(session, started)
    assert (campaign.status, campaign.ended_at is not None) == ("ended", True)
    group = await session.get(
        RunGroup, UUID(started["group_id"]), populate_existing=True
    )
    job = await session.get(JobSubmission, job_id, populate_existing=True)
    assert group is not None and job is not None
    assert group.cancel_requested_at is not None
    assert job.cancel_requested_at is not None


async def test_a_join_landing_as_an_edit_ends_its_campaign_refuses_the_edit(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """A join whose group commits after the edit cancels its campaign's groups refuses
    the edit as a conflict to repeat, not a server error; the campaign stays live."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=2)
    started = await _start(client, benchmark_id, run)

    # Review finding shown invalid (no real join): a join's launch commits its group
    # after its claim, under no benchmark lock, so the window lies inside the edit's
    # own transaction; the patched cancel leaves the state that window leaves.
    async def overtaken(*_: object) -> None:
        """The cancel ran before the join's group committed, so it found none."""

    monkeypatch.setattr(campaigns_service, "cancel_departing_runs", overtaken)
    edited = await client.put(
        f"/custom-benchmarks/{benchmark_id}/tasks",
        json={"task_ids": [], "expected_task_ids": [str(task) for task in tasks]},
        headers=as_user(ADMIN),
    )

    assert edited.status_code == 409, edited.text
    assert edited.json()["detail"] == (
        "a join landed on a campaign this change ends; try again"
    )
    assert (await _fresh_campaign(session, started)).status in ("filling", "open")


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


async def test_emptying_the_benchmark_while_a_start_launches_refuses_it(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
) -> None:
    """A start's claim commits before its launch; an admin who empties the benchmark in
    between takes its tiles, so the launch finds no pinned task and nothing is left."""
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
    arrived, release = _hold_launches(monkeypatch, campaigns_router)
    start = asyncio.create_task(
        client.post(
            "/campaigns",
            json=_range(run, 0, 1, "start", custom_benchmark_id=benchmark_id),
            headers=as_user(USER),
        )
    )
    await asyncio.wait_for(arrived.get(), 30)

    await _order(client, benchmark_id, [], tasks)
    release.set()
    refused = await asyncio.wait_for(start, 60)

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == "the exact task selection is not runnable"
    async with factory() as check:
        left = await check.scalars(
            sa.select(Campaign.campaign_id).where(
                Campaign.custom_benchmark_id == UUID(benchmark_id)
            )
        )
        assert list(left) == []
        jobs = await check.scalars(
            sa.select(RunGroupAttemptExecution.job_id).where(
                RunGroupAttemptExecution.task_id.in_(tasks)
            )
        )
        assert list(jobs) == []


async def test_a_member_added_mid_campaign_opens_a_tile_a_join_can_claim(
    client, session, users, fake_catalogs
) -> None:
    """An admin appends a task to a benchmark a campaign pinned without it; the campaign
    gains an open tile at its member place and counts it in its total."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=4)
    await _order(client, benchmark_id, tasks[:3], tasks)
    started = await _start(client, benchmark_id, run)
    added = await session.get(Task, tasks[3])
    assert added is not None

    appended = await client.post(
        f"/custom-benchmarks/{benchmark_id}/tasks/append",
        json={"tasks": [{"task_id": str(added.task_id), "digest": added.digest}]},
        headers=as_user(ADMIN),
    )

    assert appended.status_code == 200, appended.text
    assert await _tiles(session, started["campaign_id"]) == [
        (0, tasks[0], "claimed"),
        (1, tasks[1], "claimed"),
        (2, tasks[2], "open"),
        (3, tasks[3], "open"),
    ]
    assert (await _fresh_campaign(session, started)).task_total == 4
    joined = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(await _other_run(client, session, run), 2, 3, "join"),
        headers=as_user(OTHER),
    )
    assert joined.status_code == 202, joined.text
    assert (joined.json()["claimed"], joined.json()["last_ordinal"]) == (2, 3)


async def test_a_complete_campaign_keeps_its_tiles_when_members_change(
    client, session, users, fake_catalogs
) -> None:
    """Only a starting, filling or open campaign follows the member list; a complete
    one keeps the tasks it finished on."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=2)
    started = await _start(client, benchmark_id, run)
    for cell in await _cells(session, started["campaign_id"]):
        await _land(session, await session.get(JobSubmission, cell.job_id), reward=1.0)

    await _order(client, benchmark_id, tasks[1:], tasks)

    assert await _tiles(session, started["campaign_id"]) == [
        (0, tasks[0], "finished"),
        (1, tasks[1], "finished"),
    ]
    campaign = await _fresh_campaign(session, started)
    assert (campaign.status, campaign.task_total) == ("complete", 2)


async def test_deleting_a_member_version_drops_its_tile(
    client, session, users, fake_catalogs
) -> None:
    """A member version its owner deletes leaves every live campaign that pinned it, as
    a removal from the member list does."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    # The fixture's Library dataset also holds it, which a delete refuses.
    await session.execute(
        sa.delete(CanonicalDatasetTask).where(CanonicalDatasetTask.task_id == tasks[2])
    )
    await session.commit()

    deleted = await client.post(
        f"/tasks/{tasks[2]}/delete", json={}, headers=as_user(ADMIN)
    )

    assert deleted.status_code == 200, deleted.text
    tiles = await _tiles(session, started["campaign_id"])
    assert [(ordinal, task) for ordinal, task, _ in tiles] == [
        (0, tasks[0]),
        (1, tasks[1]),
    ]
    assert (await _fresh_campaign(session, started)).task_total == 2


async def test_a_tile_left_on_its_launch_version_survives_a_member_edit(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """A claimed tile a pushed fix left on its launch version keeps that version and
    state through a later admin edit of the member list."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, run)
    pushed = await _push_fix(client, session, tmp_path, tasks[0])
    listed = [pushed, *tasks[1:]]

    await _order(client, benchmark_id, listed[:5], listed)

    assert await _tiles(session, started["campaign_id"]) == [
        (0, tasks[0], "claimed"),
        (1, tasks[1], "claimed"),
        *((ordinal, task_id, "open") for ordinal, task_id in enumerate(tasks[2:5], 2)),
    ]
    assert (await _fresh_campaign(session, started)).task_total == 5


async def test_each_listed_version_of_a_family_holds_its_own_tile(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """A family listed at two versions holds a tile for each, as a start pins it: adding
    the older version back opens its tile, and dropping it again removes only that."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    pushed = await _push_fix(client, session, tmp_path, tasks[2])
    listed = [*tasks[:2], pushed]
    older = await session.get(Task, tasks[2])
    assert older is not None

    appended = await client.post(
        f"/custom-benchmarks/{benchmark_id}/tasks/append",
        json={"tasks": [{"task_id": str(older.task_id), "digest": older.digest}]},
        headers=as_user(ADMIN),
    )

    assert appended.status_code == 200, appended.text
    assert await _tiles(session, started["campaign_id"]) == [
        (0, tasks[0], "claimed"),
        (1, tasks[1], "claimed"),
        (2, pushed, "open"),
        (3, tasks[2], "open"),
    ]
    assert (await _fresh_campaign(session, started)).task_total == 4

    await _order(client, benchmark_id, listed, [*listed, tasks[2]])

    assert await _tiles(session, started["campaign_id"]) == [
        (0, tasks[0], "claimed"),
        (1, tasks[1], "claimed"),
        (2, pushed, "open"),
    ]
    assert (await _fresh_campaign(session, started)).task_total == 3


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
