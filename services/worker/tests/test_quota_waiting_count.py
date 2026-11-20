"""fr39K/fsSLK: no-job quota waits must not occupy the shared remote running cap."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from ge_core.gcp_batch.handle import BatchPhase, GcpBatchHandle, PhaseRecord
from ge_core.ports.runner import RunStatus
from ge_worker import store


def _handle(
    *, job_name: str | None, quota_held: bool, phase: BatchPhase = BatchPhase.AGENT
) -> str:
    held = datetime(2026, 9, 6, tzinfo=UTC) if quota_held else None
    live = PhaseRecord(
        job_name=job_name, state="SCHEDULED" if job_name else None, quota_held_at=held
    )
    if phase is BatchPhase.GRADER:
        agent = PhaseRecord(job_name="ge-x-agent", state="SUCCEEDED")
        return GcpBatchHandle(
            job_id=uuid4(),
            project="p",
            region="us-east1",
            bucket="b",
            phase=phase,
            agent=agent,
            grader=live,
        ).model_dump_json()
    return GcpBatchHandle(
        job_id=uuid4(),
        project="p",
        region="us-east1",
        bucket="b",
        phase=phase,
        agent=live,
    ).model_dump_json()


async def test_quota_waits_are_counted_apart_from_running_jobs(session) -> None:
    rows = [
        await store.enqueue(session, harbor_job_config={"jobs": []}) for _ in range(5)
    ]
    for row in rows:
        row.status = RunStatus.RUNNING
        row.environment = "gcpbatch"
    rows[0].external_ref = _handle(job_name=None, quota_held=True)  # waiting on quota
    rows[1].external_ref = _handle(job_name=None, quota_held=True)
    rows[2].external_ref = _handle(job_name="ge-x-agent", quota_held=True)  # has a job
    rows[3].external_ref = _handle(job_name=None, quota_held=False)  # still placing
    # fsSLK: a grader waiting on quota has a finished agent with a job name.
    rows[4].external_ref = _handle(
        job_name=None, quota_held=True, phase=BatchPhase.GRADER
    )
    await session.flush()

    running = await store.running_count(session, environments=["gcpbatch"])
    waiting = await store.quota_waiting_count(session, environments=["gcpbatch"])
    assert running == 5
    assert waiting == 3


async def test_parked_batch_trials_free_and_reclaim_the_shared_vm_slot(session) -> None:
    """The parked handle counts as idle only through the existing capacity check."""
    from ge_core.adapters.gcp_batch_runner import GcpBatchRunner

    row = await store.enqueue(session, harbor_job_config={"jobs": []})
    row.status = RunStatus.RUNNING
    row.environment = "gcpbatch"
    paused_at = datetime(2026, 11, 20, tzinfo=UTC)
    row.external_ref = GcpBatchHandle(
        job_id=row.job_id,
        project="p",
        region="us-east1",
        bucket="b",
        agent=PhaseRecord(),
        user_paused_at=paused_at,
    ).model_dump_json()
    await session.flush()

    async def idle_count() -> int:
        """Count idle Batch jobs through the shared waiting query."""
        return await store.quota_waiting_count(
            session,
            environments=["gcpbatch"],
            include_runner_preparation=True,
        )

    assert (await idle_count()) == 1
    slot = GcpBatchRunner.inspect_preparation_slot(row.external_ref)
    assert slot.idle and slot.acquired_at is None

    row.external_ref = GcpBatchRunner.claim_preparation_slot(
        row.external_ref, paused_at
    )
    await session.flush()
    assert (await idle_count()) == 0
    assert (
        GcpBatchRunner.inspect_preparation_slot(row.external_ref).acquired_at
        == paused_at
    )
