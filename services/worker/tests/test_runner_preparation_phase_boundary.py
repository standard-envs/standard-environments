"""Phase checkpoints allow cancellation commits and fence the final Batch create."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_look_at import DEPLOYMENT, _activities, _Client, _passes
from test_runner_preparation_vm_slot import _service

from ge_api.db.tables import JobSubmission
from ge_api.services.jobs import request_job_cancellation
from ge_api.services.runner_handles import PostgresHandleStore
from ge_api.testing import HANG_GUARD_S
from ge_core.gcp_batch.handle import BatchPhase, GcpBatchHandle
from ge_core.gcp_batch.testing import Harness
from ge_core.ports.runner import RunHandle, RunStatus
from ge_core.runner_images import (
    RUNNER_PREPARATION_DEADLINE,
    RunnerImageRequest,
    RunnerPreparationPending,
    runner_launch_preparation,
)
from ge_worker import store
from ge_worker.activities import job_workflow_id
from ge_worker.service import _preparation_due


async def persisted_job(session: AsyncSession, job_id) -> JobSubmission:
    """Require the job written by this SQL fixture."""
    row = await session.get(JobSubmission, job_id)
    assert row is not None
    return row


@pytest.mark.parametrize(
    ("boundary", "change"),
    [
        ("slot", "cancel"),
        ("create", "cancel"),
        ("create", "owner"),
        ("create", "handle"),
        ("create", "unchanged"),
    ],
)
async def test_phase_boundary_commits_changes_before_actual_batch_create(
    isolated_engine, tmp_path, monkeypatch, boundary, change
):
    """Real SQL changes commit during paused provider I/O and gate actual creation."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as session:
        row = await store.enqueue(session, harbor_job_config={}, environment="gcpbatch")
        row.status = RunStatus.RUNNING
        row.workflow_run_id = "owner"
        job_id = row.job_id
        await session.commit()
    harness = Harness(tmp_path)
    harness.runner._handles = PostgresHandleStore(factory)

    async def pending():
        """Produce the idle prepared handle through the real adapter."""
        raise RunnerPreparationPending()

    with runner_launch_preparation(pending):
        held = await harness.launch(harness.spec(job_id))
    assert harness.batch.requests == []
    async with factory() as session:
        row = await persisted_job(session, job_id)
        row.external_ref = held.external_ref
        await session.commit()
    service = _service(factory, [], crash=False)
    service._services = SimpleNamespace(runner_for=lambda _, kind=None: harness.runner)
    entered, release = asyncio.Event(), asyncio.Event()
    original = (
        harness.runner.restore_preparation_slot
        if boundary == "slot"
        else harness.runner._code_env
    )

    async def paused(*args, **kwargs):
        """Pause real allocation preparation after its durable worker checkpoint."""
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(
        harness.runner,
        "restore_preparation_slot" if boundary == "slot" else "_code_env",
        paused,
    )

    async def actual_status(_, handle, *, session=None):
        """Exercise the production GCP placement and create path."""
        return await harness.runner.status(handle)

    service._runner_status = actual_status
    replacement_ref = None
    polling = asyncio.create_task(service.poll_once(job_id, "owner"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=HANG_GUARD_S)
        async with factory() as writer:
            # NOWAIT fails at once if the poller holds the job row. The trigger's
            # run_list_asks row is new, so it can't be locked; the poller writes none.
            await writer.execute(
                sa.select(JobSubmission.job_id)
                .where(JobSubmission.job_id == job_id)
                # Review finding shown invalid: nothing else locks this row while the
                # poller is paused (no live-preview or heartbeat task). A lock_timeout
                # would bring a timer back. The poller holds no conflicting table lock,
                # and the writes after the probe touch only this row.
                .with_for_update(nowait=True, key_share=True)
            )
            row = await persisted_job(writer, job_id)
            assert row.workflow_run_id == "owner"
            assert row.external_ref is not None
            typed = GcpBatchHandle.model_validate_json(row.external_ref)
            assert typed.live().runner_preparation_slot_acquired_at is not None
            if change == "cancel":
                await request_job_cancellation(writer, row)
            else:
                if change == "owner":
                    row.workflow_run_id = "replacement"
                    row.external_ref = typed.model_copy(
                        update={"budget_expired": True}
                    ).model_dump_json()
                elif change == "handle":
                    live = typed.live().model_copy(
                        update={"runner_preparation_slot_acquired_at": None}
                    )
                    row.external_ref = typed.model_copy(
                        update={typed.phase.value: live}
                    ).model_dump_json()
                replacement_ref = row.external_ref
                await writer.commit()
        if change in {"owner", "handle"}:
            assert replacement_ref is not None
            await PostgresHandleStore(factory).save(job_id, "gcpbatch", replacement_ref)
        assert not polling.done()
        async with factory() as reader:
            row = await persisted_job(reader, job_id)
            if change == "cancel":
                assert row.cancel_requested_at is not None
            elif change == "owner":
                assert row.workflow_run_id == "replacement"
            elif change == "handle":
                assert row.external_ref is not None
                assert (
                    GcpBatchHandle.model_validate_json(row.external_ref)
                    .live()
                    .runner_preparation_slot_acquired_at
                    is None
                )
        release.set()
        if change == "unchanged":
            assert await asyncio.wait_for(polling, timeout=HANG_GUARD_S)
            assert len(harness.batch.requests) == 1
            async with factory() as reader:
                row = await persisted_job(reader, job_id)
                assert row.workflow_run_id == "owner"
                assert row.external_ref is not None
                assert (
                    GcpBatchHandle.model_validate_json(row.external_ref).live().job_name
                )
        else:
            with pytest.raises(store.StaleRun):
                await asyncio.wait_for(polling, timeout=HANG_GUARD_S)
            assert harness.batch.requests == []
            if change in {"owner", "handle"}:
                async with factory() as reader:
                    row = await persisted_job(reader, job_id)
                    assert row.external_ref == replacement_ref
                assert (
                    await PostgresHandleStore(factory).load(job_id) == replacement_ref
                )
    finally:
        release.set()
        await asyncio.gather(polling, return_exceptions=True)


@pytest.mark.parametrize("waiting", [None, "earlier", "passed", "later"])
async def test_a_held_phase_boundary_is_due_at_its_preparation_deadline(
    isolated_engine, tmp_path, waiting
):
    """Nothing else waking it, a held Batch row wakes at its deadline and fails."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as session:
        row = await store.enqueue(session, harbor_job_config={}, environment="gcpbatch")
        row.status = RunStatus.RUNNING
        row.workflow_run_id = "owner"
        row.deployment = DEPLOYMENT
        job_id = row.job_id
        await session.commit()
    harness = Harness(tmp_path)
    harness.runner._handles = PostgresHandleStore(factory)

    async def pending():
        """Produce the idle prepared handle through the real adapter."""
        raise RunnerPreparationPending()

    with runner_launch_preparation(pending):
        held = await harness.launch(harness.spec(job_id))
    offset = {"earlier": 1, "passed": -1, "later": 60}.get(waiting)
    already = None if offset is None else datetime.now(UTC) + timedelta(minutes=offset)
    async with factory() as session:
        row = await persisted_job(session, job_id)
        row.external_ref = held.external_ref
        row.due_at = already
        await session.commit()
    service = _service(factory, [], crash=False)
    service._services = SimpleNamespace(runner_for=lambda _, kind=None: harness.runner)

    async def no_selected_pool(session, job):
        """The worker's own wait for an absent runner pool, deadline included."""
        return service._wait_for_selected_runner_policy(job)

    async def actual_status(_, handle, *, session=None):
        """Exercise the production GCP placement path."""
        return await harness.runner.status(handle)

    service._prepare_runner_image = no_selected_pool
    service._runner_status = actual_status

    dues = []
    for _ in range(2):
        assert await service.poll_once(job_id, "owner", arm=True)
        async with factory() as reader:
            row = await persisted_job(reader, job_id)
            assert row.placement_held_at is not None
            started = row.runner_image_started_at
            assert started is not None
            dues.append(row.due_at)
    expiry = started + RUNNER_PREPARATION_DEADLINE
    expected = already if waiting == "earlier" else expiry
    assert dues == [expected, expected]
    if waiting == "earlier":
        return

    client = _Client()
    async with factory() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(look_at=None)
        )
        await session.commit()
    await _activities(factory, client).wake_due()
    assert client.signals == []
    # The deadline's whole span passes: both stored instants move back by it.
    async with factory() as session:
        row = await persisted_job(session, job_id)
        row.runner_image_started_at = started - RUNNER_PREPARATION_DEADLINE
        row.due_at = expiry - RUNNER_PREPARATION_DEADLINE
        await session.commit()
    await _activities(factory, client).wake_due()
    assert client.signals == [job_workflow_id(job_id)]

    service._runner_cancel = AsyncMock(
        return_value=RunHandle(job_id=job_id, status=RunStatus.CANCELLED)
    )
    assert not await service.poll_once(job_id, "owner", arm=True)
    async with factory() as reader:
        row = await persisted_job(reader, job_id)
        assert row.terminal_status is RunStatus.FAILED
        assert row.failure_reason == "runner_image_preparation_failed"
        assert row.terminal_error == "selected runner policy unavailable for 45 minutes"
    assert harness.batch.requests == []


