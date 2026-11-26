"""Siblings of one run group share one placement decision (ticket 164 U5, AE4)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_durability import FakeRunner, make_service

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
    GcpZoneStockout,
    JobSandboxGpu,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptInitialJob,
    RunGroupAttemptSlot,
    RunGroupJob,
    RunGroupPlacementDecision,
    RunGroupSampleOrdinal,
    RunGroupTarget,
    RunGroupTask,
    Task,
    User,
)
from ge_api.services.run_groups import cancel_run_group
from ge_core.config import GcpBatchSettings
from ge_core.gcp_batch.placement import (
    BOOT_DISK_METRIC,
    DEFAULT_US_PLACEMENTS,
    GLOBAL_CPUS_METRIC,
    INSTANCES_METRIC,
    PREEMPTIBLE_METRIC,
    QUOTA_METRIC_BY_FAMILY,
    STOCKOUT_TTL_SECONDS,
    CapacityClient,
    PlacementCandidate,
    eligible_candidates,
    is_zero_wave,
    phase_placement,
)
from ge_core.gcp_batch.shape import LaunchNeed
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import JobSpec, PlacementObserver, RunHandle, RunStatus
from ge_worker import store
from ge_worker.runner_policy import preparation_identity
from ge_worker.settings import WorkerSettings
from ge_worker.testing import batch_handle_json, select_runner_policy

ADMIN = "dev-admin"


def _digest(seed: str) -> str:
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


class FakeCapacity(CapacityClient):
    """Regional headroom by metric; every zone offers every machine type."""

    def __init__(
        self,
        headroom: dict[str, dict[str, float]],
        *,
        default: float = 1000.0,
        project: dict[str, tuple[float, float]] | None = None,
    ) -> None:
        self.headroom = headroom
        self.default = default
        self.project = project or {}

    async def region_quotas(self, region: str) -> dict[str, tuple[float, float]]:
        metrics = (
            *(m for m in QUOTA_METRIC_BY_FAMILY.values() if m is not None),
            INSTANCES_METRIC,
            PREEMPTIBLE_METRIC,
        )
        rows = dict.fromkeys(metrics, self.default) | self.headroom.get(region, {})
        rows.setdefault(BOOT_DISK_METRIC, 100000.0)
        return {metric: (limit, 0.0) for metric, limit in rows.items()}

    async def region_quota(
        self, region: str, metric: str
    ) -> tuple[float, float] | None:
        return (await self.region_quotas(region)).get(metric)

    async def machine_type_offered(self, zone: str, machine_type: str) -> bool:
        return True

    async def project_quotas(self) -> dict[str, tuple[float, float]]:
        return dict(self.project)


class PlacementFakeRunner(FakeRunner):
    """A gcpbatch-shaped fake: accepts the observer and exposes a capacity client."""

    accepts_placement_observer = True

    def __init__(self, *, capacity: FakeCapacity | None = None) -> None:
        super().__init__()
        self.capacity = capacity
        self.observers: list[PlacementObserver | None] = []
        self.status_observers: list[PlacementObserver | None] = []
        self.cancel_observers: list[PlacementObserver | None] = []

    async def capacity_client(self) -> FakeCapacity | None:
        return self.capacity

    async def submit(  # type: ignore[override]
        self, spec: JobSpec, *, observer: PlacementObserver | None = None
    ) -> RunHandle:
        self.observers.append(observer)
        return await super().submit(spec)

    async def status(  # type: ignore[override]
        self, handle: RunHandle, *, observer: PlacementObserver | None = None
    ) -> RunHandle:
        self.status_observers.append(observer)
        return await super().status(handle)

    async def cancel(  # type: ignore[override]
        self, handle: RunHandle, *, observer: PlacementObserver | None = None
    ) -> RunHandle:
        self.cancel_observers.append(observer)
        return await super().cancel(handle)


async def _seed_users(session: AsyncSession) -> None:
    session.add(User(user_id=ADMIN, role=Role.ADMIN, display_name="Dev Admin"))
    await session.flush()


async def _seed_group(
    session: AsyncSession,
    *,
    count: int,
    environment: str = "gcpbatch",
    machine_type: str | None = None,
) -> tuple[UUID, list[JobSubmission]]:
    """A run group of `count` siblings, one per task, each the current execution."""
    tag = uuid4().hex[:8]
    dataset = Dataset(
        name=f"ticket-164/{tag}",
        org="ticket-164",
        version="1.0.0",
        description="Placement fixture",
        content_hash=_digest(f"dataset-{tag}"),
        task_count=count,
    )
    session.add(dataset)
    await session.flush()
    session.add(
        CanonicalDatasetPublication(
            dataset_id=dataset.dataset_id,
            name=dataset.name,
            version=dataset.version,
            source_revision_kind="git_commit",
            source_revision_value=hashlib.sha256(tag.encode()).hexdigest()[:40],
            manifest_digest=_digest(f"manifest-{tag}"),
            manifest_format="ge.harbor-dataset-manifest/v1",
            converter_name="ticket-test",
            converter_version="1.0.0",
            converter_source_commit=None,
            converter_mapping_digest=_digest(f"mapping-{tag}"),
            harbor_version="0.21.0",
            harbor_source_commit=None,
            source_upstream="https://example.invalid/ticket-164",
            source_digest=_digest(f"source-{tag}"),
            license_expression="Apache-2.0",
            license_source="https://example.invalid/LICENSE",
            notices=[],
            created_by=ADMIN,
        )
    )
    group = RunGroup(
        dataset_id=dataset.dataset_id,
        dataset_manifest_digest=_digest(f"manifest-{tag}"),
        submitted_by=ADMIN,
        idempotency_key=f"placement-{tag}",
        request_digest=_digest(f"request-{tag}"),
        task_set_digest=_digest(f"tasks-{tag}"),
        n_attempts=1,
        selected_task_count=count,
        total_task_count=count,
        target_count=1,
        retry_max_retries=0,
        retry_spend_ceiling_usd=0,
        planned_trial_count=count,
        environment=environment,
        sandbox_project_id="p",
        sandbox_region="us-east1",
        sandbox_machine_type=machine_type,
    )
    session.add(group)
    await session.flush()
    session.add(RunGroupTarget(group_id=group.group_id, ordinal=0, harness="nop"))
    session.add(
        RunGroupSampleOrdinal(group_id=group.group_id, sample_ordinal=0, n_attempts=1)
    )
    await session.flush()
    jobs: list[JobSubmission] = []
    for ordinal in range(count):
        task = Task(
            org="ticket-164",
            name=f"task-{tag}-{ordinal}",
            version=1,
            digest=_digest(f"task-{tag}-{ordinal}"),
            archive_digest=_digest(f"archive-{tag}-{ordinal}"),
            contributor_id=ADMIN,
            title=f"Task {ordinal}",
            domain="testing",
            state=ReviewState.ACCEPTED,
            provenance=TaskProvenance.BENCHMARK_REFERENCE,
            visibility=TaskVisibility.BENCHMARK,
        )
        session.add(task)
        await session.flush()
        session.add(
            CanonicalDatasetTask(
                dataset_id=dataset.dataset_id,
                ordinal=ordinal,
                source_task_id=f"source-{ordinal}",
                harbor_name=f"ticket-164/task-{ordinal}",
                bundle_path=f"tasks/task-{ordinal}",
                task_id=task.task_id,
                task_digest=task.digest,
                bundle_manifest_digest=_digest(f"bundle-{tag}-{ordinal}"),
                step_count=1,
                verifier_environment_mode="separate",
                environment_type="docker",
                criterion_count=1,
                dimensions=["reward"],
                app_identities=[],
            )
        )
        session.add(
            RunGroupTask(
                group_id=group.group_id,
                ordinal=ordinal,
                task_id=task.task_id,
                task_digest=task.digest,
                archive_digest=task.archive_digest,
            )
        )
        job = JobSubmission(
            job_id=uuid4(),
            kind="harbor_run",
            submitted_by=ADMIN,
            task_id=task.task_id,
            status=RunStatus.PENDING,
            environment=environment,
            sandbox_project_id="p" if environment == "gcpbatch" else None,
            sandbox_region="us-east1" if environment == "gcpbatch" else None,
            sandbox_machine_type=machine_type,
            harbor_job_config={"n_attempts": 1, "agents": [{"name": "nop"}]},
            max_attempts=3,
        )
        session.add(job)
        await session.flush()
        slot = RunGroupAttemptSlot(
            slot_id=uuid4(),
            group_id=group.group_id,
            task_id=task.task_id,
            target_ordinal=0,
            sample_ordinal=0,
        )
        session.add(slot)
        session.add(
            RunGroupJob(
                job_id=job.job_id, group_id=group.group_id, task_id=task.task_id
            )
        )
        await session.flush()
        session.add(
            RunGroupAttemptInitialJob(
                slot_id=slot.slot_id,
                group_id=group.group_id,
                task_id=task.task_id,
                job_id=job.job_id,
            )
        )
        session.add(
            RunGroupAttemptExecution(
                slot_id=slot.slot_id,
                attempt_number=0,
                group_id=group.group_id,
                task_id=task.task_id,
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
        jobs.append(job)
    return group.group_id, jobs


def _gcp_settings() -> GcpBatchSettings:
    """The nine-region opt-in shape an operator sets via GE_GCPBATCH__PLACEMENTS."""
    return GcpBatchSettings(placements=list(DEFAULT_US_PLACEMENTS))


def _service(session, runner, gcp: GcpBatchSettings | None = None, **overrides: Any):
    gcp = gcp or _gcp_settings()
    settings = WorkerSettings(
        poll_interval_seconds=0.01,
        max_running_jobs=8,
        gcpbatch=gcp,
        **overrides,
    )
    service = make_service(session, FakeRunner(), settings)
    service._services = replace(
        service._services,
        runners={"gcpbatch": runner},
        settings=service._services.settings.model_copy(update={"gcpbatch": gcp}),
    )
    return service


async def _decision(session, group_id: UUID) -> RunGroupPlacementDecision | None:
    return await session.scalar(
        sa.select(RunGroupPlacementDecision)
        .where(RunGroupPlacementDecision.group_id == group_id)
        .execution_options(populate_existing=True)
    )


def _quota_paced(decision: RunGroupPlacementDecision) -> dict[str, Any] | None:
    """The five typed columns (180) as the dict shape assertions read."""
    if decision.quota_paced_group_size is None:
        return None
    return {
        "metric": decision.quota_paced_metric,
        "headroom": decision.quota_paced_headroom,
        "limit": decision.quota_paced_limit,
        "wave_size": decision.quota_paced_wave_size,
        "group_size": decision.quota_paced_group_size,
    }


async def _admit(service, session, *jobs: JobSubmission) -> None:
    """Run each job's ADMIT step as its own workflow run does, once its images bind."""
    for job in jobs:
        job.workflow_run_id = f"run-{job.job_id}"
    await session.commit()
    for job in jobs:
        await service.mark_waiting(job.job_id, f"run-{job.job_id}")


