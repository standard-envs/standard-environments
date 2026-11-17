"""A run group's placement prices each sibling at its own launch need: the disk and
the sized machine type its own launch derives, not one sibling's times the count."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from test_placement_decision import (
    FakeCapacity,
    PlacementFakeRunner,
    _admit,
    _decision,
    _launch,
    _quota_paced,
    _seed_group,
    _service,
)

from ge_api.db.tables import JobLaunchNeed, JobSandboxImage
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
        """Quota from *capacity*; each job's need, or the exception it raises, from
        *needs*."""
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


class ImageSizedRunner(NeedsRunner):
    """A gcpbatch fake whose launch derives a 50 GB disk plus 200 GB per sandbox image,
    as a real launch's disk grows with the images it pulls."""

    async def launch_need(self, spec: JobSpec) -> LaunchNeed:
        """The need `submit` would derive from *spec*'s images now."""
        self.derived.append(spec.job_id)
        images = spec.environment_kwargs.get("images") or {}
        return LaunchNeed(boot_disk_gb=50 + 200 * len(images))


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
    await _admit(service, session, *jobs)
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
    await _admit(service, session, *jobs)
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
    await _admit(service, session, *jobs)
    await _launch(service, session, jobs[0])
    decision = await _decision(session, group_id)
    assert decision is not None and decision.candidate_index == 0
    paced = _quota_paced(decision)
    assert paced is not None
    assert (paced["metric"], paced["wave_size"]) == (BOOT_DISK_METRIC, 2)


async def test_a_sibling_whose_need_cannot_be_read_still_waits_at_the_group_size(
    session, users
) -> None:
    """A sibling whose task read fails at its admission still waits for capacity, is
    not stored and counts at the group's own 50 GB, so 150 GB of SSD holds all three."""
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
    await _admit(service, session, *jobs)
    assert jobs[1].wait_reason == jobs[2].wait_reason is not None
    await _launch(service, session, jobs[0])
    decision = await _decision(session, group_id)
    assert decision is not None and decision.region == "us-east1"
    assert decision.quota_paced_group_size is None
    stored = set(await session.scalars(sa.select(JobLaunchNeed.job_id)))
    assert stored == {jobs[0].job_id, jobs[2].job_id}


async def test_a_pick_derives_no_need_and_counts_an_unadmitted_sibling_at_group_size(
    session, users
) -> None:
    """A seed and a re-pick read kept needs and derive none: two admitted siblings (50,
    200 GB) and one not yet admitted, at the group's 50 GB, fit us-east1's 350 GB."""
    group_id, jobs = await _seed_group(session, count=3)
    await session.commit()
    disks = [50, 200, 500]
    runner = NeedsRunner(
        capacity=FakeCapacity(
            {
                "us-east1": {BOOT_DISK_METRIC: 350.0},
                "us-east4": {BOOT_DISK_METRIC: 1000.0},
            }
        ),
        needs={j.job_id: {"boot_disk_gb": d} for j, d in zip(jobs, disks, strict=True)},
    )
    service = _service(session, runner, gcp=_two_regions("e2-standard-4"))
    await _admit(service, session, jobs[0], jobs[1])
    assert runner.derived == [jobs[0].job_id, jobs[1].job_id]
    await _launch(service, session, jobs[0])
    decision = await _decision(session, group_id)
    assert decision is not None and decision.region == "us-east1"
    await session.refresh(jobs[0], ["sandbox_gpus", "sandbox_images"])
    fitted, *_ = await service._group_eligible_from(jobs[0], runner)(0, 3)
    assert fitted is not None and (fitted.index, fitted.available_vm_count) == (0, 3)
    assert runner.derived == [jobs[0].job_id, jobs[1].job_id]


