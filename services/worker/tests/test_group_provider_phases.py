"""A secured VM's phase row stops that sibling counting against quota headroom."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import sqlalchemy as sa
from test_group_launch_needs import _two_regions
from test_placement_decision import (
    FakeCapacity,
    PlacementFakeRunner,
    _admit,
    _launch,
    _seed_group,
    _service,
)

from ge_api.db.tables import (
    JobProviderPhase,
    JobSubmission,
    RunGroup,
    RunnerHandle,
    ScoreRefreshQueue,
)
from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord
from ge_core.ports.runner import PlacementObserver, RunHandle, RunStatus
from ge_worker import store


def _batch_ref(job_id: UUID, job_name: str) -> str:
    """The external_ref a gcpbatch row holds in production: its typed handle's JSON."""
    # `GcpBatchHandle` defines the handle's shape. Other tests set their own fields on
    # it; this helper only covers the two plain-string refs in this file.
    typed = GcpBatchHandle(
        job_id=job_id,
        project="p",
        region="us-east1",
        bucket="b",
        agent=PhaseRecord(job_name=job_name),
    )
    return typed.model_dump_json()


class SecuringRunner(PlacementFakeRunner):
    """A gcpbatch fake whose provider report names one secured agent VM."""

    def __init__(
        self, *, capacity: FakeCapacity, secured_at_submit: bool = True
    ) -> None:
        """Build with *capacity*; submit secures unless *secured_at_submit* is False."""
        super().__init__(capacity=capacity)
        self.secured = secured_at_submit

    async def status(
        self, handle: RunHandle, *, observer: PlacementObserver | None = None
    ) -> RunHandle:
        """Return a moved handle whose phase has secured a VM."""
        self.secured = True
        current = await super().status(handle, observer=observer)
        ref = _batch_ref(handle.job_id, "secured")
        return current.model_copy(update={"external_ref": ref})

    async def provider_metadata(self, job_id: UUID) -> dict[str, Any]:
        """The runner's phase report; empty while the VM is unsecured."""
        agent: dict[str, Any] = {}
        if self.secured:
            agent = {
                "job_name": f"batch-{job_id}-agent",
                "state": "RUNNING",
                "capacity_acquired_at": datetime.now(UTC).isoformat(),
            }
        return {"provider": "gcpbatch", "phases": {"agent": agent}}


async def test_a_launch_records_a_secured_vm_and_stops_counting_the_sibling(
    session, users
) -> None:
    """Launch persists a secured VM's phase row, so the next placement counts only
    the siblings that still need one."""
    group_id, jobs = await _seed_group(session, count=2)
    await session.commit()
    runner = SecuringRunner(capacity=FakeCapacity({"us-east1": {"CPUS": 8.0}}))
    service = _service(session, runner, gcp=_two_regions("e2-standard-4"))
    await _admit(service, session, *jobs)
    await _launch(service, session, jobs[0])
    await session.refresh(jobs[0], ["provider_phases"])
    assert {row.phase for row in jobs[0].provider_phases} == {"agent"}
    assert await store.run_group_vm_count(session, group_id) == 1
    assert await store.run_group_launch_needs(session, group_id) == (1, [])


async def test_a_poll_move_records_a_secured_vm_and_stops_counting_the_sibling(
    session, users
) -> None:
    """A poll that observes a moved handle persists the secured phase row."""
    group_id, jobs = await _seed_group(session, count=2)
    await session.commit()
    runner = SecuringRunner(
        capacity=FakeCapacity({"us-east1": {"CPUS": 8.0}}), secured_at_submit=False
    )
    service = _service(session, runner, gcp=_two_regions("e2-standard-4"))
    await _admit(service, session, *jobs)
    await _launch(service, session, jobs[0])
    await session.refresh(jobs[0], ["provider_phases"])
    assert jobs[0].provider_phases == []  # unsecured at submit: no row yet
    assert await store.run_group_vm_count(session, group_id) == 2
    await service.poll(session, jobs[0])
    await session.refresh(jobs[0], ["provider_phases", "external_ref"])
    assert jobs[0].external_ref == _batch_ref(jobs[0].job_id, "secured")
    assert {row.phase for row in jobs[0].provider_phases} == {"agent"}
    assert await store.run_group_vm_count(session, group_id) == 1