async def _launch(service, session, job: JobSubmission) -> None:
    """Lease exactly this sibling the way `store.claim` does, then launch it."""
    run_id = job.workflow_run_id
    if run_id is None:
        run_id = f"run-{job.job_id}"
        assert await service.bind(job.job_id, run_id)
    if job.environment == "gcpbatch":
        runner = service._runner_for(job)
        request = runner.runner_image_request(job.environment)
        await select_runner_policy(
            session, service.deployment, request, runner.runner_image_reference
        )
        assert await service._prepare_runner_image(session, job) is None
        assert job.runner_image_workflow_id == preparation_identity(
            request.workflow_id, runner.runner_image_reference
        )
        assert job.runner_image_digest == request.repository + "@sha256:" + "a" * 64
        assert store.runner_preparation_complete(job)
    now = datetime.now(UTC)
    job.status = RunStatus.RUNNING
    job.attempts += 1
    job.started_at = now
    await session.commit()
    await service.claim_and_launch(session, claimed_job=job, run_id=run_id)


async def test_first_stall_moves_the_decision_and_later_siblings_start_there(
    session, users
) -> None:
    """AE4: six siblings, decision at 0; the first stall moves it to 1."""
    group_id, jobs = await _seed_group(session, count=6)
    await session.commit()
    runner = PlacementFakeRunner()
    service = _service(session, runner)

    await _launch(service, session, jobs[0])
    decision = await _decision(session, group_id)
    assert decision is not None and decision.candidate_index == 0
    assert decision.region == "us-east1" and decision.zone == "us-east1-b"
    first_spec, first_observer = runner.submissions[0], runner.observers[0]
    assert first_spec.environment_kwargs["placement_candidate_index"] == 0
    assert first_observer is not None

    # The first sibling exhausts candidate 0 while its own reserve loop moves on.
    await first_observer.attempt_ended(
        0, 1, "stalled", "RESOURCE_POOL_EXHAUSTED", phase="agent"
    )
    decision = await _decision(session, group_id)
    assert decision is not None and decision.candidate_index == 1
    assert decision.region == "us-east4" and decision.zone == "us-east4-a"
    assert decision.decided_by_job_id == jobs[0].job_id

    await _launch(service, session, jobs[1])
    assert runner.submissions[1].environment_kwargs["placement_candidate_index"] == 1
    # R5: the sibling already placed at candidate 0 is untouched.
    await session.refresh(jobs[0])
    assert jobs[0].status is RunStatus.RUNNING and runner.cancellations == []
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(RunGroupPlacementDecision)
        )
        == 1
    )


async def test_observer_sees_cancel_intent_and_reaches_status_and_cancel(
    session, users
) -> None:
    group_id, jobs = await _seed_group(session, count=2)
    await session.commit()
    runner = PlacementFakeRunner()
    service = _service(session, runner)
    await _launch(service, session, jobs[0])
    observer = runner.observers[0]
    assert observer is not None and await observer.cancel_requested() is False

    await service.poll(session, jobs[0])
    assert runner.status_observers and runner.status_observers[-1] is not None

    jobs[0].cancel_requested_at = datetime.now(UTC)
    await session.flush()
    assert await observer.cancel_requested() is True
    await service.poll(session, jobs[0])
    assert runner.cancel_observers and runner.cancel_observers[-1] is not None
    assert runner.cancellations == [jobs[0].job_id]


async def test_a_stale_observer_never_decreases_the_index(session, users) -> None:
    group_id, jobs = await _seed_group(session, count=2)
    await session.commit()
    runner = PlacementFakeRunner()
    service = _service(session, runner)
    await _launch(service, session, jobs[0])
    observer = runner.observers[0]
    assert observer is not None

    # A zone stockout alone is not a spent region: the next zone may still fit.
    await observer.attempt_ended(
        2, 1, "stockout", "ZONE_RESOURCE_POOL_EXHAUSTED", phase="agent"
    )
    assert (await _decision(session, group_id)).candidate_index == 0
    # The runner is placing at candidate 2, so the group follows it there (R4).
    await observer.attempt_started(
        2, "us-central1", "us-central1-b", "e2-standard-4", 1, phase="agent"
    )
    assert (await _decision(session, group_id)).candidate_index == 2
    # Leaving the candidate after its last zone failed moves the group on again.
    await observer.attempt_ended(
        2, 1, "stockout", "ZONE_RESOURCE_POOL_EXHAUSTED", phase="agent"
    )
    await observer.attempt_started(
        3, "us-west1", "us-west1-a", "e2-standard-4", 1, phase="agent"
    )
    decision = await _decision(session, group_id)
    assert decision.candidate_index == 3 and decision.zone == "us-west1-a"
    # An older attempt reporting an exhausted candidate 0 cannot move it back.
    await observer.attempt_ended(0, 1, "stalled", "placement_timeout", phase="agent")
    assert (await _decision(session, group_id)).candidate_index == 3
    # Only stockout, not_offered, and stalled advance the group.
    for outcome in ("quota_recreate", "budget_expired", "cancelled", "held"):
        await observer.attempt_ended(3, 2, outcome, None, phase="agent")
        assert (await _decision(session, group_id)).candidate_index == 3
    await observer.attempt_ended(
        3, 2, "not_offered", "MACHINE_TYPE_NOT_OFFERED", phase="agent"
    )
    await observer.attempt_started(
        4, "us-west2", "us-west2-a", "e2-standard-4", 2, phase="agent"
    )
    assert (await _decision(session, group_id)).candidate_index == 4
    # A stall is region-level and advances at once, to the next declared candidate.
    await observer.attempt_ended(4, 2, "stalled", "placement_timeout", phase="agent")
    assert (await _decision(session, group_id)).candidate_index == 5
    # Past the last declared candidate there is nowhere to advance to.
    await observer.attempt_ended(8, 3, "stalled", "placement_timeout", phase="agent")
    assert (await _decision(session, group_id)).candidate_index == 5


async def test_a_stall_advances_to_the_runners_own_next_candidate(
    session, users
) -> None:
    """Eligibility may skip candidates: the runner reports where it actually went."""
    group_id, jobs = await _seed_group(session, count=2)
    await session.commit()
    runner = PlacementFakeRunner()
    service = _service(session, runner)
    await _launch(service, session, jobs[0])
    observer = runner.observers[0]
    assert observer is not None
    placements = _gcp_settings().placements

    await observer.attempt_ended(
        0,
        1,
        "stalled",
        "placement_timeout",
        phase="agent",
        next_candidate_index=3,
    )
    decision = await _decision(session, group_id)
    assert decision is not None and decision.candidate_index == 3
    assert decision.region == placements[3].region
    assert decision.zone == placements[3].zones[0]

    await _launch(service, session, jobs[1])
    assert runner.submissions[1].environment_kwargs["placement_candidate_index"] == 3

    # Without a reported target the observer still falls back to the next index.
    await observer.attempt_ended(3, 2, "stalled", "placement_timeout", phase="agent")
    decision = await _decision(session, group_id)
    assert decision is not None and decision.candidate_index == 4
    assert decision.region == placements[4].region


async def test_a_solo_job_passes_candidate_zero_and_creates_no_decision(
    session, users
) -> None:
    job = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        status=RunStatus.PENDING,
        environment="gcpbatch",
        sandbox_project_id="p",
        sandbox_region="us-east1",
        harbor_job_config={"n_attempts": 1, "agents": [{"name": "nop"}]},
        max_attempts=3,
    )
    session.add(job)
    await session.commit()
    runner = PlacementFakeRunner()
    service = _service(session, runner)
    await _launch(service, session, job)
    assert runner.submissions[0].environment_kwargs["placement_candidate_index"] == 0
    assert runner.observers[0] is not None
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(RunGroupPlacementDecision)
        )
        == 0
    )


async def test_the_local_runner_receives_no_observer_or_candidate(
    session, users
) -> None:
    """`FakeRunner.submit` has no observer kwarg: passing one would raise."""
    _, jobs = await _seed_group(session, count=1, environment="docker")
    await session.commit()
    local = FakeRunner()
    settings = WorkerSettings(poll_interval_seconds=0.01, max_running_jobs=8)
    service = make_service(session, local, settings)
    await _launch(service, session, jobs[0])
    assert len(local.submissions) == 1
    assert "placement_candidate_index" not in local.submissions[0].environment_kwargs
    await service.poll(session, jobs[0])
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(RunGroupPlacementDecision)
        )
        == 0
    )


