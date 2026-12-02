"""An operator's Regrade of a run group: grade failed runs' agent output again."""

from __future__ import annotations

from uuid import UUID, uuid4

from run_groups_api_support import (
    USER,
    _benchmark,
    _request,
    _request_with_retry,
)

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    JobSubmission,
)
from ge_api.services.run_group_retries import (
    _operator_retry_request_digest,
)
from ge_api.services.run_groups import canonical_run_group_digest
from ge_api.testing import as_user
from ge_core.ports.runner import RunStatus
from ge_core.retry_policy import SystemErrorKind


async def _group(
    client,
    session,
    *,
    count: int,
    key: str,
    n_attempts: int = 1,
    archive: str = "",
    retries: int = 0,
    benchmark: bool = False,
):
    """Launch a Docker run group, over a custom benchmark of its tasks if *benchmark*,
    and return its id, tasks and jobs in order; *archive* is each task's bundle."""
    dataset_id, tasks = await _benchmark(session, count=count)
    for task in tasks:
        task.archive_digest = archive or task.archive_digest
    await session.flush()
    request = (
        _request_with_retry(
            dataset_id, tasks, key=key, max_retries=retries, spend_ceiling="10"
        )
        if retries
        else _request(dataset_id, tasks, key=key)
    )
    if benchmark:
        mine = CustomBenchmark(
            owner_id=USER,
            name=f"{key}-benchmark",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        session.add(mine)
        await session.flush()
        session.add_all(
            CustomBenchmarkTask(
                benchmark_id=mine.benchmark_id,
                ordinal=ordinal,
                task_id=task.task_id,
                task_digest=task.digest,
            )
            for ordinal, task in enumerate(tasks)
        )
        await session.flush()
        del request["dataset_id"]
        request["custom_benchmark_id"] = str(mine.benchmark_id)
        request["selection"] = {"mode": "all"}
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = n_attempts
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    jobs = []
    for child in created.json()["children"]:
        job = await session.get(JobSubmission, UUID(child["job_id"]))
        assert job is not None
        jobs.append(job)
    by_task = {job.task_id: job for job in jobs}
    return created.json()["group_id"], tasks, [by_task[task.task_id] for task in tasks]


def _fail(job: JobSubmission, *, stage: str, reason: str) -> None:
    """Mark a job failed the way the worker's terminal failure writer stores it."""
    job.status = RunStatus.FAILED
    job.terminal_status = RunStatus.FAILED
    job.failure_stage = stage
    job.failure_reason = reason
    job.failure_retryable = False


async def _regrade(client, group_id: str, key: str, action: str = "regrade"):
    """Send one operator retry with the given action."""
    return await client.post(
        f"/run-groups/{group_id}/retry",
        json={"idempotency_key": key, "max_replacements": 256, "action": action},
        headers=as_user(USER),
    )


async def _state(client, group_id: str) -> dict:
    """Read the group's retry-state."""
    response = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_a_reruns_digest_names_no_action_so_stored_keys_still_match() -> None:
    """A rerun's digest predates `action` and must not change; a regrade's differs."""
    group_id = uuid4()
    reasons = (SystemErrorKind.RATE_LIMIT,)
    rerun = _operator_retry_request_digest(
        group_id=group_id, reason_codes=reasons, max_replacements=8, regrade=False
    )
    assert rerun == canonical_run_group_digest(
        {
            "group_id": str(group_id),
            "reason_codes": [SystemErrorKind.RATE_LIMIT.value],
            "max_replacements": 8,
        }
    )
    assert rerun != _operator_retry_request_digest(
        group_id=group_id, reason_codes=reasons, max_replacements=8, regrade=True
    )
