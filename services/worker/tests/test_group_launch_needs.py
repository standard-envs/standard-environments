"""A run group's placement prices each sibling at its own launch need: the disk and
the sized machine type its own launch derives, not one sibling's times the count."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.engine import Result
from sqlalchemy.orm import ORMExecuteState, Session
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

from ge_api.db.tables import (
    JobLaunchNeed,
    JobProviderPhase,
    JobSandboxGpu,
    JobSandboxImage,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptInitialJob,
    RunGroupAttemptSlot,
    RunGroupTarget,
)
from ge_core.config import GcpBatchSettings
from ge_core.gcp_batch.machine_types import launched_on
from ge_core.gcp_batch.placement import (
    BOOT_DISK_METRIC,
    PlacementCandidate,
    phase_placement,
)
from ge_core.gcp_batch.shape import LaunchNeed, at_once_of, trial_count
from ge_core.harbor.lane_reservation import LANE_RESERVATION_KEY
from ge_core.ports.runner import JobSpec, RunStatus
from ge_worker import store
from ge_worker.service import _sibling_needs
from ge_worker.studio_admission import reserve_lanes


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
        self,
        *,
        capacity: FakeCapacity,
        needs: dict[UUID, dict[str, Any] | Exception | None],
        handle_disks: dict[UUID, int] | None = None,
        handle_types: dict[UUID, tuple[str, bool] | Exception] | None = None,
    ):
        """Quota from *capacity*; each job's need, or the exception it raises, from
        *needs*; each launched job's handle disk and agent type from the last two."""
        super().__init__(capacity=capacity)
        self.needs = needs
        self.handle_disks = handle_disks or {}
        self.handle_types = handle_types or {}
        self.derived: list[UUID] = []

    async def launch_need(self, spec: JobSpec) -> LaunchNeed | None:
        """The need `submit` would derive for *spec*, or None for a read that fell back,
        recording each derivation."""
        self.derived.append(spec.job_id)
        need = self.needs[spec.job_id]
        if isinstance(need, Exception):
            raise need
        return None if need is None else LaunchNeed(**need)

    async def handle_boot_disk(self, job_id: UUID) -> int | None:
        """The disk *job_id*'s stored handle launches with; None before it has one."""
        return self.handle_disks.get(job_id)

    async def handle_launch_type(self, job_id: UUID) -> tuple[str, bool] | None:
        """The agent type *job_id*'s stored handle launches and whether its task sized
        it; None before it has one, and an exception in the table is raised."""
        launched = self.handle_types.get(job_id)
        if isinstance(launched, Exception):
            raise launched
        return launched


class TrialsRunner(NeedsRunner):
    """A gcpbatch fake running four trials per VM unless a job's row allows fewer, as
    the runner's own concurrency does."""

    def at_once(self, trials: int, stated: Any) -> int:
        """How many of a job's *trials* share a VM; four is this runner's own."""
        return at_once_of(trials, stated, 4)

    async def launch_need(self, spec: JobSpec) -> LaunchNeed:
        """The table's need with *spec*'s trials, at the trials per VM it allows now."""
        need = await super().launch_need(spec)
        assert need is not None
        config = spec.harbor_job_config
        trials = trial_count(config)
        at_once = self.at_once(trials, config.get(LANE_RESERVATION_KEY))
        return replace(need, trials=trials, at_once=at_once)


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