async def test_group_eligibility_needs_headroom_for_every_sibling(
    session, users
) -> None:
    """183: a region with only 20 of the 24 C2D vCPUs six VMs need still shows
    a wave of five, but a full fit anywhere else outranks it."""
    capacity = FakeCapacity(
        {"us-east1": {"C2D_CPUS": 20.0}, "us-east4": {"C2D_CPUS": 24.0}}
    )
    settings = _gcp_settings()
    eligible = await eligible_candidates(
        settings, capacity, machine_type="c2d-standard-4", vm_count=6
    )
    # us-east4 (index 1) is a full fit and every other default-capacity region
    # ties it; us-east1 (index 0, a wave of five) ranks behind all of them.
    assert eligible[0].index == 1
    assert eligible[0].available_vm_count == 6 and eligible[0].pacing is None
    us_east1 = next(e for e in eligible if e.index == 0)
    assert us_east1.available_vm_count == 5
    assert us_east1.pacing is not None
    assert (us_east1.pacing.metric, us_east1.pacing.headroom) == (
        "C2D_CPUS",
        20.0,
    )
    solo = await eligible_candidates(
        settings, capacity, machine_type="c2d-standard-4", vm_count=1
    )
    assert solo[0].index == 0  # vm_count=1: every region is a full fit, so ties

    group_id, jobs = await _seed_group(session, count=6, machine_type="c2d-standard-4")
    await session.commit()
    runner = PlacementFakeRunner(capacity=capacity)
    service = _service(session, runner)
    await _launch(service, session, jobs[0])
    decision = await _decision(session, group_id)
    assert decision is not None and decision.candidate_index == 1
    assert decision.region == "us-east4"
    assert _quota_paced(decision) is None
    assert runner.submissions[0].environment_kwargs["placement_candidate_index"] == 1


async def test_a_group_with_no_eligible_region_falls_back_to_declared_order(
    session, users
) -> None:
    """Capacity present but every region short: candidate 0 in declared order."""
    capacity = FakeCapacity({}, default=0.0)
    settings = _gcp_settings()
    assert (
        await eligible_candidates(
            settings, capacity, machine_type="c2d-standard-4", vm_count=6
        )
        == []
    )

    group_id, jobs = await _seed_group(session, count=6, machine_type="c2d-standard-4")
    await session.commit()
    runner = PlacementFakeRunner(capacity=capacity)
    service = _service(session, runner)
    await _launch(service, session, jobs[0])
    assert runner.submissions[0].environment_kwargs["placement_candidate_index"] == 0
    decision = await _decision(session, group_id)
    assert decision is not None and decision.candidate_index == 0
    assert decision.region == "us-east1" and decision.zone == "us-east1-b"


async def test_a_start_behind_the_group_follows_it_even_when_nothing_fits(
    session, users
) -> None:
    """Greptile r6: a no-fit answer must not read as permission to create behind a
    decision a sibling already moved."""
    group_id, jobs = await _seed_group(session, count=6, machine_type="c2d-standard-4")
    await session.commit()
    runner = PlacementFakeRunner(capacity=FakeCapacity({}, default=0.0))
    service = _service(session, runner)
    await _launch(service, session, jobs[0])
    observer = runner.observers[0]
    assert observer is not None
    # A sibling moved the group to candidate 2 while headroom was still there.
    assert await store.move_placement_decision(
        session,
        group_id=group_id,
        expected_index=0,
        candidate_index=2,
        region="us-central1",
        zone="us-central1-b",
        decided_by_job_id=jobs[1].job_id,
    )
    await session.commit()
    # Nothing fits six VMs anywhere now, yet the recovering sibling learns the
    # decision instead of a bare None.
    behind = await observer.attempt_started(
        0, "us-east1", "us-east1-b", "c2d-standard-4", 1, phase="agent"
    )
    assert behind is not None and behind.candidate_index == 2
    assert (await _decision(session, group_id)).candidate_index == 2


async def test_a_grader_phase_stall_never_moves_the_group_decision(
    session, users
) -> None:
    """KTD3: the grader inherits the final candidate and never decides."""
    group_id, jobs = await _seed_group(session, count=2)
    await session.commit()
    runner = PlacementFakeRunner()
    service = _service(session, runner)
    await _launch(service, session, jobs[0])
    observer = runner.observers[0]
    assert observer is not None

    await observer.attempt_ended(0, 1, "stalled", "placement_timeout", phase="grader")
    assert (await _decision(session, group_id)).candidate_index == 0
    # Nor may a grader-phase zone exhaustion arm the next agent-phase start.
    await observer.attempt_ended(
        0, 1, "stockout", "ZONE_RESOURCE_POOL_EXHAUSTED", phase="grader"
    )
    await observer.attempt_started(
        1, "us-east4", "us-east4-a", "e2-standard-4", 1, phase="grader"
    )
    assert (await _decision(session, group_id)).candidate_index == 0


async def test_a_zone_stall_waits_for_the_runner_to_leave_the_candidate(
    session, users
) -> None:
    """`stalled_zone` is zone-level: the runner may still try another zone."""
    group_id, jobs = await _seed_group(session, count=2)
    await session.commit()
    runner = PlacementFakeRunner()
    service = _service(session, runner)
    await _launch(service, session, jobs[0])
    observer = runner.observers[0]
    assert observer is not None

    await observer.attempt_ended(
        0, 1, "stalled_zone", "placement_timeout", phase="agent"
    )
    assert (await _decision(session, group_id)).candidate_index == 0
    # Retrying another zone of the same candidate is not leaving it.
    await observer.attempt_started(
        0, "us-east1", "us-east1-c", "e2-standard-4", 2, phase="agent"
    )
    assert (await _decision(session, group_id)).candidate_index == 0
    await observer.attempt_ended(
        0, 2, "stalled_zone", "placement_timeout", phase="agent"
    )
    await observer.attempt_started(
        1, "us-east4", "us-east4-a", "e2-standard-4", 3, phase="agent"
    )
    decision = await _decision(session, group_id)
    assert decision.candidate_index == 1 and decision.zone == "us-east4-a"


async def test_two_launchers_create_the_decision_once_and_neither_aborts(
    isolated_engine,
) -> None:
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        await _seed_users(seed)
        group_id, jobs = await _seed_group(seed, count=2)
        await seed.commit()

    async def launcher(job: JobSubmission) -> int:
        async with factory() as session:
            seeded = await store.seed_placement_decision(
                session,
                group_id=group_id,
                candidate_index=0,
                region="us-east1",
                zone="us-east1-b",
            )
            await session.commit()
            return seeded.candidate_index

    indices = await asyncio.wait_for(
        asyncio.gather(launcher(jobs[0]), launcher(jobs[1])), timeout=10
    )
    assert indices == [0, 0]
    async with factory() as check:
        rows = list(await check.scalars(sa.select(RunGroupPlacementDecision)))
    assert len(rows) == 1 and rows[0].decided_by_job_id is None


async def test_a_start_behind_the_group_learns_the_settled_candidate(
    session, users
) -> None:
    """Macroscope r4: a sibling that read index 0 before the group moved is told
    where the group sits, so the runner follows instead of creating behind it."""
    group_id, jobs = await _seed_group(session, count=2)
    await session.commit()
    runner = PlacementFakeRunner()
    service = _service(session, runner)
    await _launch(service, session, jobs[0])
    observer = runner.observers[0]
    assert observer is not None
    assert (
        await observer.attempt_started(
            0, "us-east1", "us-east1-b", "e2-standard-4", 1, phase="agent"
        )
        is None
    )
    await observer.attempt_started(
        2, "us-central1", "us-central1-b", "e2-standard-4", 1, phase="agent"
    )
    behind = await observer.attempt_started(
        0, "us-east1", "us-east1-b", "e2-standard-4", 1, phase="agent"
    )
    assert behind is not None and behind.candidate_index == 2
    assert (await _decision(session, group_id)).candidate_index == 2
    # The pre-create re-read sees the same decision without moving it.
    current = await observer.current_placement()
    assert current is not None and current.candidate_index == 2
    assert (await _decision(session, group_id)).candidate_index == 2
    # The grader phase never consults or moves the group.
    assert (
        await observer.attempt_started(
            0, "us-east1", None, "e2-standard-4", 1, phase="grader"
        )
        is None
    )


async def test_seeding_returns_the_winning_row_not_the_proposal(
    isolated_engine,
) -> None:
    """Macroscope r3: the loser of the seed race must submit the winner's shape."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        await _seed_users(seed)
        group_id, _ = await _seed_group(seed, count=2)
        await seed.commit()
    async with factory() as first:
        winner = await store.seed_placement_decision(
            first,
            group_id=group_id,
            candidate_index=1,
            region="us-east4",
            zone=None,
            machine_type="e2-standard-8",
        )
        await first.commit()
    async with factory() as second:
        loser = await store.seed_placement_decision(
            second,
            group_id=group_id,
            candidate_index=0,
            region="us-east1",
            zone="us-east1-b",
            machine_type="n2-standard-4",
        )
        await second.commit()
    assert winner == loser
    assert loser == store.PlacementDecision(1, "us-east4", "e2-standard-8", None)


async def test_sibling_launch_and_cancel_run_group_do_not_deadlock(
    isolated_engine,
) -> None:
    """Real lock order: cancel holds the group row while a sibling seeds."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        await _seed_users(seed)
        group_id, jobs = await _seed_group(seed, count=3)
        await seed.commit()
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)

    async with factory() as canceller, factory() as launcher:
        # `cancel_run_group` starts by locking the group row; hold it open.
        await canceller.scalar(
            sa.select(RunGroup).where(RunGroup.group_id == group_id).with_for_update()
        )
        seeding = asyncio.create_task(
            store.seed_placement_decision(
                launcher,
                group_id=group_id,
                candidate_index=0,
                region="us-east1",
                zone=None,
            )
        )
        await asyncio.sleep(0.3)
        assert not seeding.done(), "the FK check must wait on the held group row"
        # The canceller then locks every child job and commits: no cycle exists
        # because the launcher holds no job row while it waits.
        await asyncio.wait_for(
            cancel_run_group(canceller, group_id, principal), timeout=10
        )
        assert (await asyncio.wait_for(seeding, timeout=10)).candidate_index == 0
        await launcher.commit()

    async with factory() as check:
        cancelled = await check.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.cancel_requested_at.is_not(None))
        )
        assert cancelled == 3
        assert (await _decision(check, group_id)) is not None


