"""AWS dispatch has its own capacity policy and independent SQL sessions."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_durability import FakeRunner, make_service

from ge_api.db.tables.jobs import JobSubmission
from ge_core.aws_batch.models import AwsBatchSettings
from ge_core.ports.runner import RunStatus
from ge_worker.settings import WorkerSettings
from ge_worker.testing import drive


async def test_aws_dispatch_does_not_inherit_local_or_gcp_caps(isolated_engine):
    class ConcurrentRunner(FakeRunner):
        def __init__(self):
            super().__init__()
            self.inflight = 0
            self.peak = 0
            self.both_submitting = asyncio.Event()

        async def submit(self, spec):
            self.inflight += 1
            self.peak = max(self.peak, self.inflight)
            if self.inflight == 2:
                self.both_submitting.set()
            try:
                await asyncio.wait_for(self.both_submitting.wait(), timeout=2)
                return await super().submit(spec)
            finally:
                self.inflight -= 1

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    remote = ConcurrentRunner()
    job_ids = [uuid4() for _ in range(2)]
    async with factory() as session:
        session.add_all(
            [
                JobSubmission(
                    job_id=job_id,
                    kind="harbor_run",
                    status=RunStatus.PENDING,
                    environment="awsbatch",
                    sandbox_vcpus=4,
                    sandbox_memory_mib=8192,
                    sandbox_disk_gib=100,
                    harbor_job_config={"n_attempts": 1, "agents": [{"name": "nop"}]},
                    max_attempts=1,
                )
                for job_id in job_ids
            ]
        )
        await session.commit()
        service = make_service(
            session,
            FakeRunner(),
            WorkerSettings(
                max_running_jobs=1,
                max_launches_per_tick=1,
                max_aws_launches_per_tick=500,
                runtime_index_batch=0,
                reconcile_interval_seconds=0,
            ),
        )
        service._sessionmaker = factory
        # 229d's deployment-wide cap is orthogonal to this test's claim (local
        # and GCP caps don't bound AWS); keep it wide enough to admit all of them.
        wide_settings = service._services.settings.model_copy(
            update={"awsbatch": AwsBatchSettings(max_running_jobs=2)}
        )
        service._services = replace(
            service._services, runners={"awsbatch": remote}, settings=wide_settings
        )
    # Each admitted job's launch is its own activity, so they run at once.
    await drive(service, concurrent_launches=True)
    assert {spec.job_id for spec in remote.submissions} == set(job_ids)
    assert all(
        spec.environment_kwargs["resources"]["vcpus"] == 4
        for spec in remote.submissions
    )
    assert remote.peak == 2
    async with factory() as session:
        remaining = await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.status == RunStatus.PENDING)
        )
        assert remaining == 0


@pytest.mark.parametrize("limit", [1, 500])
async def test_aws_candidate_selection_obeys_its_own_tick_limit(isolated_engine, limit):
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    job_ids = [UUID(int=index) for index in range(1, 502)]
    now = datetime.now(UTC)
    async with factory() as session:
        await session.execute(
            sa.insert(JobSubmission),
            [
                {
                    "job_id": job_id,
                    "kind": "harbor_run",
                    "status": RunStatus.PENDING,
                    "environment": "awsbatch",
                    "sandbox_vcpus": 4,
                    "sandbox_memory_mib": 8192,
                    "sandbox_disk_gib": 100,
                    "harbor_job_config": {"jobs": []},
                    "submitted_at": now,
                    "available_at": now,
                    # What a waiting workflow leaves (`JobService.mark_waiting`).
                    "workflow_run_id": f"test-run-{job_id}",
                    "wait_reason": "capacity",
                }
                for job_id in job_ids
            ],
        )
        await session.commit()
        service = make_service(
            session,
            FakeRunner(),
            WorkerSettings(max_launches_per_tick=1, max_aws_launches_per_tick=limit),
        )

        selected = await service._aws_claimable_ids(session)

        assert selected == job_ids[:limit]
        assert await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.status == RunStatus.PENDING)
        ) == len(job_ids)


async def test_aws_candidate_snapshot_filters_before_the_tick_limit(isolated_engine):
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    earlier, snapshot_job = UUID(int=1), UUID(int=2)
    now = datetime.now(UTC)
    async with factory() as session:
        session.add_all(
            [
                JobSubmission(
                    job_id=job_id,
                    kind="harbor_run",
                    status=RunStatus.PENDING,
                    environment="awsbatch",
                    sandbox_vcpus=4,
                    sandbox_memory_mib=8192,
                    sandbox_disk_gib=100,
                    harbor_job_config={"n_attempts": 1, "agents": [{"name": "nop"}]},
                    submitted_at=now,
                    available_at=now,
                    workflow_run_id=f"test-run-{job_id}",
                    wait_reason="capacity",
                )
                for job_id in (earlier, snapshot_job)
            ]
        )
        await session.flush()
        service = make_service(
            session,
            FakeRunner(),
            WorkerSettings(max_aws_launches_per_tick=1),
        )

        selected = await service._aws_claimable_ids(
            session, candidate_job_ids={snapshot_job}
        )

        assert selected == [snapshot_job]


async def test_aws_running_jobs_are_capped_deployment_wide(isolated_engine):
    """229d: GE_AWSBATCH__MAX_RUNNING_JOBS bounds RUNNING awsbatch jobs across
    every group, independent of the per-group `max_group_slots` ceiling."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    remote = FakeRunner()
    job_ids = [uuid4() for _ in range(5)]
    async with factory() as session:
        session.add_all(
            [
                JobSubmission(
                    job_id=job_id,
                    kind="harbor_run",
                    status=RunStatus.PENDING,
                    environment="awsbatch",
                    sandbox_vcpus=4,
                    sandbox_memory_mib=8192,
                    sandbox_disk_gib=100,
                    harbor_job_config={"n_attempts": 1, "agents": [{"name": "nop"}]},
                    max_attempts=1,
                )
                for job_id in job_ids
            ]
        )
        await session.commit()
        service = make_service(
            session,
            FakeRunner(),
            WorkerSettings(
                max_running_jobs=100,
                max_concurrent_vms=100,
                max_launches_per_tick=100,
                max_aws_launches_per_tick=500,
                runtime_index_batch=0,
                reconcile_interval_seconds=0,
            ),
        )
        new_settings = service._services.settings.model_copy(
            update={"awsbatch": AwsBatchSettings(max_running_jobs=2)}
        )
        service._services = replace(
            service._services, runners={"awsbatch": remote}, settings=new_settings
        )
        service._sessionmaker = factory
    await drive(service)
    async with factory() as session:
        running = await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.status == RunStatus.RUNNING)
        )
        pending = await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.status == RunStatus.PENDING)
        )
        assert running == 2
        assert pending == 3
    assert len(remote.submissions) == 2


