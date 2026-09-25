"""The worker claims only the lanes it serves (ticket 121)."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from driver import drive

from ge_api.db.tables.jobs import JobSubmission
from ge_core.ports.runner import RunHandle, RunStatus
from ge_worker import store
from ge_worker.service import apply_provider_metadata


async def _enqueue(session, environment: str) -> JobSubmission:
    job = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        status=RunStatus.PENDING,
        environment=environment,
        sandbox_project_id="p" if environment == "gcpbatch" else None,
        sandbox_region="r" if environment == "gcpbatch" else None,
        harbor_job_config={"n_attempts": 1, "agents": [{"name": "nop"}]},
        max_attempts=3,
    )
    session.add(job)
    await session.commit()
    return job


async def test_claim_leaves_unserved_lanes_for_another_worker(session, users) -> None:
    batch = await _enqueue(session, "gcpbatch")
    local = await _enqueue(session, "docker")

    claimed = await store.claim(session, environments=["docker"])
    assert claimed is not None and claimed.job_id == local.job_id
    await session.commit()

    assert await store.claim(session, environments=["docker"]) is None
    await session.commit()

    claimed = await store.claim(session, environments=["docker", "gcpbatch"])
    assert claimed is not None and claimed.job_id == batch.job_id
    assert claimed.environment_kwargs == {"project_id": "p", "region": "r"}


async def test_provider_metadata_lands_as_phase_rows(session, users) -> None:
    job = await _enqueue(session, "gcpbatch")
    await session.refresh(job, attribute_names=["provider_phases"])
    apply_provider_metadata(
        job,
        {
            "provider": "gcpbatch",
            "machine_type": "e2-standard-4",
            "artifact_ref": "gs://b/jobs/x/",
            "phases": {
                "agent": {
                    "job_name": "projects/p/locations/r/jobs/ge-x-agent",
                    "uid": "u1",
                    "state": "SUCCEEDED",
                    "created_at": "2026-08-28T19:43:19+00:00",
                    "running_at": "2026-08-28T19:44:32+00:00",
                    "capacity_acquired_at": "2026-08-28T19:44:01+00:00",
                    "ended_at": "2026-08-28T19:45:42+00:00",
                    "harbor_status": "succeeded",
                    "harbor_exit_code": 0,
                    "output_digest": "sha256:" + "a" * 64,
                },
                "grader": {"job_name": "projects/p/locations/r/jobs/ge-x-grader"},
            },
        },
    )
    await session.commit()
    await session.refresh(job, attribute_names=["provider_phases", "artifact_ref"])
    rows = {row.phase: row for row in job.provider_phases}
    assert set(rows) == {"agent", "grader"}
    assert rows["agent"].running_at is not None and rows["agent"].harbor_exit_code == 0
    # 183: capacity acquired (reservation held) is distinct from running (boot).
    assert rows["agent"].capacity_acquired_at is not None
    assert rows["agent"].capacity_acquired_at < rows["agent"].running_at
    assert rows["agent"].machine_type == "e2-standard-4"
    assert rows["grader"].state is None
    assert job.artifact_ref == "gs://b/jobs/x/"
    # Idempotent on replay: the same report updates rather than duplicates.
    apply_provider_metadata(job, {"phases": {"agent": {"job_name": "n", "state": "X"}}})
    await session.commit()
    await session.refresh(job, attribute_names=["provider_phases"])
    assert len(job.provider_phases) == 2


async def test_the_task_org_selects_the_dataset_template(session, users) -> None:
    from ge_api.db.tables import Task

    task = Task(
        org="agencybench",
        name="backend-scenario1",
        version=1,
        digest="sha256:" + "d" * 64,
        contributor_id="dev-contributor",
        title="Backend scenario 1",
    )
    session.add(task)
    await session.flush()
    job = await _enqueue(session, "gcpbatch")
    job.task_id = task.task_id
    await session.flush()

    assert await store.task_org(session, job) == "agencybench"
    assert await store.task_org(session, await _enqueue(session, "docker")) is None


async def test_unserved_lanes_are_not_adopted_cancelled_or_terminalized(
    session, users
) -> None:
    batch = await _enqueue(session, "gcpbatch")
    batch.status = RunStatus.RUNNING
    batch.external_ref = "{}"
    await session.flush()

    assert await store.adopt_running(session, environments=["docker"]) == []
    adopted = await store.adopt_running(session, environments=["docker", "gcpbatch"])
    assert [j.job_id for j in adopted] == [batch.job_id]

    batch.cancel_requested_at = datetime.now(UTC)
    await session.flush()
    assert await store.claim_cancellation(session, environments=["docker"]) is None
    assert await store.claim_terminalization(session, environments=["docker"]) is None
    claimed = await store.claim_cancellation(session, environments=["gcpbatch"])
    assert claimed is not None and claimed.job_id == batch.job_id


async def test_a_full_local_cap_still_claims_remote_lane_jobs(session, users) -> None:
    """Batch jobs hold slots for a VM lifetime; they get their own cap (121)."""
    from dataclasses import replace

    from test_durability import FakeRunner, make_service

    from ge_worker.settings import WorkerSettings

    runner = FakeRunner()
    remote_runner = FakeRunner()
    settings = WorkerSettings(
        lease_seconds=60, poll_interval_seconds=0.01, max_running_jobs=1
    )
    service = make_service(session, runner, settings)
    service._services = replace(service._services, runners={"gcpbatch": remote_runner})

    local_running = await _enqueue(session, "docker")
    local_running.status = RunStatus.RUNNING
    await _enqueue(session, "docker")
    batch = await _enqueue(session, "gcpbatch")
    await session.flush()

    await drive(service)
    assert [spec.job_id for spec in remote_runner.submissions] == [batch.job_id]
    assert runner.submissions == []


async def test_a_runner_classified_capacity_failure_keeps_its_reason(
    session, users
) -> None:
    """164 KTD11: the runner's reason survives. 182: capacity_unavailable is
    in the registry, so its retryable=True survives too (launch 14e197cc)."""
    from dataclasses import replace

    from test_durability import FakeRunner, make_service

    from ge_worker.settings import WorkerSettings

    settings = WorkerSettings(
        lease_seconds=60, poll_interval_seconds=0.01, max_running_jobs=1
    )
    service = make_service(session, FakeRunner(), settings)
    service._services = replace(service._services, runners={"gcpbatch": FakeRunner()})
    job = await _enqueue(session, "gcpbatch")

    await service._record_terminal_failure(
        session,
        job,
        RunHandle(
            job_id=job.job_id,
            status=RunStatus.FAILED,
            failure_stage="agent",
            failure_reason="capacity_unavailable",
            failure_retryable=True,
        ),
    )

    assert job.failure_stage == "agent"
    assert job.failure_reason == "capacity_unavailable"
    assert job.failure_retryable is True


async def test_a_quota_paced_capacity_failure_keeps_its_retryable_reason(
    session, users
) -> None:
    """180 addendum 2: KTD11's blanket non-retryable rule excepts exactly the
    globally-paced capacity reason, unlike a plain capacity_unavailable."""
    from dataclasses import replace

    from test_durability import FakeRunner, make_service

    from ge_worker.settings import WorkerSettings

    settings = WorkerSettings(
        lease_seconds=60, poll_interval_seconds=0.01, max_running_jobs=1
    )
    service = make_service(session, FakeRunner(), settings)
    service._services = replace(service._services, runners={"gcpbatch": FakeRunner()})
    job = await _enqueue(session, "gcpbatch")

    await service._record_terminal_failure(
        session,
        job,
        RunHandle(
            job_id=job.job_id,
            status=RunStatus.FAILED,
            failure_stage="grader",
            failure_reason="capacity_unavailable_quota_paced",
            failure_retryable=True,
        ),
    )

    assert job.failure_stage == "grader"
    assert job.failure_reason == "capacity_unavailable_quota_paced"
    assert job.failure_retryable is True


async def test_a_prompt_no_capacity_refusal_keeps_its_retryable_reason(
    session, users
) -> None:
    """fodP5: the runner reports `placement_no_capacity` retryably; KTD11's
    blanket non-retryable rule must except it too, not just the quota-paced
    reason, or a placeable job never gets the standalone retry it earned."""
    from dataclasses import replace

    from test_durability import FakeRunner, make_service

    from ge_worker.settings import WorkerSettings

    settings = WorkerSettings(
        lease_seconds=60, poll_interval_seconds=0.01, max_running_jobs=1
    )
    service = make_service(session, FakeRunner(), settings)
    service._services = replace(service._services, runners={"gcpbatch": FakeRunner()})
    job = await _enqueue(session, "gcpbatch")

    await service._record_terminal_failure(
        session,
        job,
        RunHandle(
            job_id=job.job_id,
            status=RunStatus.FAILED,
            failure_stage="agent",
            failure_reason="placement_no_capacity",
            failure_retryable=True,
        ),
    )

    assert job.failure_stage == "agent"
    assert job.failure_reason == "placement_no_capacity"
    assert job.failure_retryable is True


async def test_an_unclassified_failed_handle_still_reports_missing_results(
    session, users
) -> None:
    from test_durability import FakeRunner, make_service

    from ge_worker.settings import WorkerSettings

    settings = WorkerSettings(
        lease_seconds=60, poll_interval_seconds=0.01, max_running_jobs=1
    )
    service = make_service(session, FakeRunner(), settings)
    job = await _enqueue(session, "docker")

    await service._record_terminal_failure(
        session, job, RunHandle(job_id=job.job_id, status=RunStatus.FAILED)
    )

    assert job.failure_stage == "agent"
    assert job.failure_reason == "run_result_missing"
    assert job.failure_retryable is False