async def test_membership_counts_distinct_jobs_not_slots(session, users) -> None:
    """Headroom sizes VMs: a job covering several samples is still one VM."""
    group_id, jobs = await _seed_group(session, count=2)
    session.add(RunGroupTarget(group_id=group_id, ordinal=1, harness="nop"))
    await session.flush()
    extra = RunGroupAttemptSlot(
        slot_id=uuid4(),
        group_id=group_id,
        task_id=jobs[0].task_id,
        target_ordinal=1,
        sample_ordinal=0,
    )
    session.add(extra)
    await session.flush()
    session.add(
        RunGroupAttemptExecution(
            slot_id=extra.slot_id,
            attempt_number=0,
            group_id=group_id,
            task_id=jobs[0].task_id,
            job_id=jobs[0].job_id,
        )
    )
    await session.flush()
    session.add(
        RunGroupAttemptCurrentExecution(
            slot_id=extra.slot_id, attempt_number=0, job_id=jobs[0].job_id
        )
    )
    await session.flush()

    slots = await session.scalar(
        sa.select(sa.func.count()).select_from(RunGroupAttemptCurrentExecution)
    )
    assert slots == 3
    for job in jobs:
        assert await store.run_group_membership(session, job.job_id) == (group_id, 2)


class MovingHandleRunner(PlacementFakeRunner):
    """Every status poll returns a handle whose external_ref moved on."""

    def __init__(self) -> None:
        super().__init__()
        self.polls = 0

    async def status(  # type: ignore[override]
        self, handle: RunHandle, *, observer: PlacementObserver | None = None
    ) -> RunHandle:
        """Poll as the base runner does, then return a handle whose ref moved on."""
        self.polls += 1
        current = await super().status(handle, observer=observer)
        moved = batch_handle_json(handle.job_id, job_name=f"moved-{self.polls}")
        return current.model_copy(update={"external_ref": moved})


async def test_a_live_poll_persists_the_runners_moved_handle(session, users) -> None:
    """Devin r3: placement progress must survive a host loss, not only launch."""
    group_id, jobs = await _seed_group(session, count=1)
    await session.commit()
    runner = MovingHandleRunner()
    service = _service(session, runner)
    await _launch(service, session, jobs[0])
    before = jobs[0].external_ref
    await service.poll(session, jobs[0])
    await session.refresh(jobs[0])
    moved = batch_handle_json(jobs[0].job_id, job_name="moved-1")
    assert jobs[0].external_ref == moved != before
    assert jobs[0].status is RunStatus.RUNNING


async def test_a_group_advance_skips_a_partial_wave_for_a_full_fit_further_out(
    session, users
) -> None:
    """183: a stall proposes moving to index 1, which only has room for two of
    six; index 2's full fit outranks it, so the group lands there instead."""
    capacity = FakeCapacity(
        {
            "us-east1": {"C2D_CPUS": 100.0},
            "us-east4": {"C2D_CPUS": 8.0},  # a wave of two c2d-standard-4, not six
            "us-central1": {"C2D_CPUS": 100.0},
        }
    )
    group_id, jobs = await _seed_group(session, count=6, machine_type="c2d-standard-4")
    await session.commit()
    runner = PlacementFakeRunner(capacity=capacity)
    service = _service(session, runner)
    await _launch(service, session, jobs[0])
    observer = runner.observers[0]
    assert observer is not None
    decision = await _decision(session, group_id)
    assert decision is not None and decision.candidate_index == 0

    await observer.attempt_ended(
        0, 1, "stalled", "placement_timeout", phase="agent", next_candidate_index=1
    )
    decision = await _decision(session, group_id)
    assert decision is not None and decision.candidate_index == 2
    assert decision.region == "us-central1"
    assert _quota_paced(decision) is None


async def test_a_group_advance_lands_on_a_wave_when_nothing_forward_is_fuller(
    session, users
) -> None:
    """183: ranking only matters among what's actually offered; a stall still
    lands on a wave when no forward candidate has a full fit either."""
    gcp = GcpBatchSettings(
        machine_type="e2-standard-4",
        placements=[
            PlacementCandidate(
                region="us-east1",
                zones=["us-east1-b"],
                machine_types=["c2d-standard-4"],
            ),
            PlacementCandidate(
                region="us-east4",
                zones=["us-east4-a"],
                machine_types=["c2d-standard-4"],
            ),
        ],
    )
    capacity = FakeCapacity(
        {"us-east1": {"C2D_CPUS": 100.0}, "us-east4": {"C2D_CPUS": 8.0}}
    )
    group_id, jobs = await _seed_group(session, count=6, machine_type="c2d-standard-4")
    await session.commit()
    runner = PlacementFakeRunner(capacity=capacity)
    service = _service(session, runner, gcp=gcp)
    await _launch(service, session, jobs[0])
    observer = runner.observers[0]
    assert observer is not None

    await observer.attempt_ended(
        0, 1, "stalled", "placement_timeout", phase="agent", next_candidate_index=1
    )
    decision = await _decision(session, group_id)
    assert decision is not None and decision.candidate_index == 1
    assert decision.region == "us-east4"
    assert _quota_paced(decision) == {
        "metric": "C2D_CPUS",
        "headroom": 8.0,
        "limit": 8.0,
        "wave_size": 2,
        "group_size": 6,
    }


async def test_pacing_refreshes_in_place_when_headroom_shrinks_without_a_move(
    session, users
) -> None:
    """180: the decision stays at its candidate but its wave shrinks when
    headroom drops; the store call is `update_placement_pacing`, not a move."""
    capacity = FakeCapacity({"us-east1": {"C2D_CPUS": 100.0}})
    group_id, jobs = await _seed_group(session, count=6, machine_type="c2d-standard-4")
    await session.commit()
    runner = PlacementFakeRunner(capacity=capacity)
    service = _service(session, runner)
    await _launch(service, session, jobs[0])
    decision = await _decision(session, group_id)
    assert decision is not None and decision.candidate_index == 0
    assert _quota_paced(decision) is None  # full fit at seed time

    observer = runner.observers[0]
    assert observer is not None
    capacity.headroom["us-east1"]["C2D_CPUS"] = 8.0  # now only a wave of two fits
    settled = await observer.attempt_started(
        0, "us-east1", "us-east1-b", "c2d-standard-4", 1, phase="agent"
    )
    assert settled is None  # same candidate: nothing "ahead" to report (R4)
    decision = await _decision(session, group_id)
    assert decision is not None and decision.candidate_index == 0
    assert _quota_paced(decision) == {
        "metric": "C2D_CPUS",
        "headroom": 8.0,
        "limit": 8.0,
        "wave_size": 2,
        "group_size": 6,
    }


async def test_pacing_clears_when_headroom_recovers_without_moving(
    session, users
) -> None:
    """180 acceptance: after the quota raise, the group places every VM at
    once again at the same candidate, and `quota_paced` returns to null."""
    # 183: a single-candidate settings avoids the default nine-region ranking
    # picking a fuller region than the one this test is exercising.
    gcp = GcpBatchSettings(
        machine_type="e2-standard-4",
        placements=[
            PlacementCandidate(
                region="us-east1",
                zones=["us-east1-b"],
                machine_types=["c2d-standard-4"],
            ),
        ],
    )
    capacity = FakeCapacity({"us-east1": {"C2D_CPUS": 8.0}})
    group_id, jobs = await _seed_group(session, count=6, machine_type="c2d-standard-4")
    await session.commit()
    runner = PlacementFakeRunner(capacity=capacity)
    service = _service(session, runner, gcp=gcp)
    await _launch(service, session, jobs[0])
    decision = await _decision(session, group_id)
    assert decision is not None and decision.candidate_index == 0
    assert (
        _quota_paced(decision) is not None and _quota_paced(decision)["wave_size"] == 2
    )

    observer = runner.observers[0]
    assert observer is not None
    capacity.headroom["us-east1"]["C2D_CPUS"] = 400.0  # the quota raise
    settled = await observer.attempt_started(
        0, "us-east1", "us-east1-b", "c2d-standard-4", 1, phase="agent"
    )
    assert settled is None
    decision = await _decision(session, group_id)
    assert decision is not None and decision.candidate_index == 0
    assert _quota_paced(decision) is None


async def test_a_routine_recheck_refreshes_shape_and_pacing_together(
    session, users
) -> None:
    """fo7jA: a multi-fallback candidate's best-fit type can flip between
    routine re-checks without the candidate itself moving; the equality
    guard must not skip the refresh just because the shape also changed."""
    gcp = GcpBatchSettings(
        machine_type="e2-standard-4",
        placements=[
            PlacementCandidate(
                region="us-east1",
                zones=["us-east1-b"],
                machine_types=["e2-standard-4", "n2-standard-4"],
            ),
        ],
    )
    capacity = FakeCapacity(
        {"us-east1": {"CPUS": 20.0, "N2_CPUS": 8.0}}
    )  # e2 fits five of six; n2 fits only two
    group_id, jobs = await _seed_group(session, count=6)
    await session.commit()
    runner = PlacementFakeRunner(capacity=capacity)
    service = _service(session, runner, gcp=gcp)
    await _launch(service, session, jobs[0])
    decision = await _decision(session, group_id)
    assert decision is not None and decision.machine_type == "e2-standard-4"
    assert _quota_paced(decision) == {
        "metric": "CPUS",
        "headroom": 20.0,
        "limit": 20.0,
        "wave_size": 5,
        "group_size": 6,
    }

    observer = runner.observers[0]
    assert observer is not None
    # n2 now fits every VM; e2 barely fits one. n2 outranks it at the same
    # candidate — a routine re-check, not a stall.
    capacity.headroom["us-east1"]["CPUS"] = 4.0
    capacity.headroom["us-east1"]["N2_CPUS"] = 24.0
    settled = await observer.attempt_started(
        0, "us-east1", "us-east1-b", "e2-standard-4", 1, phase="agent"
    )
    # frJNI/frL_P: a same-candidate shape change is returned so the runner
    # follows the refreshed type instead of splitting the group.
    assert settled is not None and settled.candidate_index == 0
    assert settled.machine_type == "n2-standard-4"
    decision = await _decision(session, group_id)
    assert decision is not None and decision.candidate_index == 0
    assert decision.machine_type == "n2-standard-4"
    assert _quota_paced(decision) is None  # a full fit under the new shape