async def test_real_aws_runner_refusal_is_acknowledged_without_a_retry_loop(
    isolated_engine, tmp_path, monkeypatch
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_core.adapters.aws_batch_runner import AwsBatchRunner
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.aws_batch.models import AwsBatchSettings, RegionConfig
    from ge_core.gcp_batch.objects import NamedObjectMissing
    from ge_core.ports.runner import RuntimeState

    values = {}

    async def read(name):
        if name not in values:
            raise NamedObjectMissing(name)
        return values[name]

    async def write(name, data):
        values[name] = data

    store = SimpleNamespace(read=read, write=write, delete=AsyncMock())
    region = RegionConfig(
        region="us-east-2",
        bucket="bucket",
        agent_queue="aq",
        grader_queue="gq",
        agent_template="at",
        grader_template="gt",
        agent_definition="ad",
        grader_definition="gd",
        subnets={"az": "subnet"},
        instance_types=["m6i.xlarge"],
        runner_image="unused",
    )
    settings = AwsBatchSettings(regions=[region])
    clients = SimpleNamespace(call=AsyncMock(), settings=settings)
    remote = AwsBatchRunner(
        tmp_path / "runs",
        settings=settings,
        storage=LocalFileStorage(tmp_path / "cas"),
        clients=clients,
    )
    remote.ensure_ready = AsyncMock()
    remote._named = lambda *args, **kwargs: store
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.regional_capacity",
        AsyncMock(return_value=None),
    )
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    job_id = uuid4()
    async with factory() as session:
        session.add(
            JobSubmission(
                job_id=job_id,
                kind="harbor_run",
                status=RunStatus.PENDING,
                environment="awsbatch",
                sandbox_vcpus=4,
                sandbox_memory_mib=8192,
                sandbox_disk_gib=100,
                harbor_job_config={"n_attempts": 1, "agents": [{"name": "nop"}]},
                max_attempts=1,
            )
        )
        await session.commit()
        service = make_service(
            session,
            FakeRunner(),
            WorkerSettings(
                runtime_index_batch=0,
                reconcile_interval_seconds=0,
            ),
        )
        service._sessionmaker = factory
        service._services = replace(service._services, runners={"awsbatch": remote})
    await drive(service)
    await drive(service)
    async with factory() as session:
        job = await session.get(JobSubmission, job_id)
        assert job.status == RunStatus.FAILED
        assert job.failure_reason == "capacity_unavailable"
        assert job.failure_retryable is True
        assert await service._runtime_state(job) is RuntimeState.INACTIVE
        assert job.finished_at is not None
    assert {call.args[2] for call in clients.call.await_args_list} == {"delete_secret"}
    assert all(
        str(job_id) in call.kwargs["SecretId"] for call in clients.call.await_args_list
    )


