"""New-agent retries require current execution access independently of run ownership."""

from datetime import UTC, datetime
from uuid import UUID

import pytest
import sqlalchemy as sa
from run_groups_api_support import (
    _benchmark,
    _request_with_retry,
    schedule_automatic_run_group_retries,
)
from test_custom_benchmarks_api import ADMIN, OWNER, STRANGER

from ge_api.db.tables import (
    CanonicalDatasetTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    JobSubmission,
    RunGroupAttemptExecution,
    Task,
    TaskShare,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility
from ge_core.ports.runner import RunStatus


async def _shared_failure(
    client, session, *, count=1, launcher=STRANGER, automatic=False, attempts=4
):
    """Launch private slots with Edit, then retain a retryable failure."""
    dataset_id, tasks = await _benchmark(session, count=count)
    benchmark = CustomBenchmark(
        owner_id=OWNER,
        name="Retry sharing",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(benchmark)
    await session.flush()
    for ordinal, task in enumerate(tasks):
        task.contributor_id = OWNER
        task.visibility = TaskVisibility.PRIVATE
        session.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=ordinal,
                task_id=task.task_id,
                task_digest=task.digest,
            )
        )
    grant = CustomBenchmarkShare(
        benchmark_id=benchmark.benchmark_id,
        user_id=STRANGER,
        granted_by=OWNER,
        can_edit=True,
    )
    session.add(grant)
    await session.flush()
    body = _request_with_retry(
        dataset_id, tasks, key="shared-retries", max_retries=1, spend_ceiling="10"
    )
    body["run"]["n_attempts"] = attempts
    body.pop("dataset_id")
    body["custom_benchmark_id"] = str(benchmark.benchmark_id)
    response = await client.post("/run-groups", json=body, headers=as_user(launcher))
    assert response.status_code == 202, response.text
    group_id = response.json()["group_id"]
    jobs = []
    for child in response.json()["children"]:
        job = await session.get(JobSubmission, UUID(child["job_id"]))
        job.status = RunStatus.FAILED
        job.terminal_status = RunStatus.FAILED
        job.failure_stage = "agent"
        job.failure_reason = "runner_transport"
        job.failure_retryable = True
        jobs.append(job)
    await session.flush()
    if not automatic:
        await session.execute(
            sa.update(RunGroupAttemptExecution)
            .where(RunGroupAttemptExecution.group_id == UUID(group_id))
            .values(
                automatic_retry_decision="retry_count_exhausted",
                automatic_retry_evaluated_at=datetime.now(UTC),
            )
        )
    return benchmark, grant, tasks, group_id, jobs


async def _close(session, benchmark, grant, tasks, closure):
    """Remove the grant's execution authority while retaining group ownership."""
    if closure == "downgrade":
        grant.can_edit = False
    elif closure == "archive":
        benchmark.archived_at = datetime.now(UTC)
    else:
        await session.execute(
            sa.delete(CustomBenchmarkTask).where(
                CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id,
                CustomBenchmarkTask.task_id == tasks[0].task_id,
            )
        )
    await session.flush()


@pytest.mark.parametrize("closure", ["downgrade", "archive", "remove"])
@pytest.mark.parametrize("automatic", [False, True])
async def test_lost_edit_access_refuses_new_agent_retries(
    client, session, users, closure, automatic
):
    """Run ownership does not preserve private task execution authority."""
    benchmark, grant, tasks, group_id, jobs = await _shared_failure(
        client, session, automatic=automatic
    )
    await _close(session, benchmark, grant, tasks, closure)
    if automatic:
        result = await schedule_automatic_run_group_retries(
            session, now=datetime.now(UTC), limit=10
        )
        assert result.created == 0
        assert result.refused == 4
    else:
        response = await client.post(
            f"/run-groups/{group_id}/retry",
            headers=as_user(STRANGER),
            json={"idempotency_key": "denied", "max_replacements": 4},
        )
        assert response.status_code == 202, response.text
        assert response.json()["created_count"] == 0
        assert response.json()["skipped_count"] == 4
    assert await session.scalar(
        sa.select(sa.func.count()).select_from(JobSubmission)
    ) == len(jobs)


@pytest.mark.parametrize("closure", ["downgrade", "archive", "remove"])
async def test_retry_state_reports_current_execution_access(
    client, session, users, closure
):
    """The retry panel offers no new execution after its only task access is lost."""
    benchmark, grant, tasks, group_id, _ = await _shared_failure(client, session)
    await _close(session, benchmark, grant, tasks, closure)
    response = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(STRANGER)
    )
    assert response.status_code == 200, response.text
    assert response.json()["retryable_count"] == 0
    assert response.json()["retryable_estimated_usd"] == "0.00000000"
    assert response.json()["can_run_again"] is False