async def test_the_per_trial_launch_path_ignores_wave_size(session, users) -> None:
    """180 condition 2: wave data is signal, not a throttle. Every sibling still
    submits independently of `_advance`; more launches than the wave proceed."""
    # 183: a single-candidate settings avoids the default nine-region ranking
    # picking a fuller region than the one this test is exercising.
    gcp = GcpBatchSettings(
        machine_type="e2-standard-4",
        placements=[
            PlacementCandidate(
                region="us-east1",
                zones=["us-east1-b"],
                machine_types=["c2d-standard-4"],
            ),
        ],
    )
    capacity = FakeCapacity({"us-east1": {"C2D_CPUS": 8.0}})  # a wave of two
    group_id, jobs = await _seed_group(session, count=6, machine_type="c2d-standard-4")
    await session.commit()
    runner = PlacementFakeRunner(capacity=capacity)
    service = _service(session, runner, gcp=gcp)
    for job in jobs:
        await _launch(service, session, job)
    decision = await _decision(session, group_id)
    assert decision is not None and _quota_paced(decision)["wave_size"] == 2
    assert len(runner.submissions) == 6
    assert all(
        s.environment_kwargs["placement_candidate_index"] == 0
        and s.environment_kwargs["machine_type"] == "c2d-standard-4"
        for s in runner.submissions
    )


async def test_zero_headroom_everywhere_waits_and_logs_once(
    session, users, caplog: Any, monkeypatch: Any
) -> None:
    """180: nothing fitting even one VM persists a zero-wave marker on the
    existing decision and logs once, not every ~25s of repeated re-checks."""
    # `disable_existing_loggers=True` elsewhere in the suite can leave this
    # module's logger disabled; other tests re-enable theirs the same way.
    monkeypatch.setattr("ge_worker.placement_observer.logger.disabled", False)
    gcp = GcpBatchSettings(
        machine_type="e2-standard-4",
        placements=[
            PlacementCandidate(
                region="us-east1",
                zones=["us-east1-b"],
                machine_types=["c2d-standard-4"],
            ),
        ],
    )
    capacity = FakeCapacity({"us-east1": {"C2D_CPUS": 100.0}})
    group_id, jobs = await _seed_group(session, count=6, machine_type="c2d-standard-4")
    await session.commit()
    runner = PlacementFakeRunner(capacity=capacity)
    service = _service(session, runner, gcp=gcp)
    await _launch(service, session, jobs[0])
    decision = await _decision(session, group_id)
    assert decision is not None and _quota_paced(decision) is None

    observer = runner.observers[0]
    assert observer is not None
    capacity.headroom["us-east1"]["C2D_CPUS"] = 0.0  # nothing fits, anywhere
    caplog.set_level(logging.WARNING, logger="ge_worker.placement_observer")
    # Only the re-checks count: `_launch` logs each score drain's timings (#1884).
    caplog.clear()
    for _ in range(2):
        settled = await observer.attempt_started(
            0, "us-east1", "us-east1-b", "c2d-standard-4", 1, phase="agent"
        )
        # fpFEQ: a confirmed zero wave is always returned, vetoing creation
        # instead of reading as "no override, proceed with the stale position."
        assert settled is not None and is_zero_wave(settled.quota_paced)
    decision = await _decision(session, group_id)
    assert decision is not None
    # fobSx/fobSv/fodP3: the waiting marker names the confirmed binding
    # metric instead of a bare None that could mean anything.
    assert _quota_paced(decision) == {
        "metric": "C2D_CPUS",
        "headroom": 0.0,
        "limit": 0.0,
        "wave_size": 0,
        "group_size": 6,
    }
    # The observer's own records: the score drain logs its timings at INFO (#1884).
    observed = [r for r in caplog.records if r.name == "ge_worker.placement_observer"]
    assert len(observed) == 1


async def test_global_exhaustion_preserves_the_global_metric_on_the_waiting_marker(
    session, users
) -> None:
    """fobSx/fodP3: a group stuck on CPUS_ALL_REGIONS must persist that metric
    so `_globally_paced` sees it and the runner waits instead of refusing."""
    gcp = GcpBatchSettings(
        machine_type="e2-standard-4",
        placements=[
            PlacementCandidate(
                region="us-east1", zones=["us-east1-b"], machine_types=["e2-standard-4"]
            ),
        ],
    )
    capacity = FakeCapacity(
        {"us-east1": {"CPUS": 100.0}},
        project={GLOBAL_CPUS_METRIC: (64.0, 62.0)},  # two vCPUs left, four needed
    )
    group_id, jobs = await _seed_group(session, count=6, machine_type="e2-standard-4")
    await session.commit()
    runner = PlacementFakeRunner(capacity=capacity)
    service = _service(session, runner, gcp=gcp)
    await _launch(service, session, jobs[0])
    observer = runner.observers[0]
    assert observer is not None
    settled = await observer.attempt_started(
        0, "us-east1", "us-east1-b", "e2-standard-4", 1, phase="agent"
    )
    # fpFEQ: the confirmed zero wave comes back instead of None, so the
    # runner can veto creation rather than reading it as "proceed."
    assert settled is not None and is_zero_wave(settled.quota_paced)
    decision = await _decision(session, group_id)
    assert decision is not None
    quota_paced = _quota_paced(decision)
    assert quota_paced is not None and quota_paced["metric"] == GLOBAL_CPUS_METRIC
    # fpFES: the binding row's real headroom and limit, not a fabricated zero.
    assert quota_paced["headroom"] == 2.0 and quota_paced["limit"] == 64.0


class ProbingRunner(PlacementFakeRunner):
    """Records the durable handle the worker hands to the liveness probe."""

    def __init__(self) -> None:
        super().__init__()
        self.probed: list[tuple[UUID, str | None]] = []

    async def runtime_state(self, job_id: UUID, *, external_ref: str | None = None):
        self.probed.append((job_id, external_ref))
        return "active"


async def test_the_liveness_probe_receives_the_persisted_handle(session, users) -> None:
    """Devin r4: a lost local handle must not read as stopped; the row knows."""
    group_id, jobs = await _seed_group(session, count=1)
    await session.commit()
    runner = ProbingRunner()
    service = _service(session, runner)
    await _launch(service, session, jobs[0])
    assert jobs[0].external_ref
    state = await service._runtime_state(jobs[0])
    assert runner.probed == [(jobs[0].job_id, jobs[0].external_ref)]
    assert state is not None and state.value == "active"


async def test_an_agent_start_beyond_the_decision_moves_the_group(
    session, users
) -> None:
    """Devin r5: eligibility skipped candidate 0; the runner started at 1 directly."""
    group_id, jobs = await _seed_group(session, count=2)
    await session.commit()
    runner = PlacementFakeRunner()
    service = _service(session, runner)
    await _launch(service, session, jobs[0])
    observer = runner.observers[0]
    assert observer is not None
    assert (await _decision(session, group_id)).candidate_index == 0

    # No attempt_ended on this observer: the runner never probed candidate 0.
    await observer.attempt_started(
        1, "us-east4", "us-east4-a", "e2-standard-4", 1, phase="agent"
    )
    decision = await _decision(session, group_id)
    assert decision is not None and decision.candidate_index == 1
    assert decision.region == "us-east4"

    await _launch(service, session, jobs[1])
    assert runner.submissions[1].environment_kwargs["placement_candidate_index"] == 1
    # A later start at or behind the decision never moves it back.
    await observer.attempt_started(
        0, "us-east1", "us-east1-b", "e2-standard-4", 2, phase="agent"
    )
    assert (await _decision(session, group_id)).candidate_index == 1


async def test_group_seeding_sizes_each_candidate_on_the_machine_it_will_try(
    session, users
) -> None:
    """Devin r10: without a job override the runner leads with each candidate's own
    machine type, so the shared decision checks that type's quota, not the global."""
    gcp = GcpBatchSettings(
        machine_type="e2-standard-4",
        placements=[
            PlacementCandidate(
                region="us-east1",
                zones=["us-east1-b"],
                machine_types=["c2d-standard-4"],
            ),
            PlacementCandidate(
                region="us-east4", zones=["us-east4-a"], machine_types=["n2-standard-4"]
            ),
        ],
    )
    # C2D is short for six of the group's VMs; 183 ranks us-east4/N2's full
    # fit of six ahead of us-east1's wave of two.
    capacity = FakeCapacity(
        {"us-east1": {"C2D_CPUS": 8.0}, "us-east4": {"N2_CPUS": 24.0}}
    )
    group_id, jobs = await _seed_group(session, count=6)
    await session.commit()
    runner = PlacementFakeRunner(capacity=capacity)
    service = _service(session, runner, gcp=gcp)
    await _launch(service, session, jobs[0])
    decision = await _decision(session, group_id)
    assert decision is not None and decision.candidate_index == 1
    assert decision.region == "us-east4"
    assert decision.machine_type == "n2-standard-4"
    assert _quota_paced(decision) is None