async def test_a_re_pick_reads_the_same_amount_however_large_the_group(
    session, users
) -> None:
    """A re-pick over 2 or 8 siblings, one admitted, reads no task files and runs the
    same database statements: the kept needs come back in one query."""

    async def reads(size: int) -> int:
        """The statements one re-pick over *size* siblings sends to the database."""
        _, jobs = await _seed_group(session, count=size)
        await session.commit()
        runner = NeedsRunner(
            capacity=FakeCapacity({}),
            needs={j.job_id: {"boot_disk_gb": 50} for j in jobs},
        )
        service = _service(session, runner, gcp=_two_regions("e2-standard-4"))
        await _admit(service, session, jobs[0])
        await session.refresh(jobs[0], ["sandbox_gpus", "sandbox_images"])
        runner.derived.clear()
        statements: list[str] = []

        def note(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
            """Count each statement the pick sends to the database."""
            statements.append(statement)

        engine = (await session.connection()).sync_connection
        sa.event.listen(engine, "before_cursor_execute", note)
        try:
            fitted, *_ = await service._group_eligible_from(jobs[0], runner)(0, size)
        finally:
            sa.event.remove(engine, "before_cursor_execute", note)
        assert fitted is not None and fitted.available_vm_count == size
        assert runner.derived == []
        return len(statements)

    assert await reads(2) == await reads(8)


async def test_a_need_is_derived_with_no_transaction_open(
    session, users, monkeypatch
) -> None:
    """The admission's task reads run between transactions, never inside one and never
    inside the step's own locked session."""
    _, jobs = await _seed_group(session, count=1)
    await session.commit()
    seen: list[tuple[bool, int]] = []
    locked = [0]

    class Watching(NeedsRunner):
        """Notes the transaction state and owned-session depth while it derives."""

        async def launch_need(self, spec: JobSpec) -> LaunchNeed:
            """Derive as the table says, noting where it runs."""
            seen.append((session.in_transaction(), locked[0]))
            return await super().launch_need(spec)

    runner = Watching(
        capacity=FakeCapacity({}), needs={jobs[0].job_id: {"boot_disk_gb": 70}}
    )
    service = _service(session, runner, gcp=_two_regions("e2-standard-4"))
    owned = service._owned_session

    @contextlib.asynccontextmanager
    async def counted(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        """The step's owned session, counting how deep the derivation runs in one."""
        locked[0] += 1
        try:
            async with owned(*args, **kwargs) as inner:
                yield inner
        finally:
            locked[0] -= 1

    monkeypatch.setattr(service, "_owned_session", counted)
    await _admit(service, session, jobs[0])
    assert seen == [(False, 0)]
    assert await session.get(JobLaunchNeed, jobs[0].job_id) is not None


async def test_a_re_pick_sizes_each_sibling_from_its_stored_need(
    session, users
) -> None:
    """An 8-vCPU task and one naming n2-highmem-16 launch 8 + 16 vCPUs on n2-standard-4,
    past us-east1's 20; a re-pick reads that from the rows their admissions kept."""
    _, jobs = await _seed_group(session, count=2)
    await session.commit()
    await session.refresh(jobs[0], ["sandbox_gpus", "sandbox_images"])
    eight = {"cpus": 8, "memory_mib": 16384, "declared": True, "boot_disk_gb": 50}
    runner = NeedsRunner(
        capacity=FakeCapacity(
            {"us-east1": {"N2_CPUS": 20.0}, "us-east4": {"N2_CPUS": 64.0}}
        ),
        needs={
            jobs[0].job_id: eight,
            jobs[1].job_id: {**eight, "floor": "n2-highmem-16"},
        },
    )
    service = _service(session, runner, gcp=_two_regions("n2-standard-4"))
    await _admit(service, session, *jobs)
    pick = service._group_eligible_from(jobs[0], runner)
    first, *_ = await pick(0, 2)
    assert first is not None and (first.index, first.available_vm_count) == (1, 2)
    runner.needs = {j.job_id: OSError("task files unreadable") for j in jobs}
    again, *_ = await pick(0, 2)
    assert again is not None and (again.index, again.available_vm_count) == (1, 2)


async def test_a_stored_need_reads_back_every_field(session, users) -> None:
    """Every field a need sizes by is kept: a stored need reads back as derived."""
    group_id, jobs = await _seed_group(session, count=1)
    need = LaunchNeed(
        cpus=6,
        memory_mib=12288,
        at_once=3,
        declared=True,
        reserve=True,
        floor="n2-highmem-16",
        boot_disk_gb=70,
    )
    await store.record_launch_needs(session, {jobs[0].job_id: need})
    await session.commit()
    assert await store.run_group_launch_needs(session, group_id) == {
        jobs[0].job_id: need
    }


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


async def test_a_sibling_still_publishing_images_is_priced_once_they_bind(
    session, users
) -> None:
    """A sibling waiting on its images keeps no need and counts at the group's 50 GB;
    once they bind its admission keeps 250 GB, and the re-pick leaves us-east1's 200."""
    group_id, jobs = await _seed_group(session, count=2)
    jobs[1].wait_reason = "image_publish"
    await session.commit()
    runner = ImageSizedRunner(
        capacity=FakeCapacity(
            {
                "us-east1": {BOOT_DISK_METRIC: 200.0},
                "us-east4": {BOOT_DISK_METRIC: 1000.0},
            }
        ),
        needs={},
    )
    service = _service(session, runner, gcp=_two_regions("e2-standard-4"))
    await _admit(service, session, *jobs)
    await _launch(service, session, jobs[0])
    decision = await _decision(session, group_id)
    assert decision is not None and decision.region == "us-east1"
    stored = set(await session.scalars(sa.select(JobLaunchNeed.job_id)))
    assert stored == {jobs[0].job_id}
    session.add(
        JobSandboxImage(
            job_id=jobs[1].job_id,
            reference="task-env:latest",
            registry_reference="us-docker.pkg.dev/ge/tasks/task-env@sha256:" + "a" * 64,
        )
    )
    jobs[1].wait_reason = None
    await session.commit()
    # The publish step refreshes the job's images after binding them; this does too.
    await session.refresh(jobs[1], ["sandbox_images"])
    await _admit(service, session, jobs[1])
    await session.refresh(jobs[0], ["sandbox_gpus", "sandbox_images"])
    fitted, *_ = await service._group_eligible_from(jobs[0], runner)(0, 2)
    assert fitted is not None and fitted.index == 1