@pytest.mark.parametrize("passes_during", ["placement", "registry"])
async def test_a_look_that_straddles_its_preparation_deadline_still_fails_at_it(
    isolated_engine, tmp_path, monkeypatch, passes_during
):
    """A deadline that passes mid-look, in placement or a registry read, is stored as
    the due time and asks for a pass, whose look fails the run."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as session:
        row = await store.enqueue(session, harbor_job_config={}, environment="gcpbatch")
        row.status = RunStatus.RUNNING
        row.workflow_run_id = "owner"
        row.deployment = DEPLOYMENT
        job_id = row.job_id
        await session.commit()
    harness = Harness(tmp_path)
    harness.runner._handles = PostgresHandleStore(factory)

    async def pending():
        """Produce the idle prepared handle through the real adapter."""
        raise RunnerPreparationPending()

    with runner_launch_preparation(pending):
        held = await harness.launch(harness.spec(job_id))
    service = _service(factory, [], crash=False)
    service._services = SimpleNamespace(runner_for=lambda _, kind=None: harness.runner)

    async def no_selected_pool(session, job):
        """The worker's own wait for an absent runner pool, deadline included."""
        return service._wait_for_selected_runner_policy(job)

    # On a held clock the look starts a second before the deadline and ends after it;
    # the deadline is already past for the database, which times the wake.
    expiry = datetime.now(UTC) - timedelta(minutes=1)
    started = expiry - RUNNER_PREPARATION_DEADLINE
    clock = [expiry - timedelta(seconds=1)]

    class Clock(datetime):
        """The worker's clock, moved only by this test."""

        @classmethod
        def now(cls, tz=None):
            """The instant the test holds."""
            return clock[0]

    async def slow_status(_, handle, *, session=None):
        """The production placement look, answering after the deadline in one case."""
        current = await harness.runner.status(handle)
        if passes_during == "placement":
            clock[0] = expiry + timedelta(seconds=1)
        return current

    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )

    async def missing_image(_, *, reference=None):
        """A repairable registry answer that arrives after the deadline."""
        clock[0] = expiry + timedelta(seconds=1)
        return ["runner_image_missing: gone"], None

    build = AsyncMock(return_value=None)
    monkeypatch.setattr("ge_worker.service.datetime", Clock)
    service._runner_status = slow_status
    if passes_during == "placement":
        service._prepare_runner_image = no_selected_pool
    else:
        # The real preparation runs; only its policy, registry and build reads are fake.
        del service._prepare_runner_image
        monkeypatch.setattr(harness.runner, "runner_image_request", lambda _: request)
        service._runner_policy_identity = AsyncMock(return_value=request.workflow_id)
        service._runner_image_reasons = missing_image
        images = SimpleNamespace(runner_image_result=build)
        service._runner_images_client = lambda: images
    async with factory() as session:
        row = await persisted_job(session, job_id)
        row.external_ref = held.external_ref
        row.runner_image_started_at = started
        row.runner_image_workflow_id = request.workflow_id
        row.runner_image_run_id = "exact"
        await session.commit()
        # No stored look or due time, so no dispatcher timer waits for this deadline.
        await session.execute(sa.update(JobSubmission).values(look_at=None))
        await session.commit()

    async with _passes() as asked:
        assert await service.poll_once(job_id, "owner", arm=True)
    assert asked == ["pass"]
    assert clock[0] > expiry
    assert build.await_count == (1 if passes_during == "registry" else 0)
    async with factory() as reader:
        row = await persisted_job(reader, job_id)
        assert row.placement_held_at is not None
        assert row.due_at == expiry

    client = _Client()
    await _activities(factory, client).wake_due()
    assert client.signals == [job_workflow_id(job_id)]
    service._runner_cancel = AsyncMock(
        return_value=RunHandle(job_id=job_id, status=RunStatus.CANCELLED)
    )
    assert not await service.poll_once(job_id, "owner", arm=True)
    async with factory() as reader:
        row = await persisted_job(reader, job_id)
        assert row.terminal_status is RunStatus.FAILED
        assert row.failure_reason == "runner_image_preparation_failed"
        # The pass took the due time and the failing look wrote none, so no loop.
        assert row.due_at is None
    assert harness.batch.requests == []