@pytest.mark.parametrize("launcher", [OWNER, ADMIN])
@pytest.mark.parametrize("automatic", [False, True])
async def test_task_owner_and_admin_keep_retry_authority(
    client, session, users, launcher, automatic
):
    """Grant removal preserves task owner and admin execution authority."""
    benchmark, grant, tasks, group_id, _ = await _shared_failure(
        client, session, launcher=launcher, automatic=automatic
    )
    await _close(session, benchmark, grant, tasks, "downgrade")
    state = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(launcher)
    )
    assert state.json()["can_run_again"] is True
    if automatic:
        result = await schedule_automatic_run_group_retries(
            session, now=datetime.now(UTC), limit=10
        )
        assert result.created == 4
        return
    response = await client.post(
        f"/run-groups/{group_id}/retry",
        headers=as_user(launcher),
        json={"idempotency_key": "allowed", "max_replacements": 4},
    )
    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 4


async def test_mixed_group_retries_only_still_runnable_slots(client, session, users):
    """Removing one member keeps the other task's retries and preserves skip counts."""
    benchmark, grant, tasks, group_id, _ = await _shared_failure(
        client, session, count=2
    )
    await _close(session, benchmark, grant, tasks, "remove")
    response = await client.post(
        f"/run-groups/{group_id}/retry",
        headers=as_user(STRANGER),
        json={"idempotency_key": "mixed", "max_replacements": 8},
    )
    assert response.status_code == 202, response.text
    assert response.json()["affected_count"] == 8
    assert response.json()["created_count"] == 4
    assert response.json()["skipped_count"] == 4


async def test_direct_task_share_preserves_retry_after_benchmark_downgrade(
    client, session, users
):
    """Independent task access permits execution after a benchmark downgrade."""
    benchmark, grant, tasks, group_id, _ = await _shared_failure(client, session)
    tasks[0].visibility = TaskVisibility.SHARED
    session.add(
        TaskShare(
            task_id=tasks[0].task_id, user_id=STRANGER, granted_by=OWNER, can_edit=False
        )
    )
    await _close(session, benchmark, grant, tasks, "downgrade")
    state = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(STRANGER)
    )
    assert state.json()["retryable_count"] == 4
    assert state.json()["can_run_again"] is False
    response = await client.post(
        f"/run-groups/{group_id}/retry",
        headers=as_user(STRANGER),
        json={"idempotency_key": "direct-share", "max_replacements": 4},
    )
    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 4


@pytest.mark.parametrize("automatic", [False, True])
async def test_retained_output_regrade_survives_execution_access_loss(
    client, session, users, automatic
):
    """Retained-output grading preserves its existing authorization policy."""
    benchmark, grant, tasks, group_id, jobs = await _shared_failure(
        client, session, attempts=1, automatic=automatic
    )
    jobs[0].failure_stage = "grader"
    jobs[0].failure_reason = "capacity_unavailable"
    jobs[0].retained_output_ref = "cas:sha256:" + "a" * 64 + f":{jobs[0].job_id}"
    await _close(session, benchmark, grant, tasks, "downgrade")
    if automatic:
        result = await schedule_automatic_run_group_retries(
            session, now=datetime.now(UTC), limit=10
        )
        assert result.created == 1
    else:
        state = await client.get(
            f"/run-groups/{group_id}/retry-state", headers=as_user(STRANGER)
        )
        assert state.json()["retryable_count"] == 0
        assert state.json()["regradable_count"] == 1
        response = await client.post(
            f"/run-groups/{group_id}/retry",
            headers=as_user(STRANGER),
            json={
                "idempotency_key": "retained-regrade",
                "max_replacements": 4,
                "action": "regrade",
            },
        )
        assert response.status_code == 202, response.text
        assert response.json()["created_count"] == 1


async def test_run_again_capability_uses_current_dataset_members(
    client, session, users
):
    """An all-task relaunch checks the current publication, not historical slots."""
    dataset_id, tasks = await _benchmark(session, count=1)
    body = _request_with_retry(
        dataset_id, tasks, key="dataset-source", max_retries=1, spend_ceiling="10"
    )
    body["selection"] = {"mode": "all"}
    response = await client.post("/run-groups", json=body, headers=as_user(OWNER))
    assert response.status_code == 202, response.text
    group_id = response.json()["group_id"]
    old = tasks[0]
    replacement = Task(
        org=old.org,
        name="replacement",
        version=1,
        digest="sha256:" + "b" * 64,
        archive_digest=old.archive_digest,
        contributor_id=ADMIN,
        title="Replacement",
        domain=old.domain,
        state=old.state,
        provenance=old.provenance,
        visibility=TaskVisibility.BENCHMARK,
    )
    session.add(replacement)
    await session.flush()
    await session.execute(
        sa.update(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.dataset_id == dataset_id)
        .values(task_id=replacement.task_id, task_digest=replacement.digest)
    )
    old.visibility = TaskVisibility.PRIVATE
    await session.flush()
    state = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(OWNER)
    )
    assert state.json()["can_run_again"] is True
    old.visibility = TaskVisibility.BENCHMARK
    replacement.visibility = TaskVisibility.PRIVATE
    await session.flush()
    state = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(OWNER)
    )
    assert state.json()["can_run_again"] is False
