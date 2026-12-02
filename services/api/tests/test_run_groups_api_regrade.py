"""An operator's Regrade of a run group: grade failed runs' agent output again."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID, uuid4

import pytest
from run_groups_api_support import (
    USER,
    _benchmark,
    _request,
    _request_with_retry,
)

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    Job,
    JobSubmission,
    Trial,
)
from ge_api.services.bundles import ingest_bundle
from ge_api.services.run_group_retries import (
    _operator_retry_request_digest,
)
from ge_api.services.run_groups import canonical_run_group_digest
from ge_api.testing import as_user, local_trial_dir, ship_local_run, write_bundle
from ge_core.models.market import CredentialSource
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus
from ge_core.retry_policy import SystemErrorKind


@pytest.fixture
async def stored_bundle(session, users, bundle_storage, tmp_path) -> str:
    """The archive digest of one really stored task bundle, for regrade eligibility."""
    contributor = Principal(user_id=USER, role=Role.CONTRIBUTOR)
    result = await ingest_bundle(
        session, bundle_storage, contributor, write_bundle(tmp_path / "bundle")
    )
    assert result.task.archive_digest is not None
    return result.task.archive_digest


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


async def _keep_trial(
    session,
    job: JobSubmission,
    task,
    root: Path,
    storage,
    *,
    agent_result: bool = True,
) -> Trial:
    """Give a failed job the trial folder and row a finished agent leaves behind,
    shipped as the worker ships it (457): a regrade reads only that tree."""
    name = f"{task.name.replace('/', '-')}__grader-failed"
    trial_dir = local_trial_dir(root / "runs", job, name)
    (trial_dir / "agent").mkdir(parents=True)
    (trial_dir / "agent" / "trajectory.json").write_text("[]")
    (trial_dir / "artifacts").mkdir()
    (trial_dir / "artifacts" / "manifest.json").write_text("[]")
    (trial_dir / "config.json").write_text("{}")
    (trial_dir / "result.json").write_text("{}")
    await ship_local_run(session, job, storage)
    session.add(Job(job_id=job.job_id, harbor_payload={}, n_total_trials=1))
    trial = Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        trial_name=name,
        task_id=task.task_id,
        task_name=task.name,
        task_digest=task.digest,
        agent_name="nop",
        submitted_by=USER,
        credential_source=CredentialSource.UNKNOWN,
        exception_type="GraderTransportError",
        harbor_payload={"agent_result": {"completed": True}} if agent_result else {},
    )
    session.add(trial)
    return trial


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