async def test_late_initial_group_jobs_get_a_fresh_acquisition_window(isolated_engine):
    """Codex PR 248: jobs beyond the per-tick cap must not inherit an expired
    group deadline (set by `_start_aws_admission`) and be refused unattempted."""
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from test_placement_decision import _seed_group, _seed_users

    from ge_api.db.tables.run_groups import RunGroup

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    admitted: list[tuple[UUID, object]] = []

    async def admit(group_id, jobs, *, phase="agent", deadline=None):
        admitted.append((group_id, deadline))
        return {job_id: {"status": "refused"} for job_id in jobs}

    async with factory() as session:
        await _seed_users(session)
        group_id, jobs = await _seed_group(session, count=2)
        for job in jobs:
            # The frozen AWS columns finalize_run_group writes (sandbox.py
            # resolve_aws_sandbox -> Resources), already claimed by the tick.
            job.environment = "awsbatch"
            job.sandbox_project_id = job.sandbox_region = None
            job.sandbox_vcpus, job.sandbox_memory_mib, job.sandbox_disk_gib = (
                4,
                8192,
                100,
            )
            job.status = RunStatus.RUNNING
        group = await session.get(RunGroup, group_id)
        group.environment = "awsbatch"
        group.aws_admission_deadline = datetime.now(UTC) - timedelta(seconds=5)
        await session.commit()
        service = make_service(session, FakeRunner(), WorkerSettings())
        service._sessionmaker = factory
        service._services = replace(
            service._services,
            runners={"awsbatch": SimpleNamespace(admit=admit)},
        )
        service.claim_and_launch = AsyncMock()
    await service._admit_aws_groups([job.job_id for job in jobs])
    assert [deadline for _, deadline in admitted] == [None]