async def test_a_due_time_already_past_when_the_look_began_asks_for_no_pass(
    isolated_engine, tmp_path
):
    """Guards against a busy loop: a pending Batch cancel names a past time on every
    look, so a look that asked for a pass on it would ask for the next one too."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as session:
        row = await store.enqueue(session, harbor_job_config={}, environment="gcpbatch")
        row.status = RunStatus.RUNNING
        row.workflow_run_id = "owner"
        row.deployment = DEPLOYMENT
        job_id = row.job_id
        await session.commit()
    harness = Harness(tmp_path)
    harness.runner._handles = PostgresHandleStore(factory)
    harness.batch.async_cancel = True
    launched = await harness.launch(harness.spec(job_id))
    name = harness.job_name(job_id, BatchPhase.AGENT)
    harness.batch.set_state(name, "QUEUED", at=harness.now)
    queued = await harness.runner.status(launched)
    # The harness clock is months back, so the spent budget passed before any look.
    harness.now += timedelta(seconds=harness.settings.placement_total_seconds + 1)
    async with factory() as session:
        row = await persisted_job(session, job_id)
        row.external_ref = queued.external_ref
        await session.commit()
    service = _service(factory, [], crash=False)
    service._services = SimpleNamespace(runner_for=lambda _, kind=None: harness.runner)

    async def status(_, handle, *, session=None):
        """The production Batch status look."""
        return await harness.runner.status(handle)

    service._runner_status = status
    async with _passes() as asked:
        for _ in range(2):
            assert await service.poll_once(job_id, "owner", arm=True)
            async with factory() as reader:
                row = await persisted_job(reader, job_id)
                assert row.due_at is not None and row.due_at < datetime.now(UTC)
    assert harness.batch.jobs[name].state == "CANCELLATION_IN_PROGRESS"
    assert asked == []


async def test_a_phase_boundary_waiting_for_a_vm_slot_gets_no_due_time(
    isolated_engine, tmp_path
):
    """A ready image with no free VM slot arms no wake, though the clock restarts."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as session:
        ids = []
        for owner in ("owner", "occupant"):
            row = await store.enqueue(
                session, harbor_job_config={}, environment="gcpbatch"
            )
            row.status = RunStatus.RUNNING
            row.workflow_run_id = owner
            row.deployment = DEPLOYMENT
            ids.append(row.job_id)
        await session.commit()
    job_id = ids[0]
    harness = Harness(tmp_path)
    harness.runner._handles = PostgresHandleStore(factory)

    async def pending():
        """Produce the idle held handle through the real adapter."""
        raise RunnerPreparationPending()

    with runner_launch_preparation(pending):
        held = await harness.launch(harness.spec(job_id))
    async with factory() as session:
        row = await persisted_job(session, job_id)
        row.external_ref = held.external_ref
        await session.commit()
    service = _service(factory, [], crash=False)
    service._services = SimpleNamespace(runner_for=lambda _, kind=None: harness.runner)

    async def ready_image(session, job):
        """What the worker's verified-image path writes on the row."""
        job.runner_image_started_at = None
        job.wait_reason = None
        await session.flush()
        return None

    async def actual_status(_, handle, *, session=None):
        """Exercise the production GCP placement path."""
        return await harness.runner.status(handle)

    service._prepare_runner_image = ready_image
    service._runner_status = actual_status

    assert await service.poll_once(job_id, "owner", arm=True)
    async with factory() as reader:
        row = await persisted_job(reader, job_id)
        assert row.placement_held_at is not None
        assert row.runner_image_started_at is not None
        assert row.wait_reason is None
        assert row.due_at is None
    assert harness.batch.requests == []


@pytest.mark.parametrize("waited", [None, RUNNER_PREPARATION_DEADLINE])
def test_no_preparation_due_time_without_a_wait_or_past_its_deadline(waited):
    """An image wait with no start or a spent deadline never wakes its row."""
    started = None if waited is None else datetime.now(UTC) - waited
    job = JobSubmission(wait_reason="runner_image", runner_image_started_at=started)
    assert _preparation_due(job) is None
