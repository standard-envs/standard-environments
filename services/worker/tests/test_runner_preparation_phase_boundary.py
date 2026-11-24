"""Phase checkpoints allow cancellation commits and fence the final Batch create."""

import asyncio
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_runner_preparation_vm_slot import _service

from ge_api.db.tables import JobSubmission
from ge_api.services.jobs import request_job_cancellation
from ge_api.services.runner_handles import PostgresHandleStore
from ge_api.testing import HANG_GUARD_S
from ge_core.gcp_batch.handle import GcpBatchHandle
from ge_core.gcp_batch.testing import Harness
from ge_core.ports.runner import RunStatus
from ge_core.runner_images import RunnerPreparationPending, runner_launch_preparation
from ge_worker import store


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
