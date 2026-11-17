"""A run group's placement prices each sibling at its own launch need: the disk and
the sized machine type its own launch derives, not one sibling's times the count."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import sqlalchemy as sa
from test_placement_decision import (
    FakeCapacity,
    PlacementFakeRunner,
    _decision,
    _launch,
    _quota_paced,
    _seed_group,
    _service,
)

from ge_api.db.tables import JobLaunchNeed
from ge_core.config import GcpBatchSettings
from ge_core.gcp_batch.placement import BOOT_DISK_METRIC, PlacementCandidate
from ge_core.gcp_batch.shape import LaunchNeed
from ge_core.ports.runner import JobSpec
from ge_worker import store


def _two_regions(machine_type: str) -> GcpBatchSettings:
    """us-east1 then us-east4, each trying *machine_type* in one zone."""
    return GcpBatchSettings(
        machine_type=machine_type,
        placements=[
            PlacementCandidate(
                region="us-east1", zones=["us-east1-b"], machine_types=[machine_type]
            ),
            PlacementCandidate(
                region="us-east4", zones=["us-east4-a"], machine_types=[machine_type]
            ),
        ],
    )


class NeedsRunner(PlacementFakeRunner):
    """A gcpbatch fake whose launch derives each job's need from a table; an
    exception in the table is raised, as a failed task read would be."""

    def __init__(
        self, *, capacity: FakeCapacity, needs: dict[UUID, dict[str, Any] | Exception]
    ):
        super().__init__(capacity=capacity)
        self.needs = needs
        self.derived: list[UUID] = []

    async def launch_need(self, spec: JobSpec) -> LaunchNeed:
        """The need `submit` would derive for *spec*, recording each derivation."""
        self.derived.append(spec.job_id)
        need = self.needs[spec.job_id]
        if isinstance(need, Exception):
            raise need
        return LaunchNeed(**need)


async def test_a_seed_counts_each_siblings_own_disk(session, users) -> None:
    """us-east1's 200 GB of SSD holds three 50 GB disks, the seeding sibling's times
    three, but not 50 + 200 + 200; the group is seeded in us-east4, which holds all."""
    group_id, jobs = await _seed_group(session, count=3)
    await session.commit()
    disks = [50, 200, 200]
    runner = NeedsRunner(
        capacity=FakeCapacity(
            {
                "us-east1": {BOOT_DISK_METRIC: 200.0},
                "us-east4": {BOOT_DISK_METRIC: 1000.0},
            }
        ),
        needs={j.job_id: {"boot_disk_gb": d} for j, d in zip(jobs, disks, strict=True)},
    )
    service = _service(session, runner, gcp=_two_regions("e2-standard-4"))
    await _launch(service, session, jobs[0])
    decision = await _decision(session, group_id)
    assert decision is not None
    assert (decision.candidate_index, decision.region) == (1, "us-east4")
    assert decision.quota_paced_group_size is None


async def test_a_seed_counts_each_sibling_at_the_type_its_task_sizes_up_to(
    session, users
) -> None:
    """Three 8-vCPU tasks on n2-standard-4 launch n2-standard-8: 24 vCPUs, past
    us-east1's 16 though three n2-standard-4s would fit, so us-east4 is seeded."""
    group_id, jobs = await _seed_group(session, count=3)
    await session.commit()
    eight = {"cpus": 8, "memory_mib": 16384, "declared": True, "boot_disk_gb": 50}
    runner = NeedsRunner(
        capacity=FakeCapacity(
            {"us-east1": {"N2_CPUS": 16.0}, "us-east4": {"N2_CPUS": 64.0}}
        ),
        needs={j.job_id: eight for j in jobs},
    )
    service = _service(session, runner, gcp=_two_regions("n2-standard-4"))
    await _launch(service, session, jobs[0])
    decision = await _decision(session, group_id)
    assert decision is not None
    assert (decision.candidate_index, decision.region) == (1, "us-east4")
    assert decision.machine_type == "n2-standard-4"