async def test_a_seed_counts_an_unread_sibling_at_the_seeding_jobs_kept_disk(
    session, users
) -> None:
    """The seeding job kept 140 GB and its sibling's read fell back: the sibling counts
    140 GB too, so us-east1's 200 GB holds one VM and us-east4 is seeded."""
    group_id, jobs = await _seed_group(session, count=2)
    await session.commit()
    runner = NeedsRunner(
        capacity=FakeCapacity(
            {
                "us-east1": {BOOT_DISK_METRIC: 200.0},
                "us-east4": {BOOT_DISK_METRIC: 1000.0},
            }
        ),
        needs={jobs[0].job_id: {"boot_disk_gb": 140}, jobs[1].job_id: None},
    )
    service = _service(session, runner, gcp=_two_regions("e2-standard-4"))
    await _admit(service, session, *jobs)
    await _launch(service, session, jobs[0])
    decision = await _decision(session, group_id)
    assert decision is not None
    assert (decision.candidate_index, decision.region) == (1, "us-east4")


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
    """A re-pick over 2 or 8 siblings of one shape, all but one admitted, reads no task
    files and runs the same statements returning the same rows: one row a shape."""

    async def reads(size: int) -> tuple[int, int]:
        """The statements one re-pick over *size* siblings sends to the database, and
        the rows they return."""
        _, jobs = await _seed_group(session, count=size)
        await session.commit()
        runner = NeedsRunner(
            capacity=FakeCapacity({}),
            needs={j.job_id: {"boot_disk_gb": 50} for j in jobs},
        )
        service = _service(session, runner, gcp=_two_regions("e2-standard-4"))
        await _admit(service, session, *jobs[:-1])
        await session.refresh(jobs[0], ["sandbox_gpus", "sandbox_images"])
        runner.derived.clear()
        statements: list[str] = []
        rows: list[int] = []

        def note(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
            """Count each statement the pick sends to the database."""
            statements.append(statement)

        def returned(state: ORMExecuteState) -> Result[Any] | None:
            """Count the rows each select the pick runs returns, handing them on."""
            if not state.is_select:
                return None
            frozen = state.invoke_statement().freeze()
            rows.append(len(frozen.rewrite_rows()))
            return frozen()

        engine = (await session.connection()).sync_connection
        sa.event.listen(engine, "before_cursor_execute", note)
        sa.event.listen(Session, "do_orm_execute", returned)
        try:
            fitted, *_ = await service._group_eligible_from(jobs[0], runner)(0, size)
        finally:
            sa.event.remove(Session, "do_orm_execute", returned)
            sa.event.remove(engine, "before_cursor_execute", note)
        assert fitted is not None and fitted.available_vm_count == size
        assert runner.derived == []
        return len(statements), sum(rows)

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

        async def launch_need(self, spec: JobSpec) -> LaunchNeed | None:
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
    """Every field a need sizes by is kept and reads back as derived, with the row's
    lane stamp; trials per VM are not kept, since a claim can still lower them."""
    group_id, jobs = await _seed_group(session, count=2)
    jobs[0].harbor_job_config = {**jobs[0].harbor_job_config, LANE_RESERVATION_KEY: 2}
    need = LaunchNeed(
        cpus=6,
        memory_mib=12288,
        trials=6,
        declared=True,
        reserve=True,
        floor="n2-highmem-16",
        boot_disk_gb=70,
        submitted_on="n2-standard-4",
        own_type="e2-standard-4",
    )
    await store.record_launch_needs(session, {jobs[0].job_id: replace(need, at_once=3)})
    await session.commit()
    assert await store.run_group_launch_needs(session, group_id) == (1, [(need, 2, 1)])


async def test_a_gpu_sibling_is_read_back_apart_from_a_cpu_one_of_the_same_size(
    session, users
) -> None:
    """A GPU agent's need and a CPU job's with no sizes differ only in `own_type`, and
    a pick reads them as two shapes, one sibling each."""
    group_id, jobs = await _seed_group(session, count=2)
    gpu = LaunchNeed(boot_disk_gb=50, own_type="g2-standard-8", own_gpu_types="L4,T4")
    cpu = replace(gpu, own_type="e2-standard-4", own_gpu_types=None)
    await store.record_launch_needs(session, {jobs[0].job_id: gpu, jobs[1].job_id: cpu})
    await session.commit()
    _, rows = await store.run_group_launch_needs(session, group_id)
    assert sorted(
        (need.own_type, need.own_gpu_types, siblings) for need, _, siblings in rows
    ) == [("e2-standard-4", None, 1), ("g2-standard-8", "L4,T4", 1)]


async def test_a_cpu_group_re_picks_the_region_holding_its_gpu_siblings_l4(
    session, users
) -> None:
    """Two CPU siblings and a GPU one: us-east1 has no L4 row, so the group goes to
    us-east4, whose one L4 holds the third."""
    _, jobs = await _seed_group(session, count=3)
    await session.commit()
    await session.refresh(jobs[0], ["sandbox_gpus", "sandbox_images"])
    cpu = {
        "cpus": 4,
        "memory_mib": 8192,
        "declared": True,
        "boot_disk_gb": 50,
        "own_type": "e2-standard-4",
    }
    gpu = {"boot_disk_gb": 50, "own_type": "g2-standard-8"}
    runner = NeedsRunner(
        capacity=FakeCapacity({"us-east4": {"NVIDIA_L4_GPUS": 1.0}}),
        needs={jobs[0].job_id: cpu, jobs[1].job_id: cpu, jobs[2].job_id: gpu},
    )
    service = _service(session, runner, gcp=_two_regions("e2-standard-4"))
    await _admit(service, session, *jobs)
    pick = service._group_eligible_from(jobs[0], runner)
    first, *_ = await pick(0, 3)
    assert first is not None and (first.index, first.available_vm_count) == (1, 3)


async def test_a_gpu_group_re_picks_the_region_holding_its_cpu_siblings(
    session, users
) -> None:
    """A group decided on an L4 shape with two CPU siblings: us-east1 has CPUS for one
    4-vCPU VM, so the group goes to us-east4, which holds all three."""
    _, jobs = await _seed_group(session, count=3)
    session.add(
        JobSandboxGpu(job_id=jobs[0].job_id, phase="agent", count=1, gpu_types=["L4"])
    )
    await session.commit()
    await session.refresh(jobs[0], ["sandbox_gpus", "sandbox_images"])
    cpu = {
        "cpus": 4,
        "memory_mib": 8192,
        "declared": True,
        "boot_disk_gb": 50,
        "own_type": "e2-standard-4",
    }
    runner = NeedsRunner(
        capacity=FakeCapacity(
            {
                "us-east1": {"CPUS": 4.0, "NVIDIA_L4_GPUS": 4.0},
                "us-east4": {"NVIDIA_L4_GPUS": 4.0},
            }
        ),
        needs={
            jobs[0].job_id: {"boot_disk_gb": 50, "own_type": "g2-standard-4"},
            jobs[1].job_id: cpu,
            jobs[2].job_id: cpu,
        },
    )
    service = _service(session, runner, gcp=_two_regions("e2-standard-4"))
    await _admit(service, session, *jobs)
    pick = service._group_eligible_from(jobs[0], runner)
    first, *_ = await pick(0, 3)
    assert first is not None and (first.index, first.available_vm_count) == (1, 3)


async def _gpu_group_on_candidate_types(session, headroom):
    """A GPU sibling and two unnamed CPU siblings, default e2-standard-4 while each
    candidate tries n2-standard-8, with *headroom* per region; its service and jobs."""
    _, jobs = await _seed_group(session, count=3)
    session.add(
        JobSandboxGpu(job_id=jobs[0].job_id, phase="agent", count=1, gpu_types=["L4"])
    )
    await session.commit()
    await session.refresh(jobs[0], ["sandbox_gpus", "sandbox_images"])
    cpu = {"boot_disk_gb": 50, "own_type": "e2-standard-4"}
    runner = NeedsRunner(
        capacity=FakeCapacity(headroom),
        needs={
            jobs[0].job_id: {"boot_disk_gb": 50, "own_type": "g2-standard-4"},
            jobs[1].job_id: cpu,
            jobs[2].job_id: cpu,
        },
    )
    gcp = _two_regions("n2-standard-8").model_copy(
        update={"machine_type": "e2-standard-4"}
    )
    service = _service(session, runner, gcp=gcp)
    await _admit(service, session, *jobs)
    return service, runner, gcp, jobs


async def test_a_gpu_group_re_pick_prices_a_cpu_sibling_on_the_candidates_own_type(
    session, users
) -> None:
    """Default e2-standard-4 but each candidate tries n2-standard-8: us-east1 has CPUS
    to spare and no N2_CPUS, so the group goes to us-east4 (#2326)."""
    service, runner, _, jobs = await _gpu_group_on_candidate_types(
        session,
        {
            "us-east1": {"N2_CPUS": 0.0, "NVIDIA_L4_GPUS": 4.0},
            "us-east4": {"NVIDIA_L4_GPUS": 4.0},
        },
    )
    first, *_ = await service._group_eligible_from(jobs[0], runner)(0, 3)
    assert first is not None and (first.index, first.available_vm_count) == (1, 3)


async def test_a_gpu_group_with_no_room_waits_on_the_candidates_cpu_row(
    session, users
) -> None:
    """With the GPU sibling done and no N2_CPUS left, the verdict names it, not CPUS."""
    service, runner, _, jobs = await _gpu_group_on_candidate_types(
        session,
        {
            "us-east1": {"N2_CPUS": 0.0, "NVIDIA_L4_GPUS": 4.0},
            "us-east4": {"N2_CPUS": 0.0, "NVIDIA_L4_GPUS": 4.0},
        },
    )
    jobs[0].status = RunStatus.SUCCEEDED
    await session.commit()
    await session.refresh(jobs[0], ["sandbox_gpus", "sandbox_images"])
    fitted, metric, *_ = await service._group_eligible_from(jobs[0], runner)(0, 2)
    assert (fitted, metric) == (None, "N2_CPUS")


async def test_a_gpu_groups_first_placement_prices_a_cpu_sibling_on_the_candidates_type(
    session, users
) -> None:
    """The first sibling's sweep skips us-east1, which has no N2_CPUS, as a re-pick."""
    service, runner, gcp, _ = await _gpu_group_on_candidate_types(
        session,
        {
            "us-east1": {"N2_CPUS": 0.0, "NVIDIA_L4_GPUS": 4.0},
            "us-east4": {"NVIDIA_L4_GPUS": 4.0},
        },
    )
    led, requested = phase_placement(
        gcp, {"gpus": {"agent": {"count": 1, "types": ["L4"]}}}
    )
    cpu = LaunchNeed(boot_disk_gb=50, own_type="e2-standard-4")
    first = await service._first_eligible_placement(
        runner,
        settings=led,
        requested_machine_type=requested,
        vm_count=3,
        needs={LaunchNeed(boot_disk_gb=50, own_type="g2-standard-4"): 1, cpu: 2},
    )
    assert (first.index, first.available_vm_count) == (1, 3)


async def test_a_gpu_groups_launched_cpu_sibling_follows_on_the_candidates_type(
    session, users
) -> None:
    """Launched after the GPU sibling, a CPU sibling notes the group's GPU shape, and a
    re-pick still counts it on n2-standard-8: us-east1 has N2_CPUS, no CPUS (#2326)."""
    service, runner, _, jobs = await _gpu_group_on_candidate_types(
        session,
        {
            "us-east1": {"CPUS": 0.0, "N2_CPUS": 16.0, "NVIDIA_L4_GPUS": 4.0},
            "us-east4": {"CPUS": 0.0, "N2_CPUS": 0.0, "NVIDIA_L4_GPUS": 4.0},
        },
    )
    await _launch(service, session, jobs[0])
    await _launch(service, session, jobs[1])
    kept = await session.get(JobLaunchNeed, jobs[1].job_id)
    assert kept is not None and kept.submitted_on == "g2-standard-4"
    await session.refresh(jobs[0], ["sandbox_gpus", "sandbox_images"])
    again, *_ = await service._group_eligible_from(jobs[0], runner)(0, 3)
    assert again is not None and (again.index, again.available_vm_count) == (0, 3)


async def test_a_re_pick_counts_the_trials_per_vm_a_lane_reservation_left(
    session, users
) -> None:
    """Two-attempt 2-vCPU siblings admitted two trials per VM keep e2-standard-4; once a
    lane reservation stamps one trial, each sizes to e2-standard-2 and both fit 4."""
    _, jobs = await _seed_group(session, count=2)
    for job in jobs:
        job.harbor_job_config = {**job.harbor_job_config, "n_attempts": 2}
    await session.commit()
    runner = TrialsRunner(
        capacity=FakeCapacity({"us-east1": {"CPUS": 4.0}, "us-east4": {"CPUS": 0.0}}),
        needs={
            j.job_id: {
                "cpus": 2,
                "memory_mib": 4096,
                "declared": True,
                "boot_disk_gb": 50,
            }
            for j in jobs
        },
    )
    service = _service(session, runner, gcp=_two_regions("e2-standard-4"))
    await _admit(service, session, *jobs)
    await session.refresh(jobs[0], ["sandbox_gpus", "sandbox_images"])
    pick = service._group_eligible_from(jobs[0], runner)
    before, *_ = await pick(0, 2)
    assert before is not None and (before.index, before.available_vm_count) == (0, 1)
    for job in jobs:
        reserve_lanes(job, 1)
    await session.commit()
    await session.refresh(jobs[0], ["sandbox_gpus", "sandbox_images"])
    after, *_ = await pick(0, 2)
    assert after is not None and (after.index, after.available_vm_count) == (0, 2)


async def test_a_re_pick_counts_each_siblings_own_lane_stamp(session, users) -> None:
    """Three two-attempt 2-vCPU siblings keep e2-standard-4; one trial stamped on one
    sizes only it to e2-standard-2, so 6 vCPUs hold two VMs, not one or three."""
    _, jobs = await _seed_group(session, count=3)
    for job in jobs:
        job.harbor_job_config = {**job.harbor_job_config, "n_attempts": 2}
    await session.commit()
    runner = TrialsRunner(
        capacity=FakeCapacity({"us-east1": {"CPUS": 6.0}, "us-east4": {"CPUS": 0.0}}),
        needs={
            j.job_id: {
                "cpus": 2,
                "memory_mib": 4096,
                "declared": True,
                "boot_disk_gb": 50,
            }
            for j in jobs
        },
    )
    service = _service(session, runner, gcp=_two_regions("e2-standard-4"))
    await _admit(service, session, *jobs)
    await session.refresh(jobs[0], ["sandbox_gpus", "sandbox_images"])
    pick = service._group_eligible_from(jobs[0], runner)
    before, *_ = await pick(0, 3)
    assert before is not None and (before.index, before.available_vm_count) == (0, 1)
    reserve_lanes(jobs[2], 1)
    await session.commit()
    await session.refresh(jobs[0], ["sandbox_gpus", "sandbox_images"])
    after, *_ = await pick(0, 3)
    assert after is not None and (after.index, after.available_vm_count) == (0, 2)


async def test_a_launched_sibling_is_priced_at_its_follow_on_a_re_pick(
    session, users
) -> None:
    """A 16-vCPU, 128 GiB sibling launched on e2-standard-4 keeps that type; when E2
    fills, the re-pick counts its follow, n2-highmem-16, in N2's 16 vCPUs."""
    _, [job] = await _seed_group(session, count=1)
    await session.commit()
    capacity = FakeCapacity({"us-east1": {"CPUS": 64.0}, "us-east4": {"N2_CPUS": 16.0}})
    runner = NeedsRunner(
        capacity=capacity,
        needs={
            job.job_id: {
                "cpus": 16,
                "memory_mib": 131072,
                "declared": True,
                "boot_disk_gb": 50,
            }
        },
    )
    gcp = GcpBatchSettings(
        machine_type="e2-standard-4",
        placements=[
            PlacementCandidate(
                region="us-east1", zones=["us-east1-b"], machine_types=["e2-standard-4"]
            ),
            PlacementCandidate(
                region="us-east4", zones=["us-east4-a"], machine_types=["n2-standard-4"]
            ),
        ],
    )
    service = _service(session, runner, gcp=gcp)
    await _admit(service, session, job)
    await _launch(service, session, job)
    kept = await session.get(JobLaunchNeed, job.job_id)
    assert kept is not None and kept.submitted_on == "e2-standard-4"
    capacity.headroom["us-east1"] = {"CPUS": 0.0}
    await session.refresh(job, ["sandbox_gpus", "sandbox_images"])
    fitted, *_ = await service._group_eligible_from(job, runner)(0, 1)
    assert fitted is not None and (fitted.index, fitted.available_vm_count) == (1, 1)


async def test_a_launched_sibling_with_no_kept_need_counts_its_handles_disk(
    session, users
) -> None:
    """Admission keeps no need for a sibling whose read fell back; launched on 140 GB,
    the re-pick counts its handle's disk and leaves us-east1's 100 GB for us-east4."""
    _, [job] = await _seed_group(session, count=1)
    await session.commit()
    runner = NeedsRunner(
        capacity=FakeCapacity(
            {
                "us-east1": {BOOT_DISK_METRIC: 100.0},
                "us-east4": {BOOT_DISK_METRIC: 200.0},
            }
        ),
        needs={job.job_id: None},
        handle_disks={job.job_id: 140},
    )
    service = _service(session, runner, gcp=_two_regions("e2-standard-4"))
    await _admit(service, session, job)
    await _launch(service, session, job)
    assert await session.get(JobLaunchNeed, job.job_id) is None
    await session.refresh(job, ["sandbox_gpus", "sandbox_images"])
    fitted, *_ = await service._group_eligible_from(job, runner)(0, 1)
    assert fitted is not None and fitted.region == "us-east4"


def _lose_type_notes(monkeypatch) -> None:
    """Make every launch's type note fail, as a lost database connection would."""

    async def refused(session, job_id: UUID, machine_type: str) -> None:
        """The note's write, refused."""
        raise ConnectionError("connection lost")

    monkeypatch.setattr(store, "record_submitted_on", refused)


async def test_a_launch_whose_type_note_failed_follows_its_handles_type(
    session, users, monkeypatch
) -> None:
    """A 4-vCPU, 8 GiB sibling launched unresized on e2-standard-4 lost its note: its
    handle's type has it follow us-east4's e2-standard-8 at 8 vCPUs, past its 6."""
    _, [job] = await _seed_group(session, count=1)
    await session.commit()
    capacity = FakeCapacity({"us-east1": {"CPUS": 64.0}, "us-east4": {"CPUS": 6.0}})
    runner = NeedsRunner(
        capacity=capacity,
        needs={
            job.job_id: {
                "cpus": 4,
                "memory_mib": 8192,
                "declared": True,
                "boot_disk_gb": 50,
            }
        },
        handle_types={job.job_id: ("e2-standard-4", False)},
    )
    gcp = GcpBatchSettings(
        machine_type="e2-standard-4",
        placements=[
            PlacementCandidate(
                region="us-east1", zones=["us-east1-b"], machine_types=["e2-standard-4"]
            ),
            PlacementCandidate(
                region="us-east4", zones=["us-east4-a"], machine_types=["e2-standard-8"]
            ),
        ],
    )
    service = _service(session, runner, gcp=gcp)
    _lose_type_notes(monkeypatch)
    await _admit(service, session, job)
    await _launch(service, session, job)
    kept = await session.get(JobLaunchNeed, job.job_id)
    assert kept is not None and kept.submitted_on is None
    capacity.headroom["us-east1"] = {"CPUS": 0.0}
    await session.refresh(job, ["sandbox_gpus", "sandbox_images"])
    fitted, metric, *_ = await service._group_eligible_from(job, runner)(0, 1)
    assert (fitted, metric) == (None, "CPUS")


async def test_a_resized_launch_whose_type_note_failed_follows_its_own_type(
    session, users, monkeypatch
) -> None:
    """An 8-vCPU sibling its task resized to e2-standard-8 lost its note: its handle
    keeps it at e2-standard-8 on the group's e2-standard-4, not that type."""
    group_id, [job] = await _seed_group(session, count=1)
    await session.commit()
    runner = NeedsRunner(
        capacity=FakeCapacity({"us-east1": {"CPUS": 64.0}}),
        needs={
            job.job_id: {
                "cpus": 8,
                "memory_mib": 16384,
                "declared": True,
                "boot_disk_gb": 50,
            }
        },
        handle_types={job.job_id: ("e2-standard-8", True)},
    )
    service = _service(session, runner, gcp=_two_regions("e2-standard-4"))
    _lose_type_notes(monkeypatch)
    await _admit(service, session, job)
    await _launch(service, session, job)
    needs = await _sibling_needs(session, group_id, runner)
    [(need, siblings)] = needs.items()
    assert siblings == 1 and launched_on(need, "e2-standard-4") == "e2-standard-8"


async def test_a_launch_whose_note_and_handle_read_fail_keeps_its_need(
    session, users, monkeypatch
) -> None:
    """A launch that lost its `submitted_on` note and whose handle read raises still
    counts once, at its kept need."""
    group_id, [job] = await _seed_group(session, count=1)
    await session.commit()
    need: dict[str, Any] = {
        "cpus": 4,
        "memory_mib": 8192,
        "declared": True,
        "boot_disk_gb": 50,
    }
    runner = NeedsRunner(
        capacity=FakeCapacity({"us-east1": {"CPUS": 64.0}}),
        needs={job.job_id: need},
        handle_types={job.job_id: ConnectionError("handle store unreachable")},
    )
    service = _service(session, runner, gcp=_two_regions("e2-standard-4"))
    _lose_type_notes(monkeypatch)
    await _admit(service, session, job)
    await _launch(service, session, job)
    kept = await session.get(JobLaunchNeed, job.job_id)
    assert kept is not None and kept.submitted_on is None and job.external_ref
    assert await _sibling_needs(session, group_id, runner) == {LaunchNeed(**need): 1}


async def _add_target(session, group_id: UUID, jobs: list[JobSubmission]) -> None:
    """Give *group_id* a second target and each of *jobs* a slot there, as
    `finalize_run_group` gives each task's one job a slot per target."""
    group = await session.get(RunGroup, group_id)
    group.target_count = 2
    group.planned_trial_count = group.selected_task_count * 2 * group.n_attempts
    session.add(RunGroupTarget(group_id=group_id, ordinal=1, harness="nop"))
    await session.flush()
    for job in jobs:
        slot = RunGroupAttemptSlot(
            slot_id=uuid4(),
            group_id=group_id,
            task_id=job.task_id,
            target_ordinal=1,
            sample_ordinal=0,
        )
        session.add(slot)
        await session.flush()
        session.add(
            RunGroupAttemptInitialJob(
                slot_id=slot.slot_id,
                group_id=group_id,
                task_id=job.task_id,
                job_id=job.job_id,
            )
        )
        session.add(
            RunGroupAttemptExecution(
                slot_id=slot.slot_id,
                attempt_number=0,
                group_id=group_id,
                task_id=job.task_id,
                job_id=job.job_id,
            )
        )
        await session.flush()
        session.add(
            RunGroupAttemptCurrentExecution(
                slot_id=slot.slot_id, attempt_number=0, job_id=job.job_id
            )
        )
    await session.flush()


async def test_a_launch_holding_two_slots_is_read_back_once(
    session, users, monkeypatch
) -> None:
    """A launch that lost its `submitted_on` note counts once at its handle's type,
    however many slots it holds, and the sibling sharing its kept need still counts."""
    group_id, jobs = await _seed_group(session, count=2)
    await _add_target(session, group_id, jobs)
    await session.commit()
    need: dict[str, Any] = {
        "cpus": 4,
        "memory_mib": 8192,
        "declared": True,
        "boot_disk_gb": 50,
    }
    runner = NeedsRunner(
        capacity=FakeCapacity({"us-east1": {"CPUS": 64.0}}),
        needs={job.job_id: need for job in jobs},
        handle_types={jobs[0].job_id: ("e2-standard-4", False)},
    )
    service = _service(session, runner, gcp=_two_regions("e2-standard-4"))
    _lose_type_notes(monkeypatch)
    await _admit(service, session, *jobs)
    await _launch(service, session, jobs[0])
    kept = LaunchNeed(**need)
    assert await _sibling_needs(session, group_id, runner) == {
        kept: 1,
        replace(kept, submitted_on="e2-standard-4"): 1,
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


async def _phase(
    session,
    job: JobSubmission,
    phase: str,
    *,
    secured: bool = True,
    ended: bool = False,
) -> None:
    """Add *job*'s *phase* row as the poll writes it: its Batch job named, its VM
    secured unless *secured* is False, and released when *ended*."""
    now = datetime.now(UTC)
    session.add(
        JobProviderPhase(
            job_id=job.job_id,
            phase=phase,
            provider="gcpbatch",
            external_job_name=f"batch-{job.job_id}-{phase}",
            capacity_acquired_at=now if secured else None,
            ended_at=now if ended else None,
        )
    )
    await session.flush()


async def test_a_sibling_holding_a_secured_vm_is_not_counted_against_headroom(
    session, users
) -> None:
    """Quota usage already holds a running sibling's live secured VM, so only the
    siblings still needing one count; the launch-needs read counts the same set."""
    group_id, jobs = await _seed_group(session, count=7)
    agent_live, grader_live, agent_ended, waiting, claimed, pending, requeued = jobs
    for job in jobs[:5]:
        job.status = RunStatus.RUNNING
    await _phase(session, agent_live, "agent")
    await _phase(session, grader_live, "agent", ended=True)
    await _phase(session, grader_live, "grader")
    await _phase(session, agent_ended, "agent", ended=True)
    await _phase(session, waiting, "agent", secured=False)
    await _phase(session, requeued, "agent")
    await session.commit()
    assert pending.status is requeued.status is RunStatus.PENDING
    assert await store.run_group_vm_count(session, group_id) == 5
    assert await store.run_group_launch_needs(session, group_id) == (5, [])


async def test_a_seed_does_not_ask_for_the_vms_quota_usage_already_holds(
    session, users
) -> None:
    """Two siblings hold VMs in us-east1, whose 4 vCPUs left fit the one still to
    launch, so the seed stays there instead of moving to us-east4's wider room."""
    group_id, jobs = await _seed_group(session, count=3)
    for job in jobs[:2]:
        job.status = RunStatus.RUNNING
        await _phase(session, job, "agent")
    await session.commit()
    runner = PlacementFakeRunner(
        capacity=FakeCapacity({"us-east1": {"CPUS": 4.0}, "us-east4": {"CPUS": 12.0}})
    )
    service = _service(session, runner, gcp=_two_regions("e2-standard-4"))
    await _launch(service, session, jobs[2])
    decision = await _decision(session, group_id)
    assert decision is not None
    assert (decision.candidate_index, decision.region) == (0, "us-east1")
    assert decision.quota_paced_group_size is None