async def test_a_lowercase_spot_setting_sizes_the_group_against_preemptible_quota(
    session, users
) -> None:
    """Devin r10: a configured `spot` sizes against PREEMPTIBLE_CPUS, like Batch."""
    gcp = GcpBatchSettings(
        provisioning_model="spot", placements=list(DEFAULT_US_PLACEMENTS)
    )
    assert gcp.provisioning_model == "SPOT"
    capacity = FakeCapacity(
        {"us-east1": {PREEMPTIBLE_METRIC: 8.0}, "us-east4": {PREEMPTIBLE_METRIC: 24.0}}
    )
    group_id, jobs = await _seed_group(session, count=6)
    await session.commit()
    runner = PlacementFakeRunner(capacity=capacity)
    service = _service(session, runner, gcp=gcp)
    await _launch(service, session, jobs[0])
    decision = await _decision(session, group_id)
    # 183: us-east4's full fit of six (24 / 4 = 6) outranks us-east1's wave
    # of two (8 / 4 = 2).
    assert decision is not None and decision.candidate_index == 1
    assert decision.region == "us-east4"
    assert _quota_paced(decision) is None


def _reordered(*regions: str) -> GcpBatchSettings:
    by_region = {c.region: c for c in DEFAULT_US_PLACEMENTS}
    return GcpBatchSettings(placements=[by_region[r] for r in regions])


async def test_a_reordered_candidate_list_keeps_the_group_in_its_decided_region(
    session, users
) -> None:
    """Devin r11: the stored region names the candidate; the index is only a hint."""
    # us-east1 has no headroom at all (180: a wave needs at least one VM's worth)
    # so us-east4's full fit is the group's only eligible candidate here.
    capacity = FakeCapacity(
        {"us-east1": {"C2D_CPUS": 0.0}, "us-east4": {"C2D_CPUS": 24.0}}
    )
    group_id, jobs = await _seed_group(session, count=6, machine_type="c2d-standard-4")
    await session.commit()
    first = PlacementFakeRunner(capacity=capacity)
    await _launch(
        _service(session, first, gcp=_reordered("us-east1", "us-east4", "us-central1")),
        session,
        jobs[0],
    )
    decision = await _decision(session, group_id)
    assert decision is not None and (decision.candidate_index, decision.region) == (
        1,
        "us-east4",
    )

    # The operator moves us-east4 to the end while the group is live.
    second = PlacementFakeRunner(capacity=capacity)
    await _launch(
        _service(
            session, second, gcp=_reordered("us-east1", "us-central1", "us-east4")
        ),
        session,
        jobs[1],
    )
    assert second.submissions[0].environment_kwargs["placement_candidate_index"] == 2
    decision = await _decision(session, group_id)
    assert decision is not None and (decision.candidate_index, decision.region) == (
        2,
        "us-east4",
    )


async def test_a_group_whose_region_left_the_configuration_is_refused_not_moved(
    session, users
) -> None:
    """Devin r11: never launch a sibling somewhere the group did not decide."""
    # us-east1 has no headroom at all (180: a wave needs at least one VM's worth)
    # so us-east4's full fit is the group's only eligible candidate here.
    capacity = FakeCapacity(
        {"us-east1": {"C2D_CPUS": 0.0}, "us-east4": {"C2D_CPUS": 24.0}}
    )
    group_id, jobs = await _seed_group(session, count=6, machine_type="c2d-standard-4")
    await session.commit()
    await _launch(
        _service(
            session,
            PlacementFakeRunner(capacity=capacity),
            gcp=_reordered("us-east1", "us-east4"),
        ),
        session,
        jobs[0],
    )
    assert (await _decision(session, group_id)).region == "us-east4"

    later = PlacementFakeRunner(capacity=capacity)
    await _launch(
        _service(session, later, gcp=_reordered("us-east1", "us-central1")),
        session,
        jobs[1],
    )
    assert later.submissions == []
    await session.refresh(jobs[1])
    # Same shape as an unserved environment: back to the queue with the reason,
    # failed outright only once attempts are exhausted (`store.nack`).
    assert jobs[1].status != "running"
    assert "no longer a configured gcpbatch placement candidate" in (
        jobs[1].last_error or ""
    )


async def test_finished_siblings_no_longer_count_against_group_headroom(
    session, users
) -> None:
    """Devin r11: five siblings done, one advancing: a region with room for one fits."""
    capacity = FakeCapacity(
        {
            "us-east1": {"C2D_CPUS": 100.0},
            "us-east4": {"C2D_CPUS": 8.0},  # two c2d-standard-4: fits one job, not six
            "us-central1": {"C2D_CPUS": 100.0},
        }
    )
    group_id, jobs = await _seed_group(session, count=6, machine_type="c2d-standard-4")
    await session.commit()
    assert await store.run_group_vm_count(session, group_id) == 6
    runner = PlacementFakeRunner(capacity=capacity)
    service = _service(session, runner)
    await _launch(service, session, jobs[0])
    observer = runner.observers[0]
    assert observer is not None
    for job in jobs[1:]:
        job.status = RunStatus.SUCCEEDED
    await session.commit()
    assert await store.run_group_vm_count(session, group_id) == 1

    await observer.attempt_ended(
        0, 1, "stalled", "placement_timeout", phase="agent", next_candidate_index=1
    )
    decision = await _decision(session, group_id)
    assert decision is not None and decision.candidate_index == 1
    assert decision.region == "us-east4"


async def test_cancellation_requested_siblings_do_not_count_toward_headroom(
    session, users
) -> None:
    """Macroscope r2: a sibling in the cancellation lane will never need a VM."""
    group_id, jobs = await _seed_group(session, count=3, machine_type="c2d-standard-4")
    await session.commit()
    assert await store.run_group_vm_count(session, group_id) == 3
    jobs[2].cancel_requested_at = datetime.now(UTC)
    await session.commit()
    assert await store.run_group_vm_count(session, group_id) == 2


async def test_every_sibling_submits_the_machine_type_the_group_was_sized_on(
    session, users
) -> None:
    """Macroscope r2, as amended by 183: the group sizes on whichever try-list
    machine type fits more of it there, not on declared try-list order — N2's
    full fit of six outranks C2D's wave of two."""
    gcp = GcpBatchSettings(
        machine_type="e2-standard-4",
        placements=[
            PlacementCandidate(
                region="us-east1",
                zones=["us-east1-b"],
                machine_types=["c2d-standard-4", "n2-standard-4"],
            )
        ],
    )
    capacity = FakeCapacity({"us-east1": {"C2D_CPUS": 8.0, "N2_CPUS": 100.0}})
    group_id, jobs = await _seed_group(session, count=6)
    await session.commit()
    runner = PlacementFakeRunner(capacity=capacity)
    service = _service(session, runner, gcp=gcp)
    await _launch(service, session, jobs[0])
    await _launch(service, session, jobs[1])
    decision = await _decision(session, group_id)
    assert decision is not None and decision.machine_type == "n2-standard-4"
    assert _quota_paced(decision) is None
    assert [s.environment_kwargs["machine_type"] for s in runner.submissions] == [
        "n2-standard-4",
        "n2-standard-4",
    ]


async def test_a_siblings_shared_machine_type_is_marked_as_the_groups(
    session, users
) -> None:
    """The runner resizes a bigger task only when it can tell the group, not the job,
    chose the type (f903077d kept n2-standard-4 for an 8-CPU task)."""
    gcp = GcpBatchSettings(
        machine_type="n2-standard-4",
        placements=[
            PlacementCandidate(
                region="us-east1", zones=["us-east1-b"], machine_types=["n2-standard-4"]
            )
        ],
    )
    capacity = FakeCapacity({"us-east1": {"N2_CPUS": 100.0}})
    group_id, jobs = await _seed_group(session, count=2)
    await session.commit()
    runner = PlacementFakeRunner(capacity=capacity)
    service = _service(session, runner, gcp=gcp)
    await _launch(service, session, jobs[0])
    await _launch(service, session, jobs[1])
    assert [
        s.environment_kwargs.get("placement_machine_type") for s in runner.submissions
    ] == ["n2-standard-4", "n2-standard-4"]


async def test_group_placement_fits_the_jobs_boot_disk_not_the_default(
    session,
) -> None:
    """Codex (PR 392): SSD_TOTAL_GB 500 fits ten default 50 GB VMs but only five
    100 GB ones; group sizing must use the launch's disk, not the default."""
    from ge_worker.service import _requested_boot_disk

    assert _requested_boot_disk({"disk_gb": "100"}) == 100
    assert _requested_boot_disk({}) is None

    capacity = FakeCapacity(
        {c.region: {BOOT_DISK_METRIC: 500.0} for c in DEFAULT_US_PLACEMENTS}
    )
    runner = PlacementFakeRunner(capacity=capacity)
    service = _service(session, runner)
    sized = await service._first_eligible_placement(
        runner, requested_machine_type=None, vm_count=12, boot_disk_gb=100
    )
    plain = await service._first_eligible_placement(
        runner, requested_machine_type=None, vm_count=12
    )
    assert sized.available_vm_count == 5
    assert plain.available_vm_count == 10


class _DerivedDiskRunner(PlacementFakeRunner):
    """A gcpbatch fake whose launch derives a `disk_gb` boot disk for every job, which
    no job's own `disk_gb` set."""

    disk_gb = 100

    async def launch_need(self, spec: JobSpec) -> LaunchNeed:
        """The need `submit` would give *spec*: no sizing, and this disk."""
        return LaunchNeed(boot_disk_gb=self.disk_gb)


def _ssd(gb: float) -> FakeCapacity:
    """*gb* of regional SSD quota in every default candidate, all else ample."""
    return FakeCapacity(
        {c.region: {BOOT_DISK_METRIC: gb} for c in DEFAULT_US_PLACEMENTS}
    )


