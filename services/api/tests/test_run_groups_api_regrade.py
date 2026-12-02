"""An operator's Regrade of a run group: grade failed runs' agent output again."""

from __future__ import annotations

import tarfile
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from harbor.trial.container_state import write_record
from run_groups_api_support import (
    USER,
    _benchmark,
    _digest,
    _request,
    _request_with_retry,
    _retry_policy,
    create_run_group_attempt_replacement,
)

import ge_api.services.jobs as job_service
import ge_api.services.regrade as regrade_policy
from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    Job,
    JobGatewayRoute,
    JobProviderPhase,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptSlot,
    Task,
    Trial,
)
from ge_api.services.bundles import ingest_bundle
from ge_api.services.run_group_retries import (
    _operator_retry_request_digest,
)
from ge_api.services.run_groups import canonical_run_group_digest
from ge_api.services.task_runtime import RUNTIME_INDEX_REVISION
from ge_api.testing import as_user, local_trial_dir, ship_local_run, write_bundle
from ge_core.adapters.noop_meter import NoopCostMeter
from ge_core.config import MeterSettings
from ge_core.harbor.pin import running_harbor_commit
from ge_core.harbor.regrade_policy import HARBOR_COMMIT_KEY
from ge_core.models.market import CredentialSource
from ge_core.models.task import TaskVisibility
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












































def _regrade_step_raised(job: JobSubmission, trial: Trial, harbor_commit: str) -> None:
    """Fail a regrade job and its trial as the worker stored issue 2419's six: a step
    raised outside Harbor's grader types, so ingest named the attempt the agent's."""
    _fail(job, stage="agent", reason="agent_environment_error")
    trial.exception_type = "RegradeError"
    trial.harbor_payload = {
        HARBOR_COMMIT_KEY: harbor_commit,
        "agent_result": {"completed": True},
        "exception_info": {
            "exception_type": "RegradeError",
            "exception_message": "Fresh verification failed for regrade step(s) "
            "'security'; no trial reward was produced.",
        },
        "_ge_attempt_outcome": "failed",
        "_ge_attempt_failure": {
            "phase": "agent",
            "code": "agent_environment_error",
            "message": "step security: ValueError: network_mode='allowlist' is not "
            "supported by EnvironmentType.DOCKER environment.",
            "retryable": False,
        },
    }


async def _failed_regrades(client, session, tasks, root: Path, storage, group_id, key):
    """Press Regrade on a group's grader failures and return each queued regrade job
    with the trial it kept, both failed as issue 2419's six were."""
    pressed = await _regrade(client, group_id, key)
    assert pressed.status_code == 202, pressed.text
    by_task = {task.task_id: task for task in tasks}
    regrades = []
    for job_id in pressed.json()["replacement_job_ids"]:
        regrade = await session.get(JobSubmission, UUID(job_id))
        assert regrade is not None and regrade.retry_of_trial_id is not None
        trial = await _keep_trial(
            session, regrade, by_task[regrade.task_id], root, storage
        )
        regrades.append((regrade, trial))
    return regrades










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


















# The source cases use the same group and trial fixtures as the regrade tests above.
async def _keep_multistep_trial(
    session,
    job: JobSubmission,
    task,
    root: Path,
    storage,
    *,
    agent_result: bool = True,
    steps: tuple[str, ...] = (),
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
    for step_name in steps:
        unit = trial_dir / "steps" / step_name
        (unit / "agent").mkdir(parents=True)
        (unit / "artifacts").mkdir()
        (unit / "artifacts" / "manifest.json").write_text("[]")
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




















async def _two_regraded_slots(
    client, session, tmp_path, archive, storage, key: str, *, benchmark: bool = False
):
    """A two-slot group whose grader failures each got a regrade: its tasks, its
    first jobs, their kept trials and the regrade jobs, in task order."""
    group_id, tasks, jobs = await _group(
        client, session, count=2, key=key, archive=archive, benchmark=benchmark
    )
    roots = []
    for job, task in zip(jobs, tasks, strict=True):
        _fail(job, stage="grader", reason="grader_transport")
        roots.append(await _keep_trial(session, job, task, tmp_path, storage))
    await session.flush()
    first = await _regrade(client, group_id, f"{key}-first")
    assert first.status_code == 202 and first.json()["created_count"] == 2
    by_root = {}
    for job_id in first.json()["replacement_job_ids"]:
        job = await session.get(JobSubmission, UUID(job_id))
        by_root[job.retry_of_trial_id] = job
    return group_id, tasks, jobs, roots, [by_root[root.trial_id] for root in roots]














async def _next_version(session, task: Task, key: str) -> Task:
    """*task*'s next version over the same stored bundle, which any custom benchmark
    holding *task* now holds in its place, as its author saves a fix."""
    newer = Task(
        org=task.org,
        name=task.name,
        version=task.version + 1,
        digest=_digest(key),
        archive_digest=task.archive_digest,
        contributor_id=task.contributor_id,
        title=task.title,
        domain=task.domain,
        state=task.state,
        provenance=task.provenance,
        visibility=task.visibility,
    )
    session.add(newer)
    await session.flush()
    await session.execute(
        sa.update(CustomBenchmarkTask)
        .where(CustomBenchmarkTask.task_id == task.task_id)
        .values(task_id=newer.task_id, task_digest=newer.digest)
    )
    return newer






def _answered_zero_counter(payload: dict) -> dict:
    """*payload* as a zero-counter agent whose job's gateway answered two calls, left
    unscored by a grader timeout."""
    return {
        **payload,
        "agent_result": {
            "n_input_tokens": 0,
            "n_cache_tokens": 0,
            "n_output_tokens": 0,
        },
        "agent_execution": {"finished_at": "2026-11-21T00:00:00Z"},
        "_ge_gateway_usage": {"requests": 2, "failed_requests": 0, "scope": "job"},
        "_ge_attempt_outcome": "failed",
        "_ge_attempt_failure": {
            "phase": "verifier",
            "code": "verifier_not_scored",
            "message": "grader timed out",
            "retryable": False,
        },
    }