async def test_a_seed_paces_the_wave_smallest_sibling_first(session, users) -> None:
    """300 GB of SSD takes the two 100 GB siblings first, where taking 250 first would
    leave room for one; the 250 GB sibling waits, and SSD is the row that stopped it."""
    group_id, jobs = await _seed_group(session, count=3)
    await session.commit()
    disks = [100, 100, 250]
    runner = NeedsRunner(
        capacity=FakeCapacity(
            {
                "us-east1": {BOOT_DISK_METRIC: 300.0},
                "us-east4": {BOOT_DISK_METRIC: 300.0},
            }
        ),
        needs={j.job_id: {"boot_disk_gb": d} for j, d in zip(jobs, disks, strict=True)},
    )
    service = _service(session, runner, gcp=_two_regions("e2-standard-4"))
    await _launch(service, session, jobs[0])
    decision = await _decision(session, group_id)
    assert decision is not None and decision.candidate_index == 0
    paced = _quota_paced(decision)
    assert paced is not None
    assert (paced["metric"], paced["wave_size"]) == (BOOT_DISK_METRIC, 2)


async def test_a_sibling_whose_need_cannot_be_read_does_not_fail_the_seed(
    session, users
) -> None:
    """A sibling whose task read fails counts at the group's own 50 GB and is not
    stored, so the seeding sibling still decides the group on 150 GB of SSD."""
    group_id, jobs = await _seed_group(session, count=3)
    await session.commit()
    runner = NeedsRunner(
        capacity=FakeCapacity(
            {"us-east1": {BOOT_DISK_METRIC: 150.0}, "us-east4": {BOOT_DISK_METRIC: 0.0}}
        ),
        needs={
            jobs[0].job_id: {"boot_disk_gb": 50},
            jobs[1].job_id: OSError("task files unreadable"),
            jobs[2].job_id: {"boot_disk_gb": 50},
        },
    )
    service = _service(session, runner, gcp=_two_regions("e2-standard-4"))
    await _launch(service, session, jobs[0])
    decision = await _decision(session, group_id)
    assert decision is not None and decision.region == "us-east1"
    assert decision.quota_paced_group_size is None
    stored = set(await session.scalars(sa.select(JobLaunchNeed.job_id)))
    assert stored == {jobs[0].job_id, jobs[2].job_id}


async def test_a_re_pick_counts_each_siblings_need_derived_once(session, users) -> None:
    """The re-pick sums every sibling's own disk (450 GB, past us-east1's 200) and
    reads the needs stored the first time, deriving none again."""
    _, jobs = await _seed_group(session, count=3)
    await session.commit()
    await session.refresh(jobs[0], ["sandbox_gpus", "sandbox_images"])
    disks = [50, 200, 200]
    runner = NeedsRunner(
        capacity=FakeCapacity(
            {
                "us-east1": {BOOT_DISK_METRIC: 200.0},
                "us-east4": {BOOT_DISK_METRIC: 1000.0},
            }
        ),
        needs={j.job_id: {"boot_disk_gb": d} for j, d in zip(jobs, disks, strict=True)},
    )
    service = _service(session, runner, gcp=_two_regions("e2-standard-4"))
    pick = service._group_eligible_from(jobs[0], runner)
    fitted, *_ = await pick(0, 3)
    assert fitted is not None
    assert (fitted.index, fitted.available_vm_count) == (1, 3)
    assert sorted(runner.derived) == sorted(j.job_id for j in jobs)
    again, *_ = await pick(0, 3)
    assert again is not None and again.index == 1
    assert len(runner.derived) == 3


async def test_a_re_pick_reads_its_siblings_once(session, users, monkeypatch) -> None:
    """The re-pick reads its siblings once, with their stored needs; it never runs the
    separate sibling count, whose number it would throw away."""
    _, jobs = await _seed_group(session, count=2)
    await session.commit()
    await session.refresh(jobs[0], ["sandbox_gpus", "sandbox_images"])
    counted: list[UUID] = []
    real = store.run_group_vm_count

    async def count(session, group_id: UUID) -> int:
        """The real count, noting each call."""
        counted.append(group_id)
        return await real(session, group_id)

    monkeypatch.setattr(store, "run_group_vm_count", count)
    runner = NeedsRunner(
        capacity=FakeCapacity(
            {
                "us-east1": {BOOT_DISK_METRIC: 1000.0},
                "us-east4": {BOOT_DISK_METRIC: 1000.0},
            }
        ),
        needs={j.job_id: {"boot_disk_gb": 50} for j in jobs},
    )
    service = _service(session, runner, gcp=_two_regions("e2-standard-4"))
    fitted, *_ = await service._group_eligible_from(jobs[0], runner)(0, 2)
    assert fitted is not None and fitted.available_vm_count == 2
    assert counted == []