async def test_quota_sizing_reads_the_park_before_the_resume_poll_returns(
    session,
    users,
) -> None:
    """Count the freed VM even if the projection still describes the old attempt."""
    group_id, (job, _) = await _seed_group(session, count=2)
    acquired = datetime.now(UTC)
    typed = GcpBatchHandle(
        job_id=job.job_id,
        project="p",
        region="us-east1",
        bucket="b",
        agent=PhaseRecord(job_name="old-agent", capacity_acquired_at=acquired),
    )
    job.status = RunStatus.RUNNING
    job.external_ref = typed.model_dump_json()
    session.add(
        JobProviderPhase(
            job_id=job.job_id,
            provider="gcpbatch",
            phase="agent",
            external_job_name="old-agent",
            capacity_acquired_at=acquired,
        )
    )
    await session.flush()
    assert await store.run_group_vm_count(session, group_id) == 1

    durable = RunnerHandle(
        job_id=job.job_id, provider="gcpbatch", handle=job.external_ref
    )
    session.add(durable)
    await session.flush()
    assert await store.run_group_vm_count(session, group_id) == 1

    # The park is durable before an early Resume places within the same status pass.
    typed.agent = PhaseRecord(attempt=1, reservation_state="released")
    typed.user_paused_at = acquired
    durable.handle = typed.model_dump_json()
    await session.flush()
    assert await store.run_group_vm_count(session, group_id) == 2

    typed.user_paused_at = None
    durable.handle = typed.model_dump_json()
    await session.flush()
    assert (
        GcpBatchHandle.model_validate_json(job.external_ref).agent.job_name
        == "old-agent"
    )
    assert await store.run_group_vm_count(session, group_id) == 2
    unkept, kept = await store.run_group_launch_needs(session, group_id)
    assert unkept + sum(count for _, _, count in kept) == 2


async def test_a_checkpoint_records_provider_metadata(
    session, users, monkeypatch
) -> None:
    """The preparation checkpoint writes the phase rows, not only launch and polls."""
    _, [job] = await _seed_group(session, count=1)
    await session.commit()
    job.status = RunStatus.RUNNING
    job.workflow_run_id = "run"
    # `session.commit()` below checks the ref's shape. A plain string fails the
    # projection's JSONB cast on a gcpbatch row (red on 6d51c313b), so the stub's call
    # needs no assertion on the ref.
    job.external_ref = _batch_ref(job.job_id, "before")
    await session.commit()
    runner = PlacementFakeRunner()
    service = _service(session, runner, gcp=_two_regions("e2-standard-4"))
    recorded: list[UUID] = []

    async def record(claimed: Any) -> bool:
        """Note each metadata record and succeed."""
        recorded.append(claimed.job_id)
        return True

    monkeypatch.setattr(service, "_record_provider_metadata", record)
    await service._checkpoint_runner_preparation(
        session, job, _batch_ref(job.job_id, "secured"), preparing=True
    )
    assert recorded == [job.job_id]


async def test_poll_queues_score_refresh_once_with_the_newly_parked_handle(
    session, users, monkeypatch
) -> None:
    """Persist the changed handle and its refresh together, once per park."""
    group_id, [job] = await _seed_group(session, count=1)
    await session.commit()
    runner = PlacementFakeRunner()
    service = _service(session, runner, gcp=_two_regions("e2-standard-4"))
    await _admit(service, session, job)
    await _launch(service, session, job)
    group = await session.get_one(RunGroup, group_id)
    group.paused_at = datetime.now(UTC)
    typed = GcpBatchHandle(
        job_id=job.job_id,
        project="p",
        region="us-east1",
        bucket="bucket",
        agent=PhaseRecord(job_name="agent", state="SCHEDULED"),
    )
    job.external_ref = typed.model_dump_json()
    await session.commit()

    typed.agent = PhaseRecord()
    typed.user_paused_at = group.paused_at
    parked = typed.model_dump_json()
    monkeypatch.setattr(
        runner,
        "status",
        AsyncMock(
            return_value=RunHandle(
                job_id=job.job_id,
                status=RunStatus.RUNNING,
                external_ref=parked,
                parked_for_pause=True,
            )
        ),
    )
    queued = sa.select(ScoreRefreshQueue.xact_id).where(
        ScoreRefreshQueue.job_id == job.job_id
    )
    assert (await session.scalars(queued)).all() == []

    await service.poll(session, job)
    assert (
        await session.scalar(
            sa.select(JobSubmission.external_ref).where(
                JobSubmission.job_id == job.job_id
            )
        )
        == parked
    )
    assert (await session.scalars(queued)).all() == [
        await session.scalar(sa.select(sa.func.txid_current()))
    ]
    await service.poll(session, job)
    assert len((await session.scalars(queued)).all()) == 1