async def test_a_denied_fleet_request_fails_the_job_with_the_aws_code(
    isolated_engine, tmp_path, monkeypatch
):
    """Live rerun ee83a4c0 (PR 248): an IAM denial must not read like a timeout."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from botocore.exceptions import ClientError

    from ge_core.adapters.aws_batch_runner import AwsBatchRunner
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.aws_batch.models import (
        AwsBatchSettings,
        RegionalCapacity,
        RegionConfig,
    )
    from ge_core.gcp_batch.objects import NamedObjectMissing

    values = {}

    async def read(name):
        if name not in values:
            raise NamedObjectMissing(name)
        return values[name]

    async def write(name, data):
        values[name] = data

    async def create(name, data):
        values.setdefault(name, data)
        return values[name] is data

    store = SimpleNamespace(read=read, write=write, create=create, delete=AsyncMock())
    region = RegionConfig(
        region="us-east-2",
        bucket="bucket",
        agent_queue="aq",
        grader_queue="gq",
        agent_template="at",
        grader_template="gt",
        agent_definition="ad",
        grader_definition="gd",
        subnets={"az": "subnet"},
        instance_types=["m6i.xlarge"],
        runner_image="unused",
    )
    settings = AwsBatchSettings(regions=[region])
    clients = SimpleNamespace(call=AsyncMock(), settings=settings)
    remote = AwsBatchRunner(
        tmp_path / "runs",
        settings=settings,
        storage=LocalFileStorage(tmp_path / "cas"),
        clients=clients,
    )
    remote.ensure_ready = AsyncMock()
    remote._named = lambda *args, **kwargs: store
    denied = ClientError(
        {
            "Error": {
                "Code": "UnauthorizedOperation",
                "Message": (
                    "You are not authorized to perform this operation. User: "
                    "arn:aws:iam::076463784618:user/ge-awsbatch-worker is not "
                    "authorized to perform: ec2:CreateFleet on resource: "
                    "arn:aws:ec2:us-east-2:076463784618:instance/* ... Encoded "
                    "authorization failure message: QXAhMIyWMZRb"
                ),
            },
            "ResponseMetadata": {"HTTPStatusCode": 403},
        },
        "CreateFleet",
    )
    remote.fleet = SimpleNamespace(
        acquire=AsyncMock(side_effect=denied),
        terminate=AsyncMock(),
        recover=AsyncMock(),
    )
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.regional_capacity",
        AsyncMock(
            return_value=RegionalCapacity(
                region="us-east-2",
                instance_types=["m6i.xlarge"],
                subnets={"az": "subnet"},
                available_instances=1,
            )
        ),
    )
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    job_id = uuid4()
    async with factory() as session:
        session.add(
            JobSubmission(
                job_id=job_id,
                kind="harbor_run",
                status=RunStatus.PENDING,
                environment="awsbatch",
                sandbox_vcpus=4,
                sandbox_memory_mib=8192,
                sandbox_disk_gib=100,
                harbor_job_config={"n_attempts": 1, "agents": [{"name": "nop"}]},
                max_attempts=1,
            )
        )
        await session.commit()
        service = make_service(
            session,
            FakeRunner(),
            WorkerSettings(runtime_index_batch=0, reconcile_interval_seconds=0),
        )
        service._sessionmaker = factory
        service._services = replace(service._services, runners={"awsbatch": remote})
    await drive(service)
    await drive(service)
    async with factory() as session:
        job = await session.get(JobSubmission, job_id)
        assert job.status == RunStatus.FAILED
        assert job.failure_reason == "UnauthorizedOperation"
        assert job.failure_retryable is False
        ref = json.loads(job.external_ref)
        assert "UnauthorizedOperation" in ref["error"]
        assert ref["agent"]["allocation_status"] == "unknown"


async def test_unready_aws_profile_leaves_pending_jobs_unclaimed(isolated_engine):
    """PR 248 round 7, thread PRRT_kwDOT8sw5c6gtEOI: a missing/revoked/wrong-
    account profile must fail the STS probe before any AWS job is claimed
    RUNNING, not after -- claims must never outlive a failed admission."""

    class UnreadyAwsRunner(FakeRunner):
        def __init__(self) -> None:
            super().__init__()
            self.readiness_checks = 0

        async def ensure_ready(self) -> None:
            self.readiness_checks += 1
            raise ValueError("AWS credentials belong to a different account")

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    unready = UnreadyAwsRunner()
    job_id = uuid4()
    async with factory() as session:
        session.add(
            JobSubmission(
                job_id=job_id,
                kind="harbor_run",
                status=RunStatus.PENDING,
                environment="awsbatch",
                sandbox_vcpus=4,
                sandbox_memory_mib=8192,
                sandbox_disk_gib=100,
                harbor_job_config={"n_attempts": 1, "agents": [{"name": "nop"}]},
                max_attempts=1,
            )
        )
        await session.commit()
        service = make_service(
            session,
            FakeRunner(),
            WorkerSettings(runtime_index_batch=0, reconcile_interval_seconds=0),
        )
        service._sessionmaker = factory
        service._services = replace(service._services, runners={"awsbatch": unready})
    await drive(service)
    assert unready.readiness_checks == 1
    assert unready.submissions == []
    async with factory() as session:
        job = await session.get(JobSubmission, job_id)
        assert job.status == RunStatus.PENDING
        assert job.attempts == 0


def test_invalid_aws_configuration_is_not_a_served_worker_lane(tmp_path):
    from unittest.mock import Mock

    from ge_core.adapters.factory import build_services
    from ge_core.config import Settings
    from ge_worker.service import JobService

    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        awsbatch={"enabled": True, "regions": [{"images": {}}]},
    )
    services = build_services(settings)
    worker = JobService(Mock(), services, WorkerSettings(_env_file=None))
    assert worker._served_environments() == ["docker"]
    assert worker._remote_environments() == []


def test_a_lane_the_deployment_does_not_allow_is_not_claimed(tmp_path):
    """Review P2: the hosted worker claimed docker jobs though the VM runs none."""
    from unittest.mock import Mock

    from ge_core.adapters.factory import build_services
    from ge_core.config import Settings
    from ge_worker.service import JobService

    settings = Settings(
        _env_file=None, data_dir=tmp_path, runner={"allowed_lanes": ["gcpbatch"]}
    )
    worker = JobService(
        Mock(), build_services(settings), WorkerSettings(_env_file=None)
    )

    assert "docker" not in worker._served_environments()


async def test_an_aws_launch_waits_for_its_groups_acquisition_intent(isolated_engine):
    """Devin, PR 503: a job woken by its 60 s fallback mid-admission must not start
    an acquisition of its own; it launches on the group's journaled intent."""
    lookups: list[bool] = []

    class Journal:
        async def lookup(self, job_id, phase):
            lookups.append(len(lookups) >= 2)
            return object() if lookups[-1] else None

    class JournaledRunner(FakeRunner):
        allocation_journal = Journal()

        async def submit(self, spec):
            assert lookups and lookups[-1], "submitted before the group's intent"
            return await super().submit(spec)

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    remote = JournaledRunner()
    job_id = uuid4()
    async with factory() as session:
        session.add(
            JobSubmission(
                job_id=job_id,
                kind="harbor_run",
                status=RunStatus.PENDING,
                environment="awsbatch",
                sandbox_vcpus=4,
                sandbox_memory_mib=8192,
                sandbox_disk_gib=100,
                harbor_job_config={"n_attempts": 1, "agents": [{"name": "nop"}]},
                max_attempts=1,
            )
        )
        await session.commit()
        service = make_service(
            session,
            FakeRunner(),
            WorkerSettings(runtime_index_batch=0, reconcile_interval_seconds=0),
        )
        service._sessionmaker = factory
        service._services = replace(service._services, runners={"awsbatch": remote})
    await drive(service)
    assert [spec.job_id for spec in remote.submissions] == [job_id]
    assert lookups == [False, False, True]