async def test_a_groups_seed_fits_the_disk_its_launch_derives(session, users) -> None:
    """The seed counts the 100 GB disk each admission kept, not the 50 GB default, so
    500 GB of SSD holds five of six VMs and the group is wave-paced."""
    group_id, jobs = await _seed_group(session, count=6)
    await session.commit()
    runner = _DerivedDiskRunner(capacity=_ssd(500.0))
    service = _service(session, runner)
    await _admit(service, session, *jobs)
    await _launch(service, session, jobs[0])
    decision = await _decision(session, group_id)
    assert decision is not None
    paced = _quota_paced(decision)
    assert paced is not None
    assert (paced["metric"], paced["wave_size"]) == (BOOT_DISK_METRIC, 5)


async def test_a_groups_re_pick_holds_on_the_disk_its_launch_derives(
    session, users
) -> None:
    """A sibling whose admission kept 125 GB fits in no 100 GB of SSD, so the re-pick
    finds no candidate and names SSD, though the 50 GB default would fit."""
    _, [job] = await _seed_group(session, count=1)
    await session.commit()
    await session.refresh(job, ["sandbox_gpus", "sandbox_images"])
    runner = _DerivedDiskRunner(capacity=_ssd(100.0))
    runner.disk_gb = 125
    service = _service(session, runner)
    await _admit(service, session, job)
    pick = service._group_eligible_from(job, runner)
    unfit, metric, _headroom, _limit = await pick(0, 1)
    assert (unfit, metric) == (None, BOOT_DISK_METRIC)


async def test_a_gpu_group_is_sized_on_its_gpu_shapes_never_the_cpu_types(
    session, users
) -> None:
    """worldauditbench declares T4 then L4: with no T4 quota anywhere the group
    settles on G2, and every sibling submits that shape, not `e2-standard-4`."""
    gpus = {"agent": {"count": 1, "types": ["T4", "L4"]}}
    group_id, jobs = await _seed_group(session, count=3)
    session.add_all(
        JobSandboxGpu(job_id=job.job_id, phase="agent", count=1, gpu_types=["T4", "L4"])
        for job in jobs
    )
    await session.commit()
    capacity = FakeCapacity(
        {
            c.region: {"NVIDIA_T4_GPUS": 0.0, "NVIDIA_L4_GPUS": 3.0}
            for c in DEFAULT_US_PLACEMENTS
        }
    )
    runner = PlacementFakeRunner(capacity=capacity)
    service = _service(session, runner)

    await _launch(service, session, jobs[0])
    await _launch(service, session, jobs[1])
    decision = await _decision(session, group_id)
    assert decision is not None and decision.machine_type == "g2-standard-4"
    assert _quota_paced(decision) is None
    assert [s.environment_kwargs["machine_type"] for s in runner.submissions] == [
        "g2-standard-4",
        "g2-standard-4",
    ]
    assert all(s.environment_kwargs["gpus"] == gpus for s in runner.submissions)


def _east1_only() -> GcpBatchSettings:
    """One home-region candidate. It sells L4 and does not sell A100-80GB."""
    return GcpBatchSettings(
        placements=[
            PlacementCandidate(
                region="us-east1",
                zones=["us-east1-b", "us-east1-c", "us-east1-d"],
                machine_types=["e2-standard-4"],
            )
        ]
    )


def _spec(job: JobSubmission) -> JobSpec:
    """The launch spec `_with_placement_candidate` reads, without a submit."""
    return JobSpec(
        job_id=job.job_id,
        harbor_job_config=job.harbor_job_config,
        environment="gcpbatch",
        environment_kwargs=dict(job.environment_kwargs),
    )


async def _solo(session: AsyncSession, gpu_types: list[str] | None) -> JobSubmission:
    """A gcpbatch job with no run group. Optional GPU types are the agent's."""
    job = await store.enqueue(
        session, harbor_job_config={"n_attempts": 1}, environment="gcpbatch"
    )
    job.sandbox_project_id = "p"
    job.sandbox_region = "us-east1"
    if gpu_types is not None:
        session.add(
            JobSandboxGpu(
                job_id=job.job_id, phase="agent", count=1, gpu_types=gpu_types
            )
        )
    await session.commit()
    await session.refresh(job, ["sandbox_gpus", "sandbox_images"])
    return job


async def test_a_solo_l4_agent_and_a100_grader_keeps_the_estate_floor(
    session, users
) -> None:
    """Agent L4 and grader A100-80GB. us-east1 sells L4; machine_type stays unset."""
    job = await _solo(session, None)
    session.add_all(
        [
            JobSandboxGpu(job_id=job.job_id, phase="agent", count=2, gpu_types=["L4"]),
            JobSandboxGpu(
                job_id=job.job_id, phase="grader", count=1, gpu_types=["A100-80GB"]
            ),
        ]
    )
    await session.commit()
    await session.refresh(job, ["sandbox_gpus", "sandbox_images"])
    runner = PlacementFakeRunner()
    service = _service(session, runner, _east1_only())
    placed = await service._with_placement_candidate(session, job, runner, _spec(job))
    assert placed.environment_kwargs["placement_candidate_index"] == 0
    assert "machine_type" not in placed.environment_kwargs
    graded, _ = phase_placement(_east1_only(), placed.environment_kwargs, "grader")
    assert graded.machine_type == "a2-ultragpu-1g"


async def test_a_solo_regrade_does_not_require_the_agent_gpu(session, users) -> None:
    """A regrade places the grader. An unsold agent GPU does not fail it."""
    source = await store.enqueue(
        session, harbor_job_config={"n_attempts": 1}, environment="gcpbatch"
    )
    job = await _solo(session, ["A100-80GB"])
    job.source_agent_job_id = source.job_id
    await session.commit()
    runner = PlacementFakeRunner()
    service = _service(session, runner, _east1_only())
    placed = await service._with_placement_candidate(session, job, runner, _spec(job))
    assert placed.environment_kwargs["placement_candidate_index"] == 0
    assert "machine_type" not in placed.environment_kwargs


async def test_a_capacity_less_a100_group_skips_a_non_seller(session, users) -> None:
    """us-south1 does not sell A100-80GB. The pick after us-central1 is us-east5."""
    job = await _solo(session, ["A100-80GB"])
    settings = GcpBatchSettings(
        placements=[
            PlacementCandidate(
                region="us-east1",
                zones=["us-east1-b", "us-east1-c", "us-east1-d"],
                machine_types=["e2-standard-4"],
            ),
            PlacementCandidate(
                region="us-east4",
                zones=["us-east4-a", "us-east4-b", "us-east4-c"],
                subnetwork="ge-batch-subnet-us-east4",
                machine_types=["e2-standard-4"],
            ),
            PlacementCandidate(
                region="us-central1",
                zones=["us-central1-a", "us-central1-b", "us-central1-c"],
                subnetwork="ge-batch-subnet-us-central1",
                machine_types=["e2-standard-4"],
            ),
            PlacementCandidate(
                region="us-south1",
                zones=["us-south1-a", "us-south1-b", "us-south1-c"],
                subnetwork="ge-batch-subnet-us-south1",
                machine_types=["e2-standard-4"],
            ),
            PlacementCandidate(
                region="us-east5",
                zones=["us-east5-a", "us-east5-b", "us-east5-c"],
                subnetwork="ge-batch-subnet-us-east5",
                machine_types=["e2-standard-4"],
            ),
        ]
    )
    runner = PlacementFakeRunner()
    service = _service(session, runner, settings)
    fitted, metric, *_rest = await service._group_eligible_from(job, runner)(3, 1)
    assert metric is None
    assert fitted is not None and fitted.index == 4 and fitted.region == "us-east5"


async def test_a_solo_a100_uses_a_later_seller(session, users) -> None:
    """us-east1 does not sell A100-80GB. The solo index is the later seller."""
    job = await _solo(session, ["A100-80GB"])
    settings = GcpBatchSettings(
        placements=[
            PlacementCandidate(
                region="us-east1",
                zones=["us-east1-b", "us-east1-c", "us-east1-d"],
                machine_types=["e2-standard-4"],
            ),
            PlacementCandidate(
                region="us-east4",
                zones=["us-east4-c"],
                subnetwork="ge-batch-subnet-us-east4",
                machine_types=["n2-standard-4"],
            ),
        ]
    )
    runner = PlacementFakeRunner()
    service = _service(session, runner, settings)
    placed = await service._with_placement_candidate(session, job, runner, _spec(job))
    assert placed.environment_kwargs["placement_candidate_index"] == 1
    assert "machine_type" not in placed.environment_kwargs


async def test_a_solo_cpu_job_does_not_pin_a_machine_type(session, users) -> None:
    """A solo CPU job stays at index 0 and does not name a machine type."""
    job = await _solo(session, None)
    runner = PlacementFakeRunner()
    service = _service(session, runner, _east1_only())
    placed = await service._with_placement_candidate(session, job, runner, _spec(job))
    assert placed.environment_kwargs["placement_candidate_index"] == 0
    assert "machine_type" not in placed.environment_kwargs


async def test_an_a100_group_with_no_seller_fails_before_submit(session, users) -> None:
    """A100-80GB in us-east1 only fails as environment_configuration."""
    _, [job] = await _seed_group(session, count=1)
    session.add(
        JobSandboxGpu(
            job_id=job.job_id, phase="agent", count=1, gpu_types=["A100-80GB"]
        )
    )
    await session.commit()
    await session.refresh(job, ["sandbox_gpus", "sandbox_images"])
    runner = PlacementFakeRunner()
    service = _service(session, runner, _east1_only())
    await _admit(service, session, job)
    await _launch(service, session, job)
    await session.commit()
    await session.refresh(job)
    assert job.status is RunStatus.FAILED
    assert job.failure_reason == "environment_configuration"
    assert job.failure_retryable is False
    assert job.attempts == 0
    assert runner.submissions == []


