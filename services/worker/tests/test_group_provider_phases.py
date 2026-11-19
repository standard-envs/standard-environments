"""A secured VM's phase row stops that sibling counting against quota headroom."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from test_group_launch_needs import _two_regions
from test_placement_decision import (
    FakeCapacity,
    PlacementFakeRunner,
    _admit,
    _launch,
    _seed_group,
    _service,
)

from ge_core.ports.runner import PlacementObserver, RunHandle, RunStatus
from ge_worker import store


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
        return current.model_copy(update={"external_ref": "secured"})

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
    assert jobs[0].external_ref == "secured"
    assert {row.phase for row in jobs[0].provider_phases} == {"agent"}
    assert await store.run_group_vm_count(session, group_id) == 1


async def test_a_checkpoint_records_provider_metadata(
    session, users, monkeypatch
) -> None:
    """The preparation checkpoint writes the phase rows, not only launch and polls."""
    _, [job] = await _seed_group(session, count=1)
    await session.commit()
    job.status = RunStatus.RUNNING
    job.workflow_run_id = "run"
    job.external_ref = "before"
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
        session, job, "secured", preparing=True
    )
    assert recorded == [job.job_id]