async def test_a_mixed_group_never_hands_a_sibling_a_shape_of_the_other_class(
    session, users
) -> None:
    """Sonnet review (PR 641): a GPU sibling reads a CPU decision shape as no shape,
    and a CPU sibling a GPU one, so each follows the index and never thrashes."""
    group_id, jobs = await _seed_group(session, count=2)
    session.add(
        JobSandboxGpu(job_id=jobs[0].job_id, phase="agent", count=1, gpu_types=["T4"])
    )
    await session.commit()
    runner = PlacementFakeRunner()
    service = _service(session, runner)
    for job in jobs:
        await session.refresh(job, ["sandbox_gpus", "sandbox_images"])
    gpu, cpu = (service._placement_observer(job, runner) for job in jobs)
    assert gpu is not None and cpu is not None
    t4 = "n1-standard-4+nvidia-tesla-t4:1"
    for shape, gpu_reads, cpu_reads in (
        ("e2-standard-4", None, "e2-standard-4"),
        (t4, t4, None),
        ("g2-standard-4", None, None),  # an L4 this T4-only task never declared
    ):
        await store.seed_placement_decision(
            session,
            group_id=group_id,
            candidate_index=1,
            region="us-east4",
            zone=None,
            machine_type=shape,
            quota_paced=None,
        )
        await session.execute(
            sa.update(RunGroupPlacementDecision)
            .where(RunGroupPlacementDecision.group_id == group_id)
            .values(machine_type=shape)
        )
        await session.commit()
        gpu_settled = await gpu.current_placement()
        cpu_settled = await cpu.current_placement()
        assert gpu_settled is not None and cpu_settled is not None
        assert (gpu_settled.candidate_index, cpu_settled.candidate_index) == (1, 1)
        assert (gpu_settled.machine_type, cpu_settled.machine_type) == (
            gpu_reads,
            cpu_reads,
        )


# --- stock-out marks and re-ranking in either direction (2026-09-28) ---------

CENTRAL = DEFAULT_US_PLACEMENTS[2]


async def _grouped_observer(
    session, runner: PlacementFakeRunner, *, count: int = 6, at: int | None = None
) -> tuple[UUID, list[JobSubmission], PlacementObserver]:
    """A group whose decision sits at candidate `at` (seeded like the launcher)."""
    group_id, jobs = await _seed_group(session, count=count)
    if at is not None:
        candidate = DEFAULT_US_PLACEMENTS[at]
        await store.seed_placement_decision(
            session,
            group_id=group_id,
            candidate_index=at,
            region=candidate.region,
            zone=candidate.zones[0],
            machine_type=candidate.machine_types[0],
        )
    await session.commit()
    await session.refresh(jobs[0])
    observer = _service(session, runner)._placement_observer(jobs[0], runner)
    assert observer is not None
    return group_id, jobs, observer


async def _mark_central(session, *, age: timedelta = timedelta(0)) -> None:
    """Every us-central1 zone stocked out for its one shape, `age` ago."""
    for zone in CENTRAL.zones:
        await store.record_zone_stockout(
            session,
            zone=zone,
            machine_type=CENTRAL.machine_types[0],
            reason_code="ZONE_RESOURCE_POOL_EXHAUSTED",
            job_id=None,
        )
    await session.execute(
        sa.update(GcpZoneStockout).values(observed_at=sa.func.now() - age)
    )
    await session.commit()


async def test_a_stockout_report_records_a_zone_mark_for_every_phase_and_solo_jobs(
    session, users
) -> None:
    runner = PlacementFakeRunner()
    group_id, jobs, observer = await _grouped_observer(session, runner, at=0)
    solo = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        status=RunStatus.RUNNING,
        environment="gcpbatch",
        harbor_job_config={"n_attempts": 1, "agents": [{"name": "nop"}]},
        max_attempts=3,
    )
    session.add(solo)
    await session.commit()
    await session.refresh(solo)
    solo_observer = _service(session, runner)._placement_observer(solo, runner)
    assert solo_observer is not None
    reports = [
        (observer, "agent", "us-central1-a"),
        (observer, "grader", "us-central1-b"),
        (solo_observer, "agent", "us-central1-c"),
    ]
    for reporter, phase, zone in reports:
        answer = await reporter.attempt_ended(
            2,
            1,
            "stockout",
            "ZONE_RESOURCE_POOL_EXHAUSTED",
            phase=phase,
            zone=zone,
            machine_type="n2-standard-4",
        )
        assert answer is None  # a zone outcome alone never moves the group
    marks = await store.recent_zone_stockouts(session)
    assert set(marks) == {(zone, "n2-standard-4") for _, _, zone in reports}
    rows = await session.scalars(sa.select(GcpZoneStockout.reason_code))
    assert set(rows) == {"ZONE_RESOURCE_POOL_EXHAUSTED"}
    assert (await _decision(session, group_id)).candidate_index == 0


async def test_a_held_report_clears_the_zone_mark(session, users) -> None:
    runner = PlacementFakeRunner()
    _, jobs, observer = await _grouped_observer(session, runner, at=2)
    await _mark_central(session)
    await observer.attempt_ended(
        2,
        1,
        "held",
        None,
        phase="agent",
        zone="us-central1-b",
        machine_type=CENTRAL.machine_types[0],
    )
    marks = await store.recent_zone_stockouts(session)
    assert set(marks) == {
        (z, CENTRAL.machine_types[0]) for z in CENTRAL.zones if z != "us-central1-b"
    }


async def test_a_stale_candidate_left_report_cannot_move_the_decision(
    session, users
) -> None:
    """The group was re-ranked to 0; a late `stalled` for 2 is a compare-and-swap
    against an index the row no longer holds, so nothing moves."""
    runner = PlacementFakeRunner(capacity=FakeCapacity({}))
    group_id, _, observer = await _grouped_observer(session, runner, at=0)
    answer = await observer.attempt_ended(
        2, 1, "stalled", "ZONE_RESOURCE_POOL_EXHAUSTED", phase="agent"
    )
    assert answer is not None and answer.candidate_index == 0
    assert (await _decision(session, group_id)).candidate_index == 0


async def test_a_routine_recheck_keeps_a_usable_candidate_even_behind_a_fuller_one(
    session, users
) -> None:
    """183 stickiness: a wave of two at us-east4 keeps the group there although
    us-east1 fits all six; a runner started at 2 is sent back to 1."""
    runner = PlacementFakeRunner(capacity=FakeCapacity({"us-east4": {"CPUS": 8.0}}))
    group_id, _, observer = await _grouped_observer(session, runner, at=1)
    answer = await observer.attempt_started(
        2, "us-central1", "us-central1-a", "e2-standard-4", 1, phase="agent"
    )
    assert answer is not None and answer.candidate_index == 1
    decision = await _decision(session, group_id)
    assert decision.candidate_index == 1
    assert _quota_paced(decision)["wave_size"] == 2


async def test_a_recheck_moves_off_a_stocked_out_candidate_to_an_earlier_one(
    session, users
) -> None:
    runner = PlacementFakeRunner(capacity=FakeCapacity({}))
    group_id, jobs, observer = await _grouped_observer(session, runner, at=2)
    await _mark_central(session)
    answer = await observer.attempt_started(
        2, "us-central1", "us-central1-a", "e2-standard-4", 1, phase="agent"
    )
    assert answer is not None and answer.candidate_index == 0
    decision = await _decision(session, group_id)
    assert (decision.candidate_index, decision.region) == (0, "us-east1")
    assert decision.decided_by_job_id == jobs[0].job_id


async def test_marks_older_than_the_ttl_do_not_rank(session, users) -> None:
    runner = PlacementFakeRunner(capacity=FakeCapacity({}))
    group_id, _, observer = await _grouped_observer(session, runner, at=2)
    await _mark_central(session, age=timedelta(seconds=STOCKOUT_TTL_SECONDS, minutes=1))
    assert await store.recent_zone_stockouts(session) == {}
    answer = await observer.attempt_started(
        2, "us-central1", "us-central1-a", "e2-standard-4", 1, phase="agent"
    )
    assert answer is None
    assert (await _decision(session, group_id)).candidate_index == 2


async def test_a_start_elsewhere_learns_the_decision_in_either_direction(
    session, users
) -> None:
    runner = PlacementFakeRunner(capacity=FakeCapacity({}))
    group_id, _, observer = await _grouped_observer(session, runner, at=1)
    for reported in (0, 3):
        answer = await observer.attempt_started(
            reported,
            DEFAULT_US_PLACEMENTS[reported].region,
            DEFAULT_US_PLACEMENTS[reported].zones[0],
            "e2-standard-4",
            1,
            phase="agent",
        )
        assert answer is not None and answer.candidate_index == 1
        assert (await _decision(session, group_id)).candidate_index == 1


async def test_a_measured_graders_peak_reaches_the_lane(
    session, users, monkeypatch
) -> None:
    """The launch path stamps the peak its lookup finds, and nothing when it finds
    none; the lookup itself runs on real rows in test_compute_metering_batch."""
    from ge_core.gcp_batch.manifest import GRADER_PEAK

    peak = {"cores": 0.9, "memory_mib": 1800}

    async def lookup(_session, config, _source_agent_job_id):
        """The measured job's peak; nothing for any other."""
        return peak if config["agents"][0].get("model_name") == "measured" else None

    monkeypatch.setattr("ge_worker.service.measured_grader_peak", lookup)
    gcp = GcpBatchSettings(
        machine_type="n2-standard-4",
        placements=[
            PlacementCandidate(
                region="us-east1", zones=["us-east1-b"], machine_types=["n2-standard-4"]
            )
        ],
    )
    _, (measured, unmeasured) = await _seed_group(session, count=2)
    measured.harbor_job_config = {
        "n_attempts": 1,
        "agents": [{"name": "nop", "model_name": "measured"}],
    }
    await session.commit()
    runner = PlacementFakeRunner(
        capacity=FakeCapacity({"us-east1": {"N2_CPUS": 100.0}})
    )
    service = _service(session, runner, gcp=gcp)
    await _launch(service, session, measured)
    await _launch(service, session, unmeasured)
    stamped = [s.environment_kwargs.get(GRADER_PEAK) for s in runner.submissions]
    assert stamped == [peak, None]
