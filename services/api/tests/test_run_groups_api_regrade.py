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
    schedule_automatic_run_group_retries,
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
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    Task,
    Trial,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services.bundles import ingest_bundle
from ge_api.services.run_group_retries import (
    _operator_retry_request_digest,
    automatic_retry_due,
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


@pytest.mark.parametrize("replacement", [False, True])
@pytest.mark.parametrize("code", ["agent_environment_error", "agent_no_model_calls"])
async def test_regrade_refuses_a_source_whose_agent_failed(
    client, session, users, tmp_path, stored_bundle, bundle_storage, replacement, code
) -> None:
    """A failed source agent is not offered even when it recorded an output."""
    group_id, tasks, jobs = await _group(
        client,
        session,
        count=2,
        key=f"failed-source-{replacement}-{code}",
        archive=stored_bundle,
    )
    roots = []
    for job, task in zip(jobs, tasks, strict=True):
        _fail(job, stage="grader", reason="grader_transport")
        roots.append(await _keep_trial(session, job, task, tmp_path, bundle_storage))
    await session.flush()
    if replacement:
        first = await _regrade(client, group_id, f"failed-source-first-{code}")
        assert first.status_code == 202 and first.json()["created_count"] == 2
        for job_id in first.json()["replacement_job_ids"]:
            job = await session.get(JobSubmission, UUID(job_id))
            _fail(job, stage="agent", reason="agent_environment_error")
    roots[0].harbor_payload = {
        "agent_result": {"completed": True},
        "_ge_attempt_outcome": "failed",
        "_ge_attempt_failure": {
            "phase": "agent",
            "code": code,
            "message": "source agent failed",
            "retryable": code == "agent_no_model_calls",
        },
    }
    await session.flush()
    state = await _state(client, group_id)
    assert state["regradable_count"] == 1
    # The withheld run is named beside the offered one, as the press skips it (#2436).
    withheld = {"source agent failed; rerun the agent": 1}
    assert state["regrade_skipped_details"] == withheld
    response = await _regrade(
        client, group_id, f"failed-source-again-{replacement}-{code}"
    )
    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 1, response.text
    assert response.json()["skipped_details"] == withheld
    queued = await session.get(
        JobSubmission, UUID(response.json()["replacement_job_ids"][0])
    )
    assert queued.retry_of_trial_id == roots[1].trial_id
    detail = await client.get(f"/trials/{roots[0].trial_id}", headers=as_user(USER))
    assert detail.status_code == 200, detail.text
    assert "agent" in detail.json()["grading_retry_reason"].lower()
    direct = await client.post(
        f"/trials/{roots[0].trial_id}/retry-grading", headers=as_user(USER)
    )
    assert direct.status_code == 409, direct.text
    assert "agent" in direct.text.lower()


async def test_regrade_grades_the_retained_trials_and_leaves_other_failures(
    client, session, users, tmp_path, stored_bundle, bundle_storage
) -> None:
    """Two runs failed at grading and kept their trial, one never launched: Regrade
    offers two, queues a grading-only job as each slot's next run, skips the rest."""
    group_id, tasks, jobs = await _group(
        client, session, count=3, key="regrade-two", archive=stored_bundle
    )
    trials = []
    for job, task in zip(jobs[:2], tasks[:2], strict=True):
        _fail(job, stage="grader", reason="grader_transport")
        trials.append(await _keep_trial(session, job, task, tmp_path, bundle_storage))
    _fail(jobs[2], stage="agent", reason="environment_image_unavailable")
    await session.flush()

    state = await _state(client, group_id)
    assert (state["retryable_count"], state["regradable_count"]) == (3, 2)

    response = await _regrade(client, group_id, "regrade-two-1")

    assert response.status_code == 202, response.text
    assert response.json()["affected_count"] == 2
    assert response.json()["created_count"] == 2, response.text
    regrades = [
        await session.get(JobSubmission, UUID(job_id))
        for job_id in response.json()["replacement_job_ids"]
    ]
    assert {job.retry_of_trial_id for job in regrades} == {t.trial_id for t in trials}
    for job in regrades:
        assert job.harbor_job_config["source_jobs"] == [
            {"action": "regrade", "type": "local", "path": None}
        ]
    current = set(
        await session.scalars(sa.select(RunGroupAttemptCurrentExecution.job_id))
    )
    assert current == {job.job_id for job in regrades} | {jobs[2].job_id}
    after = await _state(client, group_id)
    assert (after["retryable_count"], after["regradable_count"]) == (1, 0)


async def test_regrade_is_not_offered_for_a_cancelled_group_and_leaves_it_cancelled(
    client, session, users, tmp_path, stored_bundle, bundle_storage
) -> None:
    """Only Retry cancelled group reopens a cancelled group: Regrade offers none of its
    grader failures, and a regrade request creates nothing and keeps the cancel."""
    group_id, tasks, jobs = await _group(
        client, session, count=1, key="regrade-cancelled", archive=stored_bundle
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    await session.flush()
    cancelled = await client.post(
        f"/run-groups/{group_id}/cancel", headers=as_user(USER)
    )
    assert cancelled.status_code == 202, cancelled.text

    state = await _state(client, group_id)
    response = await _regrade(client, group_id, "regrade-cancelled-1")

    assert state["regradable_count"] == 0
    assert state["regrade_skipped_details"] == {}
    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 0
    group = await session.get(RunGroup, UUID(group_id))
    assert group is not None
    await session.refresh(group)
    assert group.cancel_requested_at is not None


async def test_an_admin_regrades_another_users_group_for_its_owner(
    client, session, users, tmp_path, stored_bundle, bundle_storage
) -> None:
    """An admin may retry a group someone else launched; a Regrade then acts for the
    run's owner, as a rerun does, and the regrade job belongs to that owner."""
    group_id, tasks, jobs = await _group(
        client, session, count=1, key="regrade-admin", archive=stored_bundle
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    await session.flush()

    response = await client.post(
        f"/run-groups/{group_id}/retry",
        json={"idempotency_key": "admin-1", "max_replacements": 8, "action": "regrade"},
        headers=as_user("dev-admin"),
    )

    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 1, response.text
    regrade = await session.get(
        JobSubmission, UUID(response.json()["replacement_job_ids"][0])
    )
    assert regrade.submitted_by == USER


@pytest.mark.parametrize("presser", ["dev-admin", USER])
async def test_a_regrade_waits_on_the_image_publish_whoever_presses_it(
    client, session, users, tmp_path, stored_bundle, bundle_storage, presser
) -> None:
    """Review, PR 1298: this job launched without its image; the worker starts the
    publish, so the hold needs no admin behind it."""
    group_id, tasks, jobs = await _group(
        client, session, count=1, key="regrade-publish", archive=stored_bundle
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    tasks[0].runtime_image_references = ["never-published:1"]
    tasks[0].runtime_index_revision = RUNTIME_INDEX_REVISION
    await session.flush()

    response = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "regrade-publish-1",
            "max_replacements": 8,
            "action": "regrade",
        },
        headers=as_user(presser),
    )

    assert response.status_code == 202, response.text
    job_id = response.json()["replacement_job_ids"][0]
    replacement = await session.get(JobSubmission, UUID(job_id))
    assert replacement is not None
    assert replacement.wait_reason == "image_publish"


async def test_regrade_of_a_run_that_kept_only_its_output_ref_builds_the_cas_regrade(
    client, session, users
) -> None:
    """A Batch grader that crashed keeps no trial, only the agent phase's output ref;
    Regrade grades that output and runs no agent."""
    group_id, _tasks, jobs = await _group(client, session, count=1, key="regrade-cas")
    _fail(jobs[0], stage="grader", reason="batch_job_failed")
    jobs[0].retained_output_ref = "cas:sha256:" + "a" * 64 + f":{jobs[0].job_id}"
    await session.flush()

    assert (await _state(client, group_id))["regradable_count"] == 1
    response = await _regrade(client, group_id, "regrade-cas-1")

    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 1, response.text
    regrade = await session.get(
        JobSubmission, UUID(response.json()["replacement_job_ids"][0])
    )
    assert "agents" not in regrade.harbor_job_config
    assert regrade.harbor_job_config["source_jobs"] == [
        {"action": "regrade", "type": "cas", "path": jobs[0].retained_output_ref}
    ]
    assert regrade.source_agent_job_id == jobs[0].job_id


async def test_regrade_is_not_offered_for_a_job_graded_in_place(
    client, session, users
) -> None:
    """Review (Gitar, PR 840): an in-place job that kept no trial has no recorded run
    to grade (its output ref is the in-place agent tree), so only Retry is offered."""
    group_id, _tasks, jobs = await _group(
        client, session, count=1, key="regrade-in-place"
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    jobs[0].sandbox_graded_in_place = True
    jobs[0].retained_output_ref = "cas:sha256:" + "a" * 64 + f":{jobs[0].job_id}"
    await session.flush()

    state = await _state(client, group_id)
    assert (state["retryable_count"], state["regradable_count"]) == (1, 0)


async def test_a_job_graded_in_place_regrades_through_its_trial(
    client, session, users, tmp_path, stored_bundle, bundle_storage
) -> None:
    """Codex review, PR 978: an in-place job that kept its trial is offered Regrade,
    which grades that trial by Harbor's own rule (a grader job, no agent)."""
    group_id, tasks, jobs = await _group(
        client, session, count=1, key="regrade-in-place-trial", archive=stored_bundle
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    jobs[0].sandbox_graded_in_place = True
    trial = await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    await session.flush()

    state = await _state(client, group_id)
    assert (state["retryable_count"], state["regradable_count"]) == (1, 1)
    response = await _regrade(client, group_id, "regrade-in-place-trial-1")

    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 1, response.text
    regrade = await session.get(
        JobSubmission, UUID(response.json()["replacement_job_ids"][0])
    )
    assert regrade.retry_of_trial_id == trial.trial_id
    assert not regrade.sandbox_graded_in_place


async def test_a_refused_trial_does_not_block_the_next_regrade_slot(
    client, session, users, tmp_path, stored_bundle, bundle_storage
) -> None:
    """A Harbor refusal spends no replacement slot, so the next retained trial
    is graded. The Batch read budget does not apply to a trial."""
    group_id, tasks, jobs = await _group(
        client,
        session,
        count=2,
        key="regrade-refusal-budget",
        archive=stored_bundle,
    )
    pairs = {job.task_id: (job, task) for job, task in zip(jobs, tasks, strict=True)}
    trials = {}
    for task_id, (job, task) in pairs.items():
        _fail(job, stage="grader", reason="grader_transport")
        trials[task_id] = await _keep_trial(
            session, job, task, tmp_path, bundle_storage
        )
    first_id, later_id = min(pairs), max(pairs)
    refused = trials[first_id]
    refused.exception_type = "RegradeError"
    refused.harbor_payload = {
        HARBOR_COMMIT_KEY: running_harbor_commit(),
        "agent_result": {"completed": True},
        "exception_info": {
            "exception_type": "RegradeError",
            "exception_message": (
                f"Task '{pairs[first_id][1].name}' cannot regrade source trial "
                f"'{refused.trial_name}': /logs/agent/trajectory.json: collection "
                "failed in the source trial; the record does not contain it"
            ),
        },
    }
    await session.flush()

    response = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "regrade-refusal-budget-1",
            "max_replacements": 1,
            "action": "regrade",
        },
        headers=as_user(USER),
    )

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["created_count"] == 1, body
    assert "replacement_limit" not in body["skipped_reasons"]
    replacement = await session.get(JobSubmission, UUID(body["replacement_job_ids"][0]))
    assert replacement.retry_of_trial_id == trials[later_id].trial_id


@pytest.mark.parametrize("in_place", [True, False])
async def test_a_trial_harbor_already_refused_is_not_offered_regrade(
    client, session, users, tmp_path, stored_bundle, bundle_storage, in_place
) -> None:
    """A trial whose record holds Harbor's RegradeError for its own version can only be
    refused again: the panel counts none on any lane, and a press skips it as Harbor."""
    key = f"regrade-refused-{'in-place' if in_place else 'batch'}"
    group_id, tasks, jobs = await _group(
        client, session, count=1, key=key, archive=stored_bundle
    )
    _fail(jobs[0], stage="grader", reason="source_evidence_invalid")
    jobs[0].sandbox_graded_in_place = in_place
    trial = await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    trial.exception_type = "RegradeError"
    missing = ", ".join(f"/logs/agent/sessions/turn-{n:02}.jsonl" for n in range(8))
    trial.harbor_payload = {
        HARBOR_COMMIT_KEY: running_harbor_commit(),
        "agent_result": {"completed": True},
        "exception_info": {
            "exception_type": "RegradeError",
            "exception_message": (
                f"Task '{tasks[0].name}' cannot regrade source trial "
                f"'{trial.trial_name}': {missing}: collection "
                "failed in the source trial; the record does not contain it"
            ),
        },
    }
    await session.flush()

    state = await _state(client, group_id)
    assert (state["retryable_count"], state["regradable_count"]) == (1, 0)
    response = await _regrade(client, group_id, f"{key}-1")

    assert response.status_code == 202, response.text
    body = response.json()
    assert (body["created_count"], body["skipped_count"]) == (0, 1), body
    assert any("Harbor already refused" in text for text in body["skipped_details"])
    # The panel names it in the press's words, whole however long (#2436).
    assert state["regrade_skipped_details"] == body["skipped_details"]
    assert missing in next(iter(body["skipped_details"]))


@pytest.mark.parametrize("recorded_by", ["d74ee938" + "0" * 32, None])
async def test_a_refusal_an_older_harbor_recorded_is_offered_regrade_again(
    client, session, users, tmp_path, stored_bundle, bundle_storage, recorded_by
) -> None:
    """d318e93d (2026-10-28): d74ee938 refused model.patch, which 8b4b2d46 accepts; a
    refusal by another Harbor, or one ingested before stamps, is offered again."""
    key = f"regrade-older-harbor-{'stamped' if recorded_by else 'unstamped'}"
    group_id, tasks, jobs = await _group(
        client, session, count=1, key=key, archive=stored_bundle
    )
    _fail(jobs[0], stage="grader", reason="source_evidence_invalid")
    trial = await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    trial.exception_type = "RegradeError"
    trial.harbor_payload = {
        "agent_result": {"completed": True},
        "exception_info": {
            "exception_type": "RegradeError",
            "exception_message": (
                f"Task '{tasks[0].name}' cannot regrade source trial "
                f"'{trial.trial_name}': /logs/artifacts/model.patch: skipped in the "
                "source trial (host-path collision); the recorded bytes belong to a "
                "different artifact"
            ),
        },
    }
    if recorded_by is not None:
        trial.harbor_payload[HARBOR_COMMIT_KEY] = recorded_by
    await session.flush()

    state = await _state(client, group_id)
    assert (state["retryable_count"], state["regradable_count"]) == (1, 1)
    response = await _regrade(client, group_id, f"{key}-1")

    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 1, response.text


async def test_a_regrade_harbor_refused_binds_the_record_it_graded(
    client, session, users, tmp_path, stored_bundle, bundle_storage
) -> None:
    """A worker-local regrade Harbor refused records the verdict on its own trial, not
    the run's; the record is the run's, so the page and the panel refuse its version."""
    group_id, tasks, jobs = await _group(
        client, session, count=1, key="regrade-lineage", archive=stored_bundle
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    trial = await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    await session.flush()
    first = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user(USER)
    )
    assert first.status_code == 202, first.text
    regrade = await session.get(JobSubmission, UUID(first.json()["job_id"]))
    assert regrade is not None and regrade.retry_of_trial_id == trial.trial_id
    _fail(regrade, stage="grader", reason="source_evidence_invalid")
    refused = await _keep_trial(session, regrade, tasks[0], tmp_path, bundle_storage)
    refused.exception_type = "RegradeError"
    refused.harbor_payload = {
        HARBOR_COMMIT_KEY: running_harbor_commit(),
        "agent_result": {"completed": True},
        "exception_info": {
            "exception_type": "RegradeError",
            "exception_message": (
                f"Task '{tasks[0].name}' cannot regrade source trial "
                f"'{trial.trial_name}': /logs/agent/trajectory.json: collection "
                "failed in the source trial; the record does not contain it"
            ),
        },
    }
    await session.flush()

    again = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user(USER)
    )

    assert again.status_code == 409, again.text
    assert "Harbor already refused" in again.text
    state = await _state(client, group_id)
    pressed = await _regrade(client, group_id, "regrade-lineage-press")
    assert state["regradable_count"] == 0
    assert pressed.status_code == 202 and pressed.json()["created_count"] == 0
    assert state["regrade_skipped_details"] == pressed.json()["skipped_details"]
    [reason] = state["regrade_skipped_details"]
    assert "Harbor already refused this record: " in reason


async def test_a_legacy_in_place_shared_trial_is_offered_regrade(
    client, session, users, tmp_path, bundle_storage
) -> None:
    """A legacy in-place trial whose shared steps kept no container record is
    offered Regrade since 2026-10-18: Harbor keeps those steps' recorded verdicts."""
    root = write_bundle(tmp_path / "shared-bundle")
    (root / "task.toml").write_text(
        (root / "task.toml").read_text()
        + '\n[[steps]]\nname = "security"\n[steps.verifier]\n'
        'environment_mode = "shared"\n'
    )
    contributor = Principal(user_id=USER, role=Role.CONTRIBUTOR)
    stored = (await ingest_bundle(session, bundle_storage, contributor, root)).task
    group_id, tasks, jobs = await _group(
        client,
        session,
        count=1,
        key="regrade-in-place-legacy",
        archive=stored.archive_digest or "",
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    jobs[0].sandbox_graded_in_place = True
    trial = await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    trial.harbor_payload = {
        "agent_result": None,
        "step_results": [{"step_name": "security", "agent_result": {}}],
    }
    # A Harbor retry inside the job leaves a second trial; the slot still counts once.
    session.add(
        Trial(
            trial_id=uuid4(),
            job_id=trial.job_id,
            trial_name=f"{trial.trial_name}-retry",
            task_id=trial.task_id,
            task_name=trial.task_name,
            task_digest=trial.task_digest,
            agent_name=trial.agent_name,
            submitted_by=trial.submitted_by,
            credential_source=trial.credential_source,
            harbor_payload=trial.harbor_payload,
        )
    )
    await session.flush()

    state = await _state(client, group_id)
    assert (state["retryable_count"], state["regradable_count"]) == (1, 1)


async def test_an_in_place_shared_trial_with_its_record_is_offered_regrade(
    client, session, users, tmp_path, bundle_storage
) -> None:
    """A shared-step trial that kept its container record is offered Regrade by the
    panel and queued as a grading job, as Harbor's rule allows."""
    root = write_bundle(tmp_path / "shared-bundle")
    (root / "task.toml").write_text(
        (root / "task.toml").read_text()
        + '\n[[steps]]\nname = "security"\n[steps.verifier]\n'
        'environment_mode = "shared"\n'
    )
    contributor = Principal(user_id=USER, role=Role.CONTRIBUTOR)
    stored = (await ingest_bundle(session, bundle_storage, contributor, root)).task
    group_id, tasks, jobs = await _group(
        client,
        session,
        count=1,
        key="regrade-in-place-recorded",
        archive=stored.archive_digest or "",
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    jobs[0].sandbox_graded_in_place = True
    trial = await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    trial_dir = Path(jobs[0].output_dir) / trial.trial_name
    step = trial_dir / "steps" / "security"
    step.mkdir(parents=True)
    (trial_dir / "agent").rename(step / "agent")
    (trial_dir / "artifacts").rename(step / "artifacts")
    answer = tmp_path / "answer.txt"
    answer.write_text("42\n")
    archive = tmp_path / "changed.tar"
    with tarfile.open(archive, "w") as tar:
        tar.add(answer, arcname="app/answer.txt")
    write_record(archive, step / "state", [], time=1760550000)
    await ship_local_run(session, jobs[0], bundle_storage)
    trial.harbor_payload = {
        "agent_result": None,
        "step_results": [
            {
                "step_name": "security",
                "agent_result": {},
                "container_state": {"path": "steps/security/state", "entries": 1},
            }
        ],
    }
    await session.flush()

    state = await _state(client, group_id)
    assert (state["retryable_count"], state["regradable_count"]) == (1, 1)
    response = await _regrade(client, group_id, "regrade-in-place-recorded-1")

    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 1, response.text
    regrade = await session.get(
        JobSubmission, UUID(response.json()["replacement_job_ids"][0])
    )
    assert regrade.retry_of_trial_id == trial.trial_id


async def test_retry_state_reads_each_task_bundle_once(
    client, session, users, tmp_path, bundle_storage, monkeypatch
) -> None:
    """Review, PR 978: the panel polls retry-state, so in-place slots sharing a
    bundle read its task.toml once, not once per slot."""
    from ge_api.services import regrade

    root = write_bundle(tmp_path / "shared-bundle")
    (root / "task.toml").write_text(
        (root / "task.toml").read_text()
        + '\n[[steps]]\nname = "security"\n[steps.verifier]\n'
        'environment_mode = "shared"\n'
    )
    contributor = Principal(user_id=USER, role=Role.CONTRIBUTOR)
    stored = (await ingest_bundle(session, bundle_storage, contributor, root)).task
    group_id, tasks, jobs = await _group(
        client,
        session,
        count=2,
        key="regrade-in-place-reads",
        archive=stored.archive_digest or "",
    )
    for job, task in zip(jobs, tasks, strict=True):
        _fail(job, stage="grader", reason="grader_transport")
        job.sandbox_graded_in_place = True
        trial = await _keep_trial(session, job, task, tmp_path, bundle_storage)
        trial.harbor_payload = {
            "agent_result": None,
            "step_results": [{"step_name": "security", "agent_result": {}}],
        }
    await session.flush()
    reads: list[str] = []
    real = regrade.read_bundle_files

    async def counted(storage, digest, names):
        reads.append(digest)
        return await real(storage, digest, names)

    monkeypatch.setattr(regrade, "read_bundle_files", counted)

    state = await _state(client, group_id)

    assert (state["retryable_count"], state["regradable_count"]) == (2, 2)
    assert reads == [stored.archive_digest]


async def test_retry_state_keeps_offering_a_slot_whose_bundle_is_unreadable(
    client, session, users, tmp_path, bundle_storage
) -> None:
    """An unreadable bundle is an outage, not a refusal: the poll still answers and
    still offers the slot, and the press then names the read failure."""
    group_id, tasks, jobs = await _group(
        client,
        session,
        count=1,
        key="regrade-in-place-unreadable",
        archive="sha256:" + "e" * 64,
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    jobs[0].sandbox_graded_in_place = True
    await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    await session.flush()

    state = await _state(client, group_id)
    assert (state["retryable_count"], state["regradable_count"]) == (1, 1)
    response = await _regrade(client, group_id, "regrade-in-place-unreadable-1")

    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 0, response.text
    assert "eligibility is unavailable" in response.text


async def test_regrade_is_not_offered_for_a_job_that_ran_two_trials(
    client, session, users, tmp_path, bundle_storage
) -> None:
    """A regrade of a two-trial job would grade both trials, so it is not offered;
    Retry failed still offers both slots."""
    group_id, tasks, jobs = await _group(
        client, session, count=1, key="regrade-two-slots", n_attempts=2
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    await session.flush()

    state = await _state(client, group_id)
    assert (state["retryable_count"], state["regradable_count"]) == (2, 0)
    response = await _regrade(client, group_id, "regrade-two-slots-1")
    assert response.status_code == 202, response.text
    assert response.json()["affected_count"] == 0


async def test_regrade_is_not_offered_when_no_agent_output_is_left(
    client, session, users
) -> None:
    """A grading failure with no trial and no output ref has nothing to grade again;
    Retry failed still offers it."""
    group_id, _tasks, jobs = await _group(
        client, session, count=1, key="regrade-no-output"
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    await session.flush()

    state = await _state(client, group_id)
    assert (state["retryable_count"], state["regradable_count"]) == (1, 0)


async def test_regrade_reports_the_task_pages_refusal_in_its_own_words(
    client, session, users, tmp_path, bundle_storage
) -> None:
    """A trial with no agent result is refused by the task page's regrade; the group
    Regrade skips that run and returns the same sentence."""
    group_id, tasks, jobs = await _group(
        client, session, count=1, key="regrade-refused"
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    await _keep_trial(
        session, jobs[0], tasks[0], tmp_path, bundle_storage, agent_result=False
    )
    await session.flush()

    response = await _regrade(client, group_id, "regrade-refused-1")

    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 0
    assert response.json()["skipped_details"] == {
        "retained trial has no successful agent result": 1
    }
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 1
    )


async def test_one_key_cannot_stand_for_a_rerun_and_a_regrade(
    client, session, users, tmp_path, bundle_storage
) -> None:
    """A key first sent as a rerun and then as a regrade is another intent, and a
    regrade under a new key finds no failed run left once the rerun replaced it."""
    group_id, tasks, jobs = await _group(client, session, count=1, key="regrade-key")
    _fail(jobs[0], stage="grader", reason="grader_transport")
    await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    await session.flush()

    rerun = await _regrade(client, group_id, "one-key", action="rerun")
    same_key = await _regrade(client, group_id, "one-key")
    other_key = await _regrade(client, group_id, "another-key")

    assert rerun.status_code == 202, rerun.text
    assert rerun.json()["created_count"] == 1
    assert same_key.status_code == 409, same_key.text
    assert "another retry intent" in same_key.json()["detail"]
    assert other_key.status_code == 409, other_key.text
    assert "retry reason codes" in other_key.json()["detail"]


async def test_retry_after_a_failed_local_regrade_reruns_the_agent_run(
    client, session, users, tmp_path, stored_bundle, bundle_storage
) -> None:
    """A Docker regrade job keeps its agents and names a trial; when it fails, Retry
    failed clones the run that executed the agent, not the regrade job."""
    group_id, tasks, jobs = await _group(
        client, session, count=1, key="regrade-then-retry", archive=stored_bundle
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    await session.flush()
    regraded = await _regrade(client, group_id, "regrade-then-retry-1")
    regrade = await session.get(
        JobSubmission, UUID(regraded.json()["replacement_job_ids"][0])
    )
    _fail(regrade, stage="grader", reason="grader_transport")
    await session.flush()

    rerun = await _regrade(client, group_id, "regrade-then-retry-2", action="rerun")

    assert rerun.status_code == 202, rerun.text
    assert rerun.json()["created_count"] == 1, rerun.text
    replacement = await session.get(
        JobSubmission, UUID(rerun.json()["replacement_job_ids"][0])
    )
    assert replacement.retry_of_trial_id is None
    assert replacement.harbor_job_config["agents"]
    assert not replacement.harbor_job_config.get("source_jobs")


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


@pytest.mark.parametrize("refused_by_running_harbor", [False, True])
async def test_a_regrade_stamped_as_an_agent_failure_is_offered_regrade(
    client,
    session,
    users,
    tmp_path,
    stored_bundle,
    bundle_storage,
    refused_by_running_harbor,
) -> None:
    """Issue 2419: six regrades failed at a step under an older Harbor and were stamped
    the agent's; a grading-only job ran no agent, so all six regrade again."""
    key = f"regrade-agent-stamped-{refused_by_running_harbor}"
    group_id, tasks, jobs = await _group(
        client, session, count=6, key=key, archive=stored_bundle
    )
    trials = []
    for job, task in zip(jobs, tasks, strict=True):
        _fail(job, stage="grader", reason="grader_transport")
        trials.append(await _keep_trial(session, job, task, tmp_path, bundle_storage))
    await session.flush()
    regrades = await _failed_regrades(
        client, session, tasks, tmp_path, bundle_storage, group_id, f"{key}-1"
    )
    stamp = (
        running_harbor_commit() if refused_by_running_harbor else "d74ee938" + "0" * 32
    )
    for regrade, trial in regrades:
        _regrade_step_raised(regrade, trial, stamp)
    await session.flush()

    state = await _state(client, group_id)
    offered = 0 if refused_by_running_harbor else 6
    assert (state["retryable_count"], state["regradable_count"]) == (6, offered)
    if refused_by_running_harbor:
        return
    response = await _regrade(client, group_id, f"{key}-2")

    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 6, response.text
    again = [
        await session.get(JobSubmission, UUID(job_id))
        for job_id in response.json()["replacement_job_ids"]
    ]
    assert {job.retry_of_trial_id for job in again} == {t.trial_id for t in trials}


async def test_an_agent_rerun_stamped_as_an_agent_failure_is_not_offered_regrade(
    client, session, users, tmp_path, stored_bundle, bundle_storage
) -> None:
    """Only a regrade job names the trial it grades: Retry after a failed regrade reruns
    the agent, and that run failing at the agent stage is retried, never regraded."""
    group_id, tasks, jobs = await _group(
        client, session, count=1, key="rerun-agent-stamped", archive=stored_bundle
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    await session.flush()
    [(regrade, trial)] = await _failed_regrades(
        client, session, tasks, tmp_path, bundle_storage, group_id, "rerun-agent-1"
    )
    _regrade_step_raised(regrade, trial, "d74ee938" + "0" * 32)
    await session.flush()
    rerun = await _regrade(client, group_id, "rerun-agent-2", action="rerun")
    assert rerun.status_code == 202, rerun.text
    replacement = await session.get(
        JobSubmission, UUID(rerun.json()["replacement_job_ids"][0])
    )
    assert replacement is not None and replacement.retry_of_trial_id is None
    _fail(replacement, stage="agent", reason="agent_environment_error")
    await _keep_trial(session, replacement, tasks[0], tmp_path, bundle_storage)
    await session.flush()

    state = await _state(client, group_id)

    assert (state["retryable_count"], state["regradable_count"]) == (1, 0)


@pytest.mark.parametrize("stage", ["grader", "agent"])
async def test_a_failed_task_page_regrade_is_never_retried_as_an_agent_run(
    client, session, users, tmp_path, stored_bundle, bundle_storage, stage
) -> None:
    """A regrade job has no agent run of its own: single-job Retry refuses it at the
    grader stage the worker now stamps, and at the agent stage older rows carry."""
    group_id, tasks, jobs = await _group(
        client, session, count=1, key=f"page-regrade-{stage}", archive=stored_bundle
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    trial = await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    await session.flush()
    queued = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user(USER)
    )
    assert queued.status_code == 202, queued.text
    regrade = await session.get(JobSubmission, UUID(queued.json()["job_id"]))
    assert regrade is not None
    _fail(regrade, stage=stage, reason="agent_environment_error")
    regrade.failure_retryable = True
    await session.flush()

    response = await client.post(
        f"/jobs/{regrade.job_id}/retry-agent", headers=as_user(USER)
    )

    assert response.status_code == 409, response.text
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.retry_of_job_id == regrade.job_id)
        )
        == 0
    )


async def test_a_resent_regrade_key_replays_and_queues_nothing_more(
    client, session, users, tmp_path, stored_bundle, bundle_storage
) -> None:
    """The same regrade request sent twice is one regrade: the second is a replay."""
    group_id, tasks, jobs = await _group(
        client, session, count=1, key="regrade-replay", archive=stored_bundle
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    await session.flush()

    first = await _regrade(client, group_id, "regrade-replay-1")
    second = await _regrade(client, group_id, "regrade-replay-1")

    assert first.json()["created_count"] == 1, first.text
    assert second.status_code == 202, second.text
    assert second.json()["replayed"] is True
    assert second.json()["replacement_job_ids"] == first.json()["replacement_job_ids"]
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 2
    )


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


@pytest.mark.parametrize("in_place", [False, True])
async def test_an_admins_regrade_keeps_the_owners_task_visibility(
    client, session, users, tmp_path, stored_bundle, bundle_storage, in_place
) -> None:
    """The regrade is the owner's, so a task the owner can no longer see is refused
    as the task page would refuse it, even when an admin presses the button."""
    group_id, tasks, jobs = await _group(
        client,
        session,
        count=1,
        key=f"regrade-hidden-{in_place}",
        archive=stored_bundle,
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    jobs[0].sandbox_graded_in_place = in_place
    trial = await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    # The record names a step its task.toml lacks, so that file's refusal would show it.
    trial.harbor_payload = {
        "step_results": [{"step_name": "solve", "agent_result": {"completed": True}}]
    }
    tasks[0].visibility = TaskVisibility.PRIVATE
    await session.flush()
    hidden = {f"no task {tasks[0].task_id}": 1}
    # Read as the owner and as an admin, the panel names no task.toml detail.
    for viewer in (USER, "dev-admin"):
        read = await client.get(
            f"/run-groups/{group_id}/retry-state", headers=as_user(viewer)
        )
        assert read.status_code == 200, read.text
        state = read.json()
        assert (state["regradable_count"], state["regrade_skipped_details"]) == (
            0,
            hidden,
        )

    response = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "hidden-1",
            "max_replacements": 8,
            "action": "regrade",
        },
        headers=as_user("dev-admin"),
    )

    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 0, response.text
    assert response.json()["skipped_details"] == hidden


async def test_regrade_does_not_take_over_a_task_page_regrade_of_the_same_trial(
    client, session, users, tmp_path, stored_bundle, bundle_storage
) -> None:
    """A regrade already queued from the task page stays outside the group: the slot
    keeps its failed run, but neither Retry failed nor Regrade offers it meanwhile."""
    group_id, tasks, jobs = await _group(
        client, session, count=1, key="regrade-taken", archive=stored_bundle
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    trial = await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    await session.flush()
    standalone = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user(USER)
    )
    assert standalone.status_code == 202, standalone.text
    queued = await session.get(JobSubmission, UUID(standalone.json()["job_id"]))
    session.expunge(queued)
    loaded: list[UUID] = []

    def record(job: JobSubmission, _context: object) -> None:
        """Note each job the panel builds from a row."""
        loaded.append(job.job_id)

    # The panel reads only the regrade's root, never the job and its relations.
    sa.event.listen(JobSubmission, "load", record)
    try:
        state = await _state(client, group_id)
    finally:
        sa.event.remove(JobSubmission, "load", record)
    assert queued.job_id not in loaded
    response = await _regrade(client, group_id, "regrade-taken-1")

    # The task page's regrade settles the slot, so the group has no failure to retry.
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "retry reason codes must be nonempty and unique"
    counts = ("retryable_count", "regradable_count", "unavailable_count")
    assert [state[name] for name in counts] == [0, 0, 0]
    assert state["regrade_skipped_details"] == {}
    current = list(
        await session.scalars(sa.select(RunGroupAttemptCurrentExecution.job_id))
    )
    assert current == [jobs[0].job_id]


async def test_regrade_is_not_offered_for_a_batch_run_on_a_gateway_route(
    client, session, users
) -> None:
    """A grading-only job cannot yet clone a gateway route, so a Batch run that kept
    only its output ref and ran through one is not offered; Retry failed takes it."""
    group_id, _tasks, jobs = await _group(client, session, count=1, key="regrade-gw")
    _fail(jobs[0], stage="grader", reason="batch_job_failed")
    jobs[0].retained_output_ref = "cas:sha256:" + "a" * 64 + f":{jobs[0].job_id}"
    jobs[0].gateway_route = JobGatewayRoute(
        gateway_id="gw",
        key_alias=f"ge-job-{jobs[0].job_id}",
        model="openrouter/openai/gpt-4.1",
        secret_ref="file://secrets/regrade-gw-route",
    )
    await session.flush()

    state = await _state(client, group_id)
    assert (state["retryable_count"], state["regradable_count"]) == (1, 0)
    response = await _regrade(client, group_id, "regrade-gw-1")
    assert response.status_code == 202, response.text
    assert (response.json()["affected_count"], response.json()["skipped_count"]) == (
        0,
        0,
    )


async def test_regrade_is_not_offered_for_the_last_slot_of_a_job_that_ran_two_trials(
    client, session, users, tmp_path, bundle_storage
) -> None:
    """One slot of a two-trial job was replaced on its own; the job now backs one
    current slot but still holds two trials, so it stays unregradable."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request_with_retry(
        dataset_id, tasks, key="regrade-last-slot", max_retries=1, spend_ceiling="5.00"
    )
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 2
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = created.json()["group_id"]
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    _fail(source, stage="agent", reason="runner_transport")
    source.failure_retryable = True
    await _keep_trial(session, source, tasks[0], tmp_path, bundle_storage)
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot)
        .where(RunGroupAttemptSlot.group_id == UUID(group_id))
        .order_by(RunGroupAttemptSlot.sample_ordinal)
        .limit(1)
    )
    await session.flush()
    await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        idempotency_key="regrade-last-slot-one",
        policy=_retry_policy(1, "5.00"),
        now=datetime.now(UTC),
    )
    _fail(source, stage="grader", reason="grader_transport")
    await session.flush()

    state = await _state(client, group_id)

    assert (state["retryable_count"], state["regradable_count"]) == (1, 0)


@pytest.mark.parametrize("fixed", [False, True])
async def test_one_press_regrades_two_slots_of_the_same_task(
    client, session, users, tmp_path, stored_bundle, bundle_storage, fixed
) -> None:
    """Two single-slot runs of one task both failed at grading: one Regrade queues
    both, on the slots' version or a fix's, as neither is the task's one active run."""
    group_id, tasks, jobs = await _group(
        client,
        session,
        count=1,
        key=f"regrade-same-task-{fixed}",
        n_attempts=2,
        archive=stored_bundle,
        benchmark=True,
    )
    _fail(jobs[0], stage="agent", reason="runner_transport")
    await session.flush()
    rerun = await _regrade(client, group_id, "regrade-same-task-rerun", action="rerun")
    assert rerun.json()["created_count"] == 2, rerun.text
    for job_id in rerun.json()["replacement_job_ids"]:
        replacement = await session.get(JobSubmission, UUID(job_id))
        _fail(replacement, stage="grader", reason="grader_transport")
        await _keep_trial(session, replacement, tasks[0], tmp_path, bundle_storage)
    graded = (
        await _next_version(session, tasks[0], "regrade-same-task-fix")
        if fixed
        else tasks[0]
    )
    await session.flush()

    assert (await _state(client, group_id))["regradable_count"] == 2
    response = await _regrade(client, group_id, "regrade-same-task-1")

    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 2, response.text
    for job_id in response.json()["replacement_job_ids"]:
        regrade = await session.get(JobSubmission, UUID(job_id))
        assert regrade.task_id == graded.task_id


@pytest.mark.parametrize(("action", "expected"), [("regrade", 0.7), ("rerun", 0.9)])
async def test_group_spend_keeps_retries_but_counts_reused_agent_once(
    client, session, users, tmp_path, stored_bundle, action, expected, bundle_storage
):
    """Fresh agent work adds spend; grading the same retained output does not."""
    group_id, tasks, jobs = await _group(
        client, session, count=1, key=f"spend-{action}", archive=stored_bundle
    )
    source = jobs[0]
    _fail(source, stage="grader", reason="grader_transport")
    original = await _keep_trial(session, source, tasks[0], tmp_path, bundle_storage)
    original.cost_usd = 0.7
    original.cost_measurement_source = "atif_final_metrics"
    await session.flush()
    response = await _regrade(client, group_id, f"spend-{action}-retry", action=action)
    assert response.status_code == 202, response.text
    replacement = await session.get(
        JobSubmission, UUID(response.json()["replacement_job_ids"][0])
    )
    assert (replacement.source_agent_job_id == source.job_id) == (action == "regrade")
    replacement.status = replacement.terminal_status = RunStatus.SUCCEEDED
    retried = await _keep_trial(
        session, replacement, tasks[0], tmp_path, bundle_storage
    )
    retried.cost_usd = 0.7 if action == "regrade" else 0.2
    retried.cost_measurement_source = "atif_final_metrics"
    await session.flush()
    detail = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))
    assert detail.status_code == 200, detail.text
    assert detail.json()["cost_usd"] == pytest.approx(expected)


@pytest.mark.parametrize("unknown_sibling", [False, True])
async def test_regrade_usage_projection_cannot_erase_original_recorded_spend(
    client, session, users, tmp_path, stored_bundle, unknown_sibling, bundle_storage
):
    """Newer alias usage retains original money without pricing an unknown execution."""
    from ge_core.harbor.trajectory_metrics import summarize_trajectories

    group_id, tasks, jobs = await _group(
        client,
        session,
        count=2 if unknown_sibling else 1,
        key=f"regrade-retained-cost-{unknown_sibling}",
        archive=stored_bundle,
    )
    source = jobs[0]
    _fail(source, stage="grader", reason="grader_transport")
    original = await _keep_trial(session, source, tasks[0], tmp_path, bundle_storage)
    original.cost_usd = 0.7
    original.cost_measurement_source = "atif_final_metrics"
    if unknown_sibling:
        _fail(jobs[1], stage="agent", reason="agent_transport")
        await _keep_trial(
            session, jobs[1], tasks[1], tmp_path, bundle_storage, agent_result=False
        )
    await session.flush()
    response = await _regrade(
        client, group_id, f"regrade-retained-cost-retry-{unknown_sibling}"
    )
    assert response.status_code == 202, response.text
    replacement = await session.get(
        JobSubmission, UUID(response.json()["replacement_job_ids"][0])
    )
    assert replacement.source_agent_job_id == source.job_id
    replacement.status = replacement.terminal_status = RunStatus.SUCCEEDED
    retried = await _keep_trial(
        session, replacement, tasks[0], tmp_path, bundle_storage
    )
    summary = summarize_trajectories(
        [{}] * 8, [{"total_prompt_tokens": 10}] * 6 + [{}, {}]
    )
    summary.update(estimated_cost_usd=0.5, estimated_trajectories=6)
    retried.harbor_payload = {**retried.harbor_payload, "_ge_retained_metrics": summary}
    await session.flush()
    stats = await session.get(Job, replacement.job_id)
    stats.harbor_payload = {"_ge_retained_metrics": summary}
    await session.flush()

    detail = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["cost_usd"] == (None if unknown_sibling else 0.7)
    retained = body["retained_metrics"]
    assert retained["known_cost_usd"] == 0.7
    # #915: aggregate recorded scope needs every execution's cost to be authoritative.
    assert retained["recorded_cost_scope"] == (None if unknown_sibling else "job")
    assert retained["estimated_cost_usd"] is None
    assert retained["known_prompt_tokens"] == 60
    assert retained["prompt_tokens_covered_trajectories"] == 6
    assert retained["total_trajectories"] == 8
    assert retained.get("missing_trajectory_inventory", False) is unknown_sibling
    assert retried.cost_usd is None
    assert original.cost_usd == 0.7


@pytest.mark.parametrize("missing_receipt", [False, True])
async def test_group_retains_trial_evidence_without_job_summary(
    client, session, users, tmp_path, stored_bundle, missing_receipt, bundle_storage
):
    """A partial imported Job keeps its Trial evidence and unknown siblings."""
    from ge_core.harbor.trajectory_metrics import summarize_trajectories

    group_id, tasks, jobs = await _group(
        client,
        session,
        count=1,
        key=f"partial-job-summary-{missing_receipt}",
        archive=stored_bundle,
    )
    trial = await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    summary = summarize_trajectories([{}, None], [{"total_prompt_tokens": 30}, {}])
    trial.harbor_payload = {**trial.harbor_payload, "_ge_retained_metrics": summary}
    await session.flush()
    job = await session.get(Job, jobs[0].job_id)
    job.harbor_payload = {}
    job.n_total_trials = 2 if missing_receipt else 1
    job.cost_usd = 0.7
    await session.flush()
    response = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))
    assert response.status_code == 200, response.text
    retained = response.json()["retained_metrics"]
    assert retained is not None
    assert retained["known_prompt_tokens"] == 30
    assert retained["prompt_tokens_covered_trajectories"] == 1
    assert retained["total_trajectories"] == 2
    assert retained["known_cost_usd"] == 0.7
    assert retained["recorded_cost_scope"] == "job"
    assert retained["missing_trajectory_inventory"] is missing_receipt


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


@pytest.mark.parametrize("count", [1, 6])
async def test_regrade_retries_failed_grading_replacements_with_agent_stage(
    client, session, users, tmp_path, bundle_storage, count
) -> None:
    """The six #2419 replacements kept their roots despite an agent-stage step error."""
    bundle = write_bundle(tmp_path / "multi-step-bundle")
    toml = bundle / "task.toml"
    toml.write_text(
        toml.read_text()
        + "".join(
            f'\n[[steps]]\nname = "shared-{index}"\n'
            '[steps.verifier]\nenvironment_mode = "shared"\n'
            for index in range(7)
        )
        + '\n[[steps]]\nname = "validator"\n'
    )
    contributor = Principal(user_id=USER, role=Role.CONTRIBUTOR)
    stored = (await ingest_bundle(session, bundle_storage, contributor, bundle)).task
    group_id, tasks, jobs = await _group(
        client,
        session,
        count=count,
        key=f"regrade-agent-stage-{count}",
        archive=stored.archive_digest or "",
    )
    roots = []
    for job, task in zip(jobs, tasks, strict=True):
        _fail(job, stage="grader", reason="grader_transport")
        root = await _keep_multistep_trial(
            session,
            job,
            task,
            tmp_path,
            bundle_storage,
            steps=(*(f"shared-{index}" for index in range(7)), "validator"),
        )
        root.harbor_payload = {
            "agent_result": None,
            "_ge_attempt_outcome": "failed",
            "_ge_attempt_failure": {
                "phase": "verifier",
                "code": "verifier_not_scored",
                "message": "validator timed out",
                "retryable": False,
            },
            "step_results": [
                {"step_name": f"shared-{index}", "agent_result": {"completed": True}}
                for index in range(7)
            ]
            + [{"step_name": "validator", "agent_result": {"completed": True}}],
        }
        roots.append(root)
    await session.flush()
    first = await _regrade(client, group_id, f"regrade-agent-stage-{count}-first")
    assert first.status_code == 202, first.text
    assert first.json()["created_count"] == count
    by_task = {task.task_id: task for task in tasks}
    for index, job_id in enumerate(first.json()["replacement_job_ids"]):
        replacement = await session.get(JobSubmission, UUID(job_id))
        task = by_task[replacement.task_id]
        _fail(replacement, stage="agent", reason="agent_environment_error")
        trial = await _keep_trial(session, replacement, task, tmp_path, bundle_storage)
        trial.exception_type = "RegradeError"
        trial.harbor_payload = {
            HARBOR_COMMIT_KEY: "d74ee938" + "0" * 32,
            "agent_result": {"completed": True},
            "exception_info": {
                "exception_type": "RegradeError",
                "exception_message": "old Harbor refusal",
            },
            "step_results": [
                {
                    "step_name": f"shared-{step}",
                    "exception_info": {
                        "exception_type": "ValueError",
                        "exception_message": "network_mode='allowlist'",
                    },
                }
                for step in range(7)
            ]
            + [
                {
                    "step_name": "validator",
                    "exception_info": {"exception_type": "VerifierTimeoutError"}
                    if index < 3
                    else None,
                }
            ],
            "_ge_attempt_failure": {
                "phase": "agent",
                "code": "agent_environment_error",
                "message": "network_mode='allowlist'",
                "retryable": False,
            },
        }
    await session.flush()

    state = await _state(client, group_id)
    assert (state["retryable_count"], state["regradable_count"]) == (count, count)
    response = await _regrade(client, group_id, f"regrade-agent-stage-{count}-again")
    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == count, response.text
    replacements = [
        await session.get(JobSubmission, UUID(job_id))
        for job_id in response.json()["replacement_job_ids"]
    ]
    assert {job.retry_of_trial_id for job in replacements} == {
        trial.trial_id for trial in roots
    }
    assert all(
        job.harbor_job_config["source_jobs"][0]["action"] == "regrade"
        for job in replacements
    )


@pytest.mark.parametrize(
    "unavailable",
    ["no-result", "purged", "replacement-purged", "no-shipped-tree", "same-pin"],
)
async def test_regrade_counts_only_replacements_whose_root_is_retained(
    client, session, users, tmp_path, stored_bundle, bundle_storage, unavailable
) -> None:
    """A valid replacement remains offered while a missing root output is refused."""
    group_id, tasks, jobs = await _group(
        client,
        session,
        count=2,
        key=f"regrade-root-{unavailable}",
        archive=stored_bundle,
    )
    roots = []
    for job, task in zip(jobs, tasks, strict=True):
        _fail(job, stage="grader", reason="grader_transport")
        roots.append(await _keep_trial(session, job, task, tmp_path, bundle_storage))
    await session.flush()
    first = await _regrade(client, group_id, f"regrade-root-{unavailable}-first")
    assert first.status_code == 202, first.text
    assert first.json()["created_count"] == 2
    replacements = []
    for job_id in first.json()["replacement_job_ids"]:
        job = await session.get(JobSubmission, UUID(job_id))
        _fail(job, stage="agent", reason="agent_environment_error")
        replacements.append(job)
    if unavailable == "no-result":
        roots[0].harbor_payload = {}
    elif unavailable == "purged":
        jobs[0].purged_at = datetime.now(UTC)
    elif unavailable == "replacement-purged":
        # The failed regrade kept its own trial, which a press grades, and was purged.
        failed = next(
            job for job in replacements if job.retry_of_trial_id == roots[0].trial_id
        )
        await _keep_trial(session, failed, tasks[0], tmp_path, bundle_storage)
        failed.purged_at = datetime.now(UTC)
    elif unavailable == "no-shipped-tree":
        for phase in await session.scalars(
            sa.select(JobProviderPhase).where(JobProviderPhase.job_id == jobs[0].job_id)
        ):
            phase.output_digest = None
    else:
        failed = next(
            job for job in replacements if job.retry_of_trial_id == roots[0].trial_id
        )
        refusal = await _keep_trial(session, failed, tasks[0], tmp_path, bundle_storage)
        refusal.exception_type = "RegradeError"
        refusal.harbor_payload = {
            HARBOR_COMMIT_KEY: running_harbor_commit(),
            "exception_info": {
                "exception_type": "RegradeError",
                "exception_message": "missing artifact",
            },
        }
    await session.flush()

    state = await _state(client, group_id)
    assert state["regradable_count"] == 1
    response = await _regrade(client, group_id, f"regrade-root-{unavailable}-again")
    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 1, response.text
    # The panel names the withheld root as the press skips it (#2436).
    assert state["regrade_skipped_details"] == response.json()["skipped_details"]
    if unavailable == "no-result":
        assert state["regrade_skipped_details"] == {
            "retained trial has no successful agent result": 1
        }
    if unavailable == "replacement-purged":
        assert state["regrade_skipped_details"] == {
            "only an unpurged terminal failed execution can be replaced": 1
        }
    replacement = await session.get(
        JobSubmission, UUID(response.json()["replacement_job_ids"][0])
    )
    assert replacement.retry_of_trial_id == roots[1].trial_id


async def test_regrade_retries_cas_replacement_only_while_source_is_retained(
    client, session, users, tmp_path, bundle_storage
) -> None:
    """A verified CAS source regrades again until its source is purged."""
    group_id, tasks, jobs = await _group(
        client, session, count=1, key="regrade-cas-again"
    )
    _fail(jobs[0], stage="grader", reason="batch_job_failed")
    jobs[0].retained_output_ref = "cas:sha256:" + "a" * 64 + f":{jobs[0].job_id}"
    await session.flush()
    first = await _regrade(client, group_id, "regrade-cas-again-1")
    assert first.status_code == 202, first.text
    assert first.json()["created_count"] == 1
    replacement = await session.get(
        JobSubmission, UUID(first.json()["replacement_job_ids"][0])
    )
    await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    _fail(replacement, stage="agent", reason="agent_environment_error")
    await session.flush()

    assert (await _state(client, group_id))["regradable_count"] == 1
    again = await _regrade(client, group_id, "regrade-cas-again-2")
    assert again.status_code == 202, again.text
    assert again.json()["created_count"] == 1, again.text
    successor = await session.get(
        JobSubmission, UUID(again.json()["replacement_job_ids"][0])
    )
    assert successor.source_agent_job_id == jobs[0].job_id
    assert (
        successor.harbor_job_config["source_jobs"][0]["path"]
        == jobs[0].retained_output_ref
    )
    _fail(successor, stage="agent", reason="agent_environment_error")
    jobs[0].purged_at = datetime.now(UTC)
    await session.flush()
    assert (await _state(client, group_id))["regradable_count"] == 0
    refused = await _regrade(client, group_id, "regrade-cas-again-3")
    assert refused.status_code == 202, refused.text
    assert refused.json()["created_count"] == 0


@pytest.mark.parametrize(
    "source_case",
    [
        "failed",
        "markerless",
        "missing",
        "missing-with-trial",
        "ambiguous",
        "planned-two",
    ],
)
async def test_cas_regrade_withholds_an_unverified_source_agent(
    client, session, users, tmp_path, bundle_storage, source_case
) -> None:
    """A source-only replacement cannot regrade a failed or unknown source agent."""
    group_id, tasks, jobs = await _group(
        client, session, count=1, key=f"cas-source-{source_case}"
    )
    _fail(jobs[0], stage="grader", reason="batch_job_failed")
    jobs[0].retained_output_ref = "cas:sha256:" + "a" * 64 + f":{jobs[0].job_id}"
    await session.flush()
    first = await _regrade(client, group_id, f"cas-source-{source_case}-first")
    assert first.status_code == 202 and first.json()["created_count"] == 1
    replacement = await session.get(
        JobSubmission, UUID(first.json()["replacement_job_ids"][0])
    )
    _fail(replacement, stage="agent", reason="agent_environment_error")
    replacement_trial = None
    if source_case == "missing-with-trial":
        replacement_trial = await _keep_trial(
            session, replacement, tasks[0], tmp_path, bundle_storage
        )
    if source_case in ("failed", "markerless", "ambiguous", "planned-two"):
        source_trial = await _keep_trial(
            session, jobs[0], tasks[0], tmp_path, bundle_storage
        )
        if source_case == "failed":
            source_trial.harbor_payload = {
                "agent_result": {"completed": True},
                "_ge_attempt_failure": {
                    "phase": "agent",
                    "code": "agent_environment_error",
                    "message": "source failed",
                    "retryable": False,
                },
            }
        elif source_case == "markerless":
            source_trial.harbor_payload = {
                "agent_result": {"completed": True},
                "exception_info": {"exception_type": "AgentAuthenticationError"},
            }
        elif source_case == "planned-two":
            # One surviving trial, but the job planned two: its answered calls are
            # shared and prove nothing about this trial.
            source_trial.harbor_payload = {
                "agent_result": {"completed": True},
                "agent_execution": {"finished_at": "2026-11-21T00:00:00Z"},
                "_ge_gateway_usage": {"requests": 2, "scope": "job"},
                "exception_info": {"exception_type": "VerifierTransportError"},
            }
            await session.flush()
            stats = await session.get(Job, jobs[0].job_id)
            assert stats is not None
            stats.n_total_trials = 2
        else:
            session.add(
                Trial(
                    trial_id=uuid4(),
                    job_id=jobs[0].job_id,
                    trial_name="another-source",
                    task_id=tasks[0].task_id,
                    task_name=tasks[0].name,
                    agent_name="nop",
                    submitted_by=USER,
                    credential_source=CredentialSource.UNKNOWN,
                    harbor_payload={"agent_result": {"completed": True}},
                )
            )
    await session.flush()
    expected = (
        "source agent failed; rerun the agent"
        if source_case == "failed"
        else "retained source agent outcome is unavailable"
    )

    state = await _state(client, group_id)
    assert state["regradable_count"] == 0
    assert state["regrade_skipped_details"] == {expected: 1}
    if replacement_trial is not None:
        detail = await client.get(
            f"/trials/{replacement_trial.trial_id}", headers=as_user(USER)
        )
        assert detail.status_code == 200, detail.text
        assert detail.json()["grading_retry_reason"] == (
            "retained source agent outcome is unavailable"
        )
    refused = await _regrade(client, group_id, f"cas-source-{source_case}-again")
    assert refused.status_code == 202 and refused.json()["created_count"] == 0
    assert refused.json()["skipped_details"] == {expected: 1}


@pytest.mark.parametrize(("tokens", "offered"), [(0, 0), (10, 1)])
async def test_verifier_failure_does_not_regrade_a_zero_call_source(
    client, session, users, tmp_path, stored_bundle, bundle_storage, tokens, offered
) -> None:
    """A verifier failure cannot hide a multi-step agent that made no calls."""
    from ge_api.db.tables import TrialReward
    from ge_api.services.results import _TrialEvidence, ingest_trial_result

    group_id, tasks, jobs = await _group(
        client, session, count=1, key="verifier-zero-call", archive=stored_bundle
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    trial = await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    await session.flush()
    await ingest_trial_result(
        session,
        {
            "id": str(trial.trial_id),
            "trial_name": trial.trial_name,
            "task_name": tasks[0].name,
            "started_at": "2026-11-20T06:00:00Z",
            "finished_at": "2026-11-20T06:01:00Z",
            "agent_result": None,
            "step_results": [
                {
                    "step_name": "reviewer",
                    "agent_result": {
                        "n_input_tokens": tokens,
                        "n_cache_tokens": 0,
                        "n_output_tokens": 0,
                    },
                    "agent_execution": {"finished_at": "2026-11-20T06:00:30Z"},
                    "exception_info": {"exception_type": "VerifierTimeoutError"},
                }
            ],
            "verifier_result": {"rewards": {"reward": 1.0}},
        },
        job_id=jobs[0].job_id,
        submitted_by=USER,
        _task_id_override=tasks[0].task_id,
        _evidence=_TrialEvidence(authority="host_attested"),
    )
    await session.refresh(trial)
    assert trial.harbor_payload["_ge_attempt_failure"]["phase"] == "verifier"
    reward = await session.scalar(
        sa.select(TrialReward).where(TrialReward.trial_id == trial.trial_id)
    )
    assert reward is not None and reward.status == "errored"
    state = await _state(client, group_id)
    assert state["regradable_count"] == offered
    assert state["regrade_skipped_details"] == (
        {} if offered else {"retained source agent outcome is unavailable": 1}
    )
    if offered:
        return
    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user(USER)
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "retained source agent outcome is unavailable"


async def test_trial_regrade_refuses_a_source_only_replacement_without_source(
    client, session, users, tmp_path, stored_bundle, bundle_storage
) -> None:
    """A direct trial regrade cannot bypass an unavailable CAS source agent."""
    group_id, tasks, jobs = await _group(
        client, session, count=1, key="direct-cas-source", archive=stored_bundle
    )
    _fail(jobs[0], stage="grader", reason="batch_job_failed")
    jobs[0].retained_output_ref = "cas:sha256:" + "a" * 64 + f":{jobs[0].job_id}"
    await session.flush()
    first = await _regrade(client, group_id, "direct-cas-source-first")
    assert first.status_code == 202 and first.json()["created_count"] == 1
    replacement = await session.get(
        JobSubmission, UUID(first.json()["replacement_job_ids"][0])
    )
    assert replacement.retry_of_trial_id is None
    assert replacement.source_agent_job_id == jobs[0].job_id
    _fail(replacement, stage="grader", reason="grader_transport")
    trial = await _keep_trial(session, replacement, tasks[0], tmp_path, bundle_storage)
    await session.flush()

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user(USER)
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "retained source agent outcome is unavailable"


@pytest.mark.parametrize(
    "source_case",
    ["original-failed", "replacement-failed", "missing-output", "verified"],
)
async def test_retained_cas_trial_matches_group_regrade_count(
    client, session, users, tmp_path, stored_bundle, bundle_storage, source_case
) -> None:
    """A retained CAS trial is offered only when its source and own record pass."""
    group_id, tasks, jobs = await _group(
        client,
        session,
        count=1,
        key=f"retained-cas-{source_case}",
        archive=stored_bundle,
    )
    source = jobs[0]
    _fail(source, stage="grader", reason="batch_job_failed")
    source.retained_output_ref = "cas:sha256:" + "a" * 64 + f":{source.job_id}"
    await session.flush()
    first = await _regrade(client, group_id, f"retained-cas-{source_case}-first")
    assert first.status_code == 202 and first.json()["created_count"] == 1
    replacement = await session.get(
        JobSubmission, UUID(first.json()["replacement_job_ids"][0])
    )
    assert replacement.retry_of_trial_id is None
    assert replacement.source_agent_job_id == source.job_id
    _fail(replacement, stage="grader", reason="grader_transport")
    source_trial = await _keep_trial(
        session, source, tasks[0], tmp_path, bundle_storage
    )
    trial = await _keep_trial(session, replacement, tasks[0], tmp_path, bundle_storage)
    if source_case == "original-failed":
        source_trial.harbor_payload = {
            "agent_result": {"completed": True},
            "_ge_attempt_failure": {
                "phase": "agent",
                "code": "agent_environment_error",
            },
        }
    elif source_case == "replacement-failed":
        trial.harbor_payload = {
            "agent_result": {"completed": True},
            "_ge_attempt_failure": {
                "phase": "agent",
                "code": "agent_environment_error",
            },
        }
    elif source_case == "missing-output":
        trial.harbor_payload = {}
    await session.flush()

    state = await _state(client, group_id)
    if source_case != "verified":
        # A press refuses it as the panel names it, in the same words (#2436).
        pressed = await _regrade(client, group_id, f"retained-cas-{source_case}-again")
        assert pressed.status_code == 202 and pressed.json()["created_count"] == 0
        assert state["regrade_skipped_details"] == pressed.json()["skipped_details"]
    detail = await client.get(f"/trials/{trial.trial_id}", headers=as_user(USER))
    assert detail.status_code == 200, detail.text
    direct = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user(USER)
    )
    if source_case == "verified":
        assert (state["regradable_count"], direct.status_code) == (1, 202), direct.text
        assert state["regrade_skipped_details"] == {}
    else:
        assert (state["regradable_count"], direct.status_code) == (0, 409), direct.text


@pytest.mark.parametrize("source_case", ["failed", "missing", "verified"])
async def test_nested_cas_regrade_checks_the_original_source(
    client, session, users, tmp_path, stored_bundle, bundle_storage, source_case
) -> None:
    """Nested CAS retries use the original agent outcome at every entry point."""
    from ge_api.services.run_groups import RunGroupRefused

    group_id, tasks, jobs = await _group(
        client, session, count=1, key=f"nested-cas-{source_case}", archive=stored_bundle
    )
    source = jobs[0]
    _fail(source, stage="grader", reason="batch_job_failed")
    source.retained_output_ref = "cas:sha256:" + "a" * 64 + f":{source.job_id}"
    await session.flush()
    first = await _regrade(client, group_id, f"nested-cas-{source_case}-first")
    assert first.status_code == 202 and first.json()["created_count"] == 1
    first_job = await session.get(
        JobSubmission, UUID(first.json()["replacement_job_ids"][0])
    )
    _fail(first_job, stage="grader", reason="grader_transport")
    first_trial = await _keep_trial(
        session, first_job, tasks[0], tmp_path, bundle_storage
    )
    source_trial = await _keep_trial(
        session, source, tasks[0], tmp_path, bundle_storage
    )
    await session.flush()
    second = await _regrade(client, group_id, f"nested-cas-{source_case}-second")
    assert second.status_code == 202 and second.json()["created_count"] == 1
    nested = await session.get(
        JobSubmission, UUID(second.json()["replacement_job_ids"][0])
    )
    assert nested.retry_of_trial_id == first_trial.trial_id
    assert nested.source_agent_job_id == source.job_id
    nested.harbor_job_config = dict(first_job.harbor_job_config)
    _fail(nested, stage="grader", reason="grader_transport")
    nested_trial = await _keep_trial(
        session, nested, tasks[0], tmp_path, bundle_storage
    )
    if source_case == "failed":
        source_trial.harbor_payload = {
            "agent_result": {"completed": True},
            "_ge_attempt_failure": {
                "phase": "agent",
                "code": "agent_environment_error",
            },
        }
    elif source_case == "missing":
        await session.delete(source_trial)
    await session.flush()

    detail = await client.get(f"/trials/{nested_trial.trial_id}", headers=as_user(USER))
    state = await _state(client, group_id)
    if source_case != "verified":
        reason = (
            "source agent failed; rerun the agent"
            if source_case == "failed"
            else "retained source agent outcome is unavailable"
        )
        nested.failure_reason = "capacity_unavailable"
        nested.failure_retryable = True
        group_row = await session.get(RunGroup, UUID(group_id))
        original_max = group_row.retry_max_retries
        original_ceiling = group_row.retry_spend_ceiling_usd
        group_row.retry_max_retries = 4
        group_row.retry_spend_ceiling_usd = Decimal("5.00")
        slot = await session.scalar(
            sa.select(RunGroupAttemptSlot).where(
                RunGroupAttemptSlot.group_id == UUID(group_id)
            )
        )
        await session.flush()
        with pytest.raises(RunGroupRefused, match=reason):
            await create_run_group_attempt_replacement(
                session,
                slot.slot_id,
                Principal(user_id=USER, role=Role.CONTRIBUTOR),
                idempotency_key=f"nested-cas-{source_case}-automatic",
                policy=_retry_policy(4, "5.00"),
                now=datetime.now(UTC),
            )
        group_row.retry_max_retries = original_max
        group_row.retry_spend_ceiling_usd = original_ceiling
        nested.failure_reason = "grader_transport"
        nested.failure_retryable = False
        await session.flush()
    direct = await client.post(
        f"/trials/{nested_trial.trial_id}/retry-grading", headers=as_user(USER)
    )
    if source_case == "verified" and direct.status_code == 202:
        direct_job = await session.get(JobSubmission, UUID(direct.json()["job_id"]))
        _fail(direct_job, stage="grader", reason="grader_transport")
        await session.flush()
    group = await _regrade(client, group_id, f"nested-cas-{source_case}-third")
    assert detail.status_code == 200, detail.text
    assert group.status_code == 202, group.text
    if source_case == "verified":
        assert detail.json()["grading_retry_reason"] is None
        assert (
            state["regradable_count"],
            direct.status_code,
            group.json()["created_count"],
        ) == (1, 202, 1), (direct.text, group.text)
    else:
        assert (
            detail.json()["grading_retry_reason"],
            state["regradable_count"],
            direct.status_code,
            group.json()["created_count"],
        ) == (reason, 0, 409, 0)
        assert direct.json()["detail"] == reason
        assert group.json()["skipped_details"] == {reason: 1}


async def test_automatic_cas_regrade_withholds_an_unknown_source_agent(
    client, session, users
) -> None:
    """An automatic grader retry cannot bypass the source-outcome refusal."""
    from ge_api.services.run_groups import RunGroupRefused

    group_id, _, jobs = await _group(client, session, count=1, key="cas-auto-source")
    _fail(jobs[0], stage="grader", reason="batch_job_failed")
    jobs[0].retained_output_ref = "cas:sha256:" + "a" * 64 + f":{jobs[0].job_id}"
    await session.flush()
    first = await _regrade(client, group_id, "cas-auto-source-first")
    assert first.status_code == 202 and first.json()["created_count"] == 1
    replacement = await session.get(
        JobSubmission, UUID(first.json()["replacement_job_ids"][0])
    )
    _fail(replacement, stage="grader", reason="capacity_unavailable")
    replacement.failure_retryable = True
    group = await session.get(RunGroup, UUID(group_id))
    group.retry_max_retries = 3
    group.retry_spend_ceiling_usd = Decimal("5.00")
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot).where(
            RunGroupAttemptSlot.group_id == UUID(group_id)
        )
    )
    with pytest.raises(
        RunGroupRefused, match="retained source agent outcome is unavailable"
    ):
        await create_run_group_attempt_replacement(
            session,
            slot.slot_id,
            Principal(user_id=USER, role=Role.CONTRIBUTOR),
            idempotency_key="cas-auto-source-again",
            policy=_retry_policy(3, "5.00"),
            now=datetime.now(UTC),
        )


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


async def test_regrade_withholds_a_cancelled_regrade_a_partial_reopen_left(
    client, session, users, tmp_path, stored_bundle, bundle_storage
) -> None:
    """Retry cancelled group capped at one replacement leaves the other slot's cancelled
    regrade, which the press refuses, so the panel names it and offers none."""
    group_id, *_, regrades = await _two_regraded_slots(
        client, session, tmp_path, stored_bundle, bundle_storage, "regrade-reopen"
    )
    cancelled = await client.post(
        f"/run-groups/{group_id}/cancel", headers=as_user(USER)
    )
    assert cancelled.status_code == 202, cancelled.text
    for job in regrades:  # The scheduler stops each queued regrade the cancel marked.
        await session.refresh(job)
        job.status, job.finished_at = RunStatus.CANCELLED, datetime.now(UTC)
    await session.flush()
    reopened = await client.post(
        f"/run-groups/{group_id}/retry",
        json={"idempotency_key": "regrade-reopen-retry", "max_replacements": 1},
        headers=as_user(USER),
    )
    assert reopened.status_code == 202, reopened.text
    assert reopened.json()["created_count"] == 1, reopened.text

    state = await _state(client, group_id)
    response = await _regrade(client, group_id, "regrade-reopen-again")

    withheld = {"only an unpurged terminal failed execution can be replaced": 1}
    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 0, response.text
    assert response.json()["skipped_details"] == withheld
    assert state["regradable_count"] == 0
    assert state["regrade_skipped_details"] == withheld


async def test_regrade_withholds_a_cyclic_lineage_as_the_press_refuses_it(
    client, session, users, tmp_path, stored_bundle, bundle_storage
) -> None:
    """Two jobs that regrade each other's trials leave a slot the press refuses as
    cyclic, so the panel names that refusal beside the slot it offers."""
    group_id, tasks, jobs, roots, regrades = await _two_regraded_slots(
        client, session, tmp_path, stored_bundle, bundle_storage, "regrade-cycle"
    )
    for regrade in regrades:
        _fail(regrade, stage="grader", reason="grader_transport")
    looped = await _keep_trial(session, regrades[0], tasks[0], tmp_path, bundle_storage)
    # The first run now regrades its own regrade's trial, as in the jobs API case.
    jobs[0].retry_of_trial_id = looped.trial_id
    await session.flush()

    state = await _state(client, group_id)
    response = await _regrade(client, group_id, "regrade-cycle-again")

    withheld = {"regrade lineage is cyclic; this trial cannot be regraded": 1}
    assert state["regradable_count"] == 1
    assert state["regrade_skipped_details"] == withheld
    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 1, response.text
    assert response.json()["skipped_details"] == withheld
    queued = await session.get(
        JobSubmission, UUID(response.json()["replacement_job_ids"][0])
    )
    assert queued.retry_of_trial_id == roots[1].trial_id


async def test_regrade_withholds_a_trial_indexed_under_no_task(
    client, session, users, tmp_path, stored_bundle, bundle_storage
) -> None:
    """A kept trial with no task id has no version to grade, which the press refuses
    as `no task None`, so the panel names that refusal beside the slot it offers."""
    group_id, tasks, jobs = await _group(
        client, session, count=2, key="regrade-no-task", archive=stored_bundle
    )
    roots = []
    for job, task in zip(jobs, tasks, strict=True):
        _fail(job, stage="grader", reason="grader_transport")
        roots.append(await _keep_trial(session, job, task, tmp_path, bundle_storage))
    roots[0].task_id = None
    await session.flush()

    state = await _state(client, group_id)
    response = await _regrade(client, group_id, "regrade-no-task-again")

    withheld = {"no task None": 1}
    assert state["regradable_count"] == 1
    assert state["regrade_skipped_details"] == withheld
    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 1, response.text
    assert response.json()["skipped_details"] == withheld
    queued = await session.get(
        JobSubmission, UUID(response.json()["replacement_job_ids"][0])
    )
    assert queued.retry_of_trial_id == roots[1].trial_id


async def test_regrade_offers_a_failed_regrade_whose_own_trial_has_no_task(
    client, session, users, tmp_path, stored_bundle, bundle_storage
) -> None:
    """A failed regrade whose own trial recorded no task still regrades its lineage
    root's version, as the press does, so the panel offers it and names no refusal."""
    group_id, tasks, _, roots, regrades = await _two_regraded_slots(
        client, session, tmp_path, stored_bundle, bundle_storage, "regrade-root-task"
    )
    kept = []
    for job, task in zip(regrades, tasks, strict=True):
        _fail(job, stage="grader", reason="grader_transport")
        kept.append(await _keep_trial(session, job, task, tmp_path, bundle_storage))
    kept[0].task_id = None
    await session.flush()

    state = await _state(client, group_id)
    response = await _regrade(client, group_id, "regrade-root-task-again")

    assert state["regrade_skipped_details"] == {}
    assert state["regradable_count"] == 2
    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 2, response.text
    queued = [
        await session.get(JobSubmission, UUID(job_id))
        for job_id in response.json()["replacement_job_ids"]
    ]
    assert {job.retry_of_trial_id for job in queued} == {
        root.trial_id for root in roots
    }


async def test_regrade_withholds_a_taskless_regrade_whose_root_task_is_hidden(
    client, session, users, tmp_path, stored_bundle, bundle_storage
) -> None:
    """A failed regrade whose own trial has no task grades its root's newest version the
    owner may run, so with none the panel names the press's `no task <root's task>`."""
    group_id, tasks, _, _, regrades = await _two_regraded_slots(
        client, session, tmp_path, stored_bundle, bundle_storage, "regrade-root-hidden"
    )
    kept = []
    for job, task in zip(regrades, tasks, strict=True):
        _fail(job, stage="grader", reason="grader_transport")
        kept.append(await _keep_trial(session, job, task, tmp_path, bundle_storage))
    kept[0].task_id = None
    tasks[0].visibility = TaskVisibility.PRIVATE
    await session.flush()

    state = await _state(client, group_id)
    response = await _regrade(client, group_id, "regrade-root-hidden-again")

    withheld = {f"no task {tasks[0].task_id}": 1}
    assert state["regrade_skipped_details"] == withheld
    assert state["regradable_count"] == 1
    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 1, response.text
    assert response.json()["skipped_details"] == withheld


async def test_regrade_reads_an_in_place_root_record_against_its_chosen_version(
    client, session, users, tmp_path, stored_bundle, bundle_storage
) -> None:
    """A taskless regrade whose root's run graded in place is read as the press reads
    it: the root's record against the version picked for it, a step that file lacks."""
    group_id, tasks, jobs, roots, regrades = await _two_regraded_slots(
        client, session, tmp_path, stored_bundle, bundle_storage, "regrade-root-toml"
    )
    kept = []
    for job, task in zip(regrades, tasks, strict=True):
        _fail(job, stage="grader", reason="grader_transport")
        kept.append(await _keep_trial(session, job, task, tmp_path, bundle_storage))
    kept[0].task_id = None
    jobs[0].sandbox_graded_in_place = True  # the agent job's lane graded in place
    # Only the root's record names a step the stored task.toml lacks.
    roots[0].harbor_payload = {
        "step_results": [{"step_name": "solve", "agent_result": {"completed": True}}]
    }
    await session.flush()

    state = await _state(client, group_id)
    response = await _regrade(client, group_id, "regrade-root-toml-again")

    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 1, response.text
    assert state["regradable_count"] == 1
    assert state["regrade_skipped_details"] == response.json()["skipped_details"] != {}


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


@pytest.mark.parametrize(
    "own", ["taskless", "newer", "taskless root", "view only", "library"]
)
async def test_regrade_grades_the_newest_version_its_root_may_run_as_the_press_does(
    client, session, users, tmp_path, stored_bundle, bundle_storage, own
) -> None:
    """The group press grades the newest version of its root's task in the group's
    benchmark the owner may run, and a Library dataset's run its own version."""
    key = f"regrade-other-{own.replace(' ', '-')}"
    group_id, tasks, _, roots, regrades = await _two_regraded_slots(
        client,
        session,
        tmp_path,
        stored_bundle,
        bundle_storage,
        key,
        benchmark=own != "library",
    )
    kept = []
    for job, task in zip(regrades, tasks, strict=True):
        _fail(job, stage="grader", reason="grader_transport")
        kept.append(await _keep_trial(session, job, task, tmp_path, bundle_storage))
    first = tasks[0]
    newer = await _next_version(session, first, key)
    await session.flush()
    withheld: dict[str, int] = {}
    graded = newer.task_id
    if own == "library":
        # A Library dataset's task list never moves, so the owner's newer version
        # does not grade its run, as Use latest version never reruns it.
        graded = first.task_id
    elif own == "taskless":
        kept[0].task_id = None
    elif own == "newer":
        kept[0].task_id = newer.task_id
    elif own == "view only":
        # Another contributor's private version, shared with the owner without Edit.
        newer.contributor_id = "dev-reviewer"
        newer.visibility = TaskVisibility.PRIVATE
        benchmark = CustomBenchmark(
            owner_id="dev-reviewer",
            name="View only",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        session.add(benchmark)
        await session.flush()
        session.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=0,
                task_id=newer.task_id,
                task_digest=newer.digest,
            )
        )
        session.add(
            CustomBenchmarkShare(
                benchmark_id=benchmark.benchmark_id,
                user_id=USER,
                granted_by="dev-reviewer",
                can_edit=False,
            )
        )
        kept[0].task_id = newer.task_id
        graded = first.task_id  # a View grant reads the version but never runs it
    else:
        roots[0].task_id = None
        withheld = {"no task None": 1}
    await session.flush()

    state = await _state(client, group_id)
    response = await _regrade(client, group_id, f"{key}-again")

    assert state["regrade_skipped_details"] == withheld
    assert state["regradable_count"] == 2 - len(withheld)
    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 2 - len(withheld), response.text
    assert response.json()["skipped_details"] == withheld
    queued = [
        await session.get(JobSubmission, UUID(job_id))
        for job_id in response.json()["replacement_job_ids"]
    ]
    if not withheld:
        by_root = {job.retry_of_trial_id: job.task_id for job in queued}
        assert by_root[roots[0].trial_id] == graded


async def test_regrade_grades_a_fixed_version_on_its_slot_without_a_new_run(
    client, session, users, tmp_path, stored_bundle, bundle_storage
) -> None:
    """A task its benchmark fixed in a newer version: Regrade grades its kept agent
    output on that version on its slot, starts no run, replays, and Cancel stops it."""
    group_id, tasks, jobs = await _group(
        client,
        session,
        count=2,
        key="regrade-fixed",
        archive=stored_bundle,
        benchmark=True,
    )
    trials = []
    for job, task in zip(jobs, tasks, strict=True):
        _fail(job, stage="grader", reason="grader_transport")
        trials.append(await _keep_trial(session, job, task, tmp_path, bundle_storage))
    fixed = await _next_version(session, tasks[0], "regrade-fixed")
    await session.flush()
    count = sa.select(sa.func.count()).select_from(JobSubmission)
    groups = sa.select(sa.func.count()).select_from(RunGroup)
    jobs_before, groups_before = (
        await session.scalar(count),
        await session.scalar(groups),
    )

    state = await _state(client, group_id)
    response = await _regrade(client, group_id, "regrade-fixed-1")
    replay = await _regrade(client, group_id, "regrade-fixed-1")

    assert (state["regradable_count"], state["regrade_skipped_details"]) == (2, {})
    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 2, response.text
    queued = {
        job.retry_of_trial_id: job
        for job in [
            await session.get(JobSubmission, UUID(job_id))
            for job_id in response.json()["replacement_job_ids"]
        ]
    }
    on_fix, on_slot = queued[trials[0].trial_id], queued[trials[1].trial_id]
    assert (on_fix.task_id, on_slot.task_id) == (fixed.task_id, tasks[1].task_id)
    for job in (on_fix, on_slot):
        assert job.harbor_job_config["source_jobs"] == [
            {"action": "regrade", "type": "local", "path": None}
        ]
    # The fix's regrade is its slot's current run; the slot keeps its own version.
    rows = await session.execute(
        sa.select(
            RunGroupAttemptCurrentExecution.job_id,
            RunGroupAttemptExecution.task_id,
        ).join(
            RunGroupAttemptExecution,
            sa.and_(
                RunGroupAttemptExecution.slot_id
                == RunGroupAttemptCurrentExecution.slot_id,
                RunGroupAttemptExecution.attempt_number
                == RunGroupAttemptCurrentExecution.attempt_number,
            ),
        )
    )
    current = {job_id: task_id for job_id, task_id in rows}
    assert current == {
        on_fix.job_id: tasks[0].task_id,
        on_slot.job_id: tasks[1].task_id,
    }
    # An exact-run link opens a job under the task it ran, never the slot's version.
    read = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))
    lineage = await client.get(f"/run-groups/{group_id}/lineage", headers=as_user(USER))
    assert read.status_code == lineage.status_code == 200, (read.text, lineage.text)
    links = {
        (child["current_job_id"], child["current_job_task_id"])
        for child in read.json()["children"]
    }
    ran = {(item["job_id"], item["job_task_id"]) for item in lineage.json()["items"]}
    for job in (on_fix, on_slot):
        assert (str(job.job_id), str(job.task_id)) in links & ran
    assert replay.status_code == 202, replay.text
    assert replay.json()["replayed"] is True
    assert sorted(replay.json()["replacement_job_ids"]) == sorted(
        response.json()["replacement_job_ids"]
    )
    assert await session.scalar(count) == jobs_before + 2
    assert await session.scalar(groups) == groups_before
    cancelled = await client.post(
        f"/run-groups/{group_id}/cancel", headers=as_user(USER)
    )
    assert cancelled.status_code in (200, 202), cancelled.text
    await session.refresh(on_fix)
    assert on_fix.cancel_requested_at is not None


def _on_batch(job: JobSubmission, monkeypatch) -> None:
    """Move *job* to the gcpbatch lane as its terminal ingest leaves it, and admit
    any version there on the source's machine."""
    job.environment = "gcpbatch"
    job.output_dir = None
    job.retained_output_ref = f"cas:sha256:{'a' * 64}:{job.job_id}"
    job.sandbox_project_id = "ge-sandbox"
    job.sandbox_region = "us-central1"
    job.sandbox_machine_type = "e2-standard-4"
    job.sandbox_disk_gib = 50

    async def resolve(selection, *, task, **_kwargs):
        """The gcpbatch admission of *task* on the machine the selection names."""
        return "gcpbatch", {
            "project_id": selection.project_id,
            "region": selection.region,
            "machine_type": selection.machine_type,
            "disk_gb": selection.disk_gb,
        }

    monkeypatch.setattr("ge_api.services.sandbox.resolve_sandbox", resolve)


@pytest.mark.parametrize("lane", ["docker", "gcpbatch"])
async def test_an_automatic_retry_of_a_fixed_version_regrade_grades_that_version(
    client, session, users, tmp_path, stored_bundle, bundle_storage, monkeypatch, lane
) -> None:
    """A slot's regrade on a fixed version that fails at grading retries that regrade,
    on that version, trial and lane, never the slot's old version or its agent run."""
    group_id, tasks, jobs = await _group(
        client,
        session,
        count=1,
        key=f"regrade-retry-fix-{lane}",
        archive=stored_bundle,
        retries=2,
        benchmark=True,
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    trial = await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    if lane == "gcpbatch":
        _on_batch(jobs[0], monkeypatch)
    fixed = await _next_version(session, tasks[0], f"regrade-retry-fix-{lane}")
    await session.flush()
    pressed = await _regrade(client, group_id, f"regrade-retry-fix-{lane}-1")
    assert pressed.status_code == 202, pressed.text
    regrade = await session.get(
        JobSubmission, UUID(pressed.json()["replacement_job_ids"][0])
    )
    assert regrade is not None and regrade.task_id == fixed.task_id
    assert regrade.environment == lane
    _fail(regrade, stage="grader", reason="grader_capacity_unavailable")
    regrade.failure_retryable = True  # a registry reason the scheduler retries

    await schedule_automatic_run_group_retries(
        session,
        now=datetime.now(UTC),
        limit=10,
        source_job_ids=[regrade.job_id],
        storage=bundle_storage,
    )

    retry = await session.scalar(
        sa.select(JobSubmission)
        .join(
            RunGroupAttemptExecution,
            RunGroupAttemptExecution.job_id == JobSubmission.job_id,
        )
        .where(RunGroupAttemptExecution.predecessor_job_id == regrade.job_id)
    )
    assert retry is not None
    assert (retry.task_id, retry.retry_of_trial_id) == (fixed.task_id, trial.trial_id)
    assert (retry.environment, retry.grading_purpose) == (
        regrade.environment,
        regrade.grading_purpose,
    )
    assert retry.source_evidence_digest == regrade.source_evidence_digest
    assert retry.source_agent_job_id == jobs[0].job_id
    assert retry.retained_output_ref == regrade.retained_output_ref
    assert (retry.sandbox_machine_type, retry.sandbox_disk_gib) == (
        regrade.sandbox_machine_type,
        regrade.sandbox_disk_gib,
    )
    for key in ("tasks", "source_jobs", "agents", "n_attempts"):
        assert retry.harbor_job_config.get(key) == regrade.harbor_job_config.get(key)


async def test_a_slot_whose_trial_a_regrade_graded_is_no_longer_failed(
    client, session, users, tmp_path, stored_bundle, bundle_storage
) -> None:
    """While a regrade off the slot grades its trial, and once it scores, Retry failed,
    its estimate and Regrade leave that slot alone and act on the other failure."""
    from ge_api.db.tables import TrialReward

    group_id, tasks, jobs = await _group(
        client, session, count=2, key="regrade-held", archive=stored_bundle
    )
    trials = []
    for job, task in zip(jobs, tasks, strict=True):
        _fail(job, stage="grader", reason="grader_transport")
        job.estimated_usd = 0.5  # priced, so a held slot's share leaves the estimate
        trials.append(await _keep_trial(session, job, task, tmp_path, bundle_storage))
    trial = trials[0]
    await session.flush()
    before = await _state(client, group_id)
    standalone = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user(USER)
    )
    assert standalone.status_code == 202, standalone.text
    queued = await session.get(JobSubmission, UUID(standalone.json()["job_id"]))

    running = await _state(client, group_id)
    queued.status = queued.terminal_status = RunStatus.SUCCEEDED
    queued.finished_at = datetime.now(UTC)
    session.add(Job(job_id=queued.job_id, harbor_payload={}, n_total_trials=1))
    graded = Trial(
        trial_id=uuid4(),
        job_id=queued.job_id,
        trial_name=trial.trial_name,
        task_id=queued.task_id,
        task_name=trial.task_name,
        task_digest=trial.task_digest,
        agent_name="nop",
        submitted_by=USER,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={"agent_result": {"completed": True}},
    )
    session.add(graded)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=graded.trial_id, dimension="reward", value=1.0, status="scored"
        )
    )
    await session.flush()
    settled = await _state(client, group_id)
    pressed = await _regrade(client, group_id, "regrade-held-1")

    assert (before["retryable_count"], before["regradable_count"]) == (2, 2)
    counts = ("retryable_count", "regradable_count", "unavailable_count")
    for state in (running, settled):
        assert [state[name] for name in counts] == [1, 1, 0]
        assert state["regrade_skipped_details"] == {}
    held = Decimal(running["retryable_estimated_usd"])
    assert held == Decimal(settled["retryable_estimated_usd"])
    assert held < Decimal(before["retryable_estimated_usd"])
    assert pressed.status_code == 202, pressed.text
    assert pressed.json()["created_count"] == 1, pressed.text
    regrade = await session.get(
        JobSubmission, UUID(pressed.json()["replacement_job_ids"][0])
    )
    assert regrade.retry_of_trial_id == trials[1].trial_id


async def test_retry_cancelled_group_leaves_a_slot_a_regrade_holds(
    client, session, users, tmp_path, stored_bundle, bundle_storage
) -> None:
    """A trial-page regrade outlives the group's cancel, so Retry cancelled group
    reruns only the other failure, never the agent whose trial is being graded."""
    group_id, tasks, jobs = await _group(
        client, session, count=2, key="regrade-held-cancel", archive=stored_bundle
    )
    trials = []
    for job, task in zip(jobs, tasks, strict=True):
        _fail(job, stage="grader", reason="grader_transport")
        trials.append(await _keep_trial(session, job, task, tmp_path, bundle_storage))
    await session.flush()
    standalone = await client.post(
        f"/trials/{trials[0].trial_id}/retry-grading", headers=as_user(USER)
    )
    assert standalone.status_code == 202, standalone.text
    cancelled = await client.post(
        f"/run-groups/{group_id}/cancel", headers=as_user(USER)
    )
    assert cancelled.status_code == 202, cancelled.text

    reopened = await client.post(
        f"/run-groups/{group_id}/retry",
        json={"idempotency_key": "regrade-held-cancel-retry", "max_replacements": 2},
        headers=as_user(USER),
    )

    assert reopened.status_code == 202, reopened.text
    replaced = set(
        await session.scalars(
            sa.select(RunGroupAttemptExecution.predecessor_job_id).where(
                RunGroupAttemptExecution.group_id == group_id,
                RunGroupAttemptExecution.predecessor_job_id.is_not(None),
            )
        )
    )
    assert replaced == {jobs[1].job_id}, reopened.text


async def test_automatic_retry_leaves_a_slot_a_regrade_holds(
    client, session, users, tmp_path, stored_bundle, bundle_storage
) -> None:
    """A grader failure the scheduler would retry is neither due nor pending once the
    trial page's regrade grades its trial, so no agent reruns beside that regrade."""
    from ge_api.services.run_group_retries import automatic_retry_due

    group_id, tasks, jobs = await _group(
        client, session, count=1, key="regrade-due", archive=stored_bundle
    )
    _fail(jobs[0], stage="grader", reason="grader_capacity_unavailable")
    jobs[0].failure_retryable = True  # a registry reason the scheduler retries
    trial = await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    await session.flush()
    due = sa.select(JobSubmission.job_id).where(automatic_retry_due())
    due_before = set(await session.scalars(due))
    before = await _state(client, group_id)
    standalone = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user(USER)
    )
    assert standalone.status_code == 202, standalone.text

    due_after = set(await session.scalars(due))
    after = await _state(client, group_id)

    assert jobs[0].job_id in due_before
    assert jobs[0].job_id not in due_after
    assert (before["pending_count"], after["pending_count"]) == (1, 0)


async def test_a_regrade_queued_after_the_due_read_still_holds_its_slot(
    client, session, users, tmp_path, stored_bundle, bundle_storage, monkeypatch
) -> None:
    """A trial-page regrade that lands after the scheduler read a failed slot regrade
    as due, but before its locks, keeps the scheduler from grading that trial again."""
    from ge_api.services import run_group_retries

    group_id, tasks, jobs = await _group(
        client,
        session,
        count=1,
        key="regrade-race",
        archive=stored_bundle,
        retries=2,  # the scheduler may retry the slot's failed regrade
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    trial = await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    await session.flush()
    pressed = await _regrade(client, group_id, "regrade-race-1")
    assert pressed.status_code == 202, pressed.text
    on_slot = await session.get_one(
        JobSubmission, UUID(pressed.json()["replacement_job_ids"][0])
    )
    _fail(on_slot, stage="grader", reason="grader_capacity_unavailable")
    on_slot.failure_retryable = True  # a registry reason the scheduler retries
    await session.flush()
    queued = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user(USER)
    )
    assert queued.status_code == 202, queued.text
    regrade = await session.get_one(JobSubmission, UUID(queued.json()["job_id"]))
    regrade.status = RunStatus.FAILED  # out of the way while the scheduler reads
    await session.flush()
    original = run_group_retries._prefetch_source_provenance

    async def queue_the_regrade(db, job_ids, storage, *, reason_codes=None):
        """Read as the pass does, then let the regrade land before its locks."""
        snapshots = await original(db, job_ids, storage, reason_codes=reason_codes)
        regrade.status = RunStatus.PENDING
        await db.flush()
        return snapshots

    monkeypatch.setattr(
        run_group_retries, "_prefetch_source_provenance", queue_the_regrade
    )
    await schedule_automatic_run_group_retries(
        session,
        now=datetime.now(UTC),
        limit=10,
        source_job_ids=[on_slot.job_id],
        storage=bundle_storage,
    )

    retry = await session.scalar(
        sa.select(RunGroupAttemptExecution.job_id).where(
            RunGroupAttemptExecution.predecessor_job_id == on_slot.job_id
        )
    )
    assert regrade.status == RunStatus.PENDING
    assert retry is None, "the scheduler graded a trial a regrade is grading"


async def test_lineage_names_no_retry_reason_for_a_slot_a_regrade_holds(
    client, session, users, tmp_path, stored_bundle, bundle_storage
) -> None:
    """A slot whose trial the trial page's regrade grades names no operator retry
    reason in its lineage, since Retry failed no longer reruns it."""
    group_id, tasks, jobs = await _group(
        client, session, count=1, key="regrade-lineage", archive=stored_bundle
    )
    _fail(jobs[0], stage="grader", reason="grader_capacity_unavailable")
    jobs[0].failure_retryable = True
    # The scheduler gave up on it, as production records, so Retry failed reruns it.
    await session.execute(
        sa.update(RunGroupAttemptExecution)
        .where(RunGroupAttemptExecution.job_id == jobs[0].job_id)
        .values(
            automatic_retry_decision="retry_count_exhausted",
            automatic_retry_evaluated_at=datetime.now(UTC),
        )
    )
    trial = await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    await session.flush()
    lineage = f"/run-groups/{group_id}/lineage"
    before = await client.get(lineage, headers=as_user(USER))
    standalone = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user(USER)
    )
    assert standalone.status_code == 202, standalone.text

    after = await client.get(lineage, headers=as_user(USER))

    assert before.status_code == after.status_code == 200, after.text
    assert [i["operator_retry_reason"] for i in before.json()["items"]] == [
        "capacity_unavailable"
    ]
    assert [i["operator_retry_reason"] for i in after.json()["items"]] == [None]


async def test_a_source_only_retry_is_offered_without_its_own_trial(
    client, session, users, tmp_path, bundle_storage
) -> None:
    """The preview counts a replacement's source even when the replacement kept no
    trial: the source's one-trial answered calls prove it, so Regrade is offered."""
    group_id, tasks, jobs = await _group(
        client, session, count=1, key="source-only-offered-no-trial"
    )
    _fail(jobs[0], stage="grader", reason="batch_job_failed")
    jobs[0].retained_output_ref = "cas:sha256:" + "a" * 64 + f":{jobs[0].job_id}"
    await session.flush()
    first = await _regrade(client, group_id, "source-only-offered-first")
    assert first.status_code == 202 and first.json()["created_count"] == 1
    replacement = await session.get(
        JobSubmission, UUID(first.json()["replacement_job_ids"][0])
    )
    _fail(replacement, stage="agent", reason="agent_environment_error")
    source_trial = await _keep_trial(
        session, jobs[0], tasks[0], tmp_path, bundle_storage
    )
    source_trial.harbor_payload = {
        "agent_result": {"completed": True},
        "agent_execution": {"finished_at": "2026-11-21T00:00:00Z"},
        "_ge_gateway_usage": {"requests": 2, "scope": "job"},
        "exception_info": {"exception_type": "VerifierTransportError"},
    }
    await session.flush()

    state = await _state(client, group_id)
    assert state["regradable_count"] == 1

    pressed = await _regrade(client, group_id, "source-only-offered-press")

    assert pressed.status_code == 202 and pressed.json()["created_count"] == 1


async def test_regrade_withholds_a_version_with_no_stored_bundle_as_the_press_does(
    client, session, users, tmp_path, stored_bundle, bundle_storage
) -> None:
    """A slot graded at its root's own version whose bundle is gone is refused by the
    press's per-version rule, so the panel names that refusal and offers the other."""
    group_id, tasks, _, _, regrades = await _two_regraded_slots(
        client, session, tmp_path, stored_bundle, bundle_storage, "regrade-no-bundle"
    )
    for job, task in zip(regrades, tasks, strict=True):
        _fail(job, stage="grader", reason="grader_transport")
        await _keep_trial(session, job, task, tmp_path, bundle_storage)
    tasks[0].archive_digest = None
    await session.flush()

    state = await _state(client, group_id)
    response = await _regrade(client, group_id, "regrade-no-bundle-again")

    withheld = {"task cannot be regraded: task has no stored bundle": 1}
    assert state["regrade_skipped_details"] == withheld
    assert state["regradable_count"] == 1
    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 1, response.text
    assert response.json()["skipped_details"] == withheld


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


@pytest.mark.parametrize("planned", [1, 2])
async def test_regrade_reads_a_roots_answered_calls_as_the_press_does(
    client, session, users, tmp_path, stored_bundle, bundle_storage, planned
) -> None:
    """A root's answered gateway calls prove its agent ran only when its job planned
    one trial; the panel reads the job's trial count as the press does."""
    key = f"regrade-root-calls-{planned}"
    group_id, tasks, _, roots, regrades = await _two_regraded_slots(
        client, session, tmp_path, stored_bundle, bundle_storage, key
    )
    for job, task in zip(regrades, tasks, strict=True):
        _fail(job, stage="grader", reason="grader_transport")
        await _keep_trial(session, job, task, tmp_path, bundle_storage)
    roots[0].harbor_payload = _answered_zero_counter(roots[0].harbor_payload)
    # When the job planned two trials, its calls may belong to a sibling that kept none.
    (await session.get(Job, roots[0].job_id)).n_total_trials = planned
    await session.flush()
    offered = 2 if planned == 1 else 1
    withheld = (
        {} if planned == 1 else {"retained source agent outcome is unavailable": 1}
    )

    state = await _state(client, group_id)
    response = await _regrade(client, group_id, f"{key}-again")

    assert response.status_code == 202, response.text
    assert response.json()["skipped_details"] == withheld, response.text
    assert response.json()["created_count"] == offered, response.text
    assert state["regrade_skipped_details"] == withheld
    assert state["regradable_count"] == offered


async def test_regrade_withholds_a_root_whose_judge_shares_its_gateway_as_pressed(
    client, session, users, tmp_path, stored_bundle, bundle_storage
) -> None:
    """A root's answered calls prove nothing when its judge uses the agent's gateway
    route, so the panel withholds that slot for the reason the press skips it."""
    group_id, tasks, _, roots, regrades = await _two_regraded_slots(
        client, session, tmp_path, stored_bundle, bundle_storage, "regrade-root-judge"
    )
    for job, task in zip(regrades, tasks, strict=True):
        _fail(job, stage="grader", reason="grader_transport")
        await _keep_trial(session, job, task, tmp_path, bundle_storage)
    roots[0].harbor_payload = _answered_zero_counter(roots[0].harbor_payload)
    session.add(
        JobGatewayRoute(
            job_id=roots[0].job_id,
            gateway_id="https://gateway.example",
            key_alias=f"ge-job-{roots[0].job_id}",
            model="openai/gpt-5",
            secret_ref=f"secret://gateway/{roots[0].job_id}",
            judge_model="openai/sh-0a1b2c3d-ownjudge",
        )
    )
    await session.flush()

    state = await _state(client, group_id)
    response = await _regrade(client, group_id, "regrade-root-judge-again")

    assert response.status_code == 202, response.text
    skipped = response.json()["skipped_details"]
    assert response.json()["created_count"] == 1, response.text
    assert sum(skipped.values()) == 1, response.text
    assert state["regrade_skipped_details"] == skipped
    assert state["regradable_count"] == 1


async def test_a_regrade_counts_its_roots_trials_once(
    client, session, users, tmp_path, stored_bundle, bundle_storage, monkeypatch
) -> None:
    """A regrade takes its root's trial count from the lineage walk, so queueing one
    counts the root's job once instead of reading the count again."""
    _, tasks, _, roots, regrades = await _two_regraded_slots(
        client, session, tmp_path, stored_bundle, bundle_storage, "regrade-count-once"
    )
    _fail(regrades[0], stage="grader", reason="grader_transport")
    kept = await _keep_trial(session, regrades[0], tasks[0], tmp_path, bundle_storage)
    roots[0].harbor_payload = _answered_zero_counter(roots[0].harbor_payload)
    await session.flush()
    counted: list[set[UUID]] = []
    real = regrade_policy.source_job_trial_counts

    async def count(read_on, job_ids):
        """Record the jobs each count read names, then read them."""
        counted.append(set(job_ids))
        return await real(read_on, job_ids)

    monkeypatch.setattr(regrade_policy, "source_job_trial_counts", count)
    monkeypatch.setattr(job_service, "source_job_trial_counts", count, raising=False)

    queued = await job_service.retry_grading_job(
        session,
        kept.trial_id,
        meter=NoopCostMeter(MeterSettings()),
        principal=Principal(user_id=USER, role=Role.CONTRIBUTOR),
        storage=bundle_storage,
        may_spend_owner_keys=False,
    )

    assert queued.retry_of_trial_id == roots[0].trial_id
    assert counted == [{roots[0].job_id}]


async def test_a_slot_regrade_walks_its_lineage_before_and_under_the_locks(
    client, session, users, tmp_path, stored_bundle, bundle_storage, monkeypatch
) -> None:
    """One press walks a slot's lineage with the source check before its job locks
    and again after taking them, and passes its first walk on instead of a third."""
    group_id, tasks, jobs = await _group(
        client, session, count=1, key="regrade-press-walks", archive=stored_bundle
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    await session.flush()
    walks: list[tuple[bool, int, int]] = []
    statements: list[str] = []
    real = job_service.resolve_regrade_roots

    async def walk(read_on, trials, *, check_source=True, **kwargs):
        """Record whether each walk checks the source and the span of statements it
        sends, then return what it found."""
        start = len(statements)
        found = await real(read_on, trials, check_source=check_source, **kwargs)
        walks.append((check_source, start, len(statements)))
        return found

    monkeypatch.setattr(job_service, "resolve_regrade_roots", walk)
    connection = (await session.connection()).sync_connection

    def capture(_conn, _cursor, statement, _params, _context, _many):
        """Keep each statement the press sends, in order."""
        statements.append(statement)

    sa.event.listen(connection, "before_cursor_execute", capture)
    try:
        response = await _regrade(client, group_id, "regrade-press-walks-1")
    finally:
        sa.event.remove(connection, "before_cursor_execute", capture)

    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 1, response.text
    assert [checked for checked, *_ in walks] == [True, True]
    job_locks = [
        index
        for index, statement in enumerate(statements)
        if "FROM job_submissions" in statement and "FOR SHARE" in statement
    ]
    (_, first, _), (_, second, second_end) = walks
    # The second walk begins after the job lock and reads the trial count itself, so
    # no count read before the lock stands in for it.
    assert len(job_locks) == 1
    assert first <= job_locks[0] < second
    assert any("GROUP BY trials.job_id" in s for s in statements[second:second_end])


async def test_a_slot_regrade_reads_a_trial_ingested_after_its_first_walk(
    client, session, users, tmp_path, stored_bundle, bundle_storage, monkeypatch
) -> None:
    """A trial that lands in the root's job after the press first walked the slot
    still counts, because the press reads the root's job again under its locks."""
    key = "regrade-press-late-trial"
    group_id, tasks, _, roots, regrades = await _two_regraded_slots(
        client, session, tmp_path, stored_bundle, bundle_storage, key
    )
    slots = []
    for job, task in zip(regrades, tasks, strict=True):
        _fail(job, stage="grader", reason="grader_transport")
        slots.append(await _keep_trial(session, job, task, tmp_path, bundle_storage))
    roots[0].harbor_payload = _answered_zero_counter(roots[0].harbor_payload)
    await session.flush()
    real = job_service.retry_grading_job

    async def ingest_then_queue(read_on, trial_id, **kwargs):
        """Land a second trial in the first root's job, as an ingest would, then
        queue the slot."""
        if trial_id == slots[0].trial_id:
            read_on.add(
                Trial(
                    trial_id=uuid4(),
                    job_id=roots[0].job_id,
                    trial_name="sibling-ingested-late",
                    task_id=tasks[0].task_id,
                    task_name=tasks[0].name,
                    task_digest=tasks[0].digest,
                    agent_name="nop",
                    submitted_by=USER,
                    credential_source=CredentialSource.UNKNOWN,
                    harbor_payload={},
                )
            )
            await read_on.flush()
        return await real(read_on, trial_id, **kwargs)

    monkeypatch.setattr(
        "ge_api.services.run_group_retries.retry_grading_job", ingest_then_queue
    )

    response = await _regrade(client, group_id, f"{key}-again")

    assert response.status_code == 202, response.text
    assert response.json()["skipped_details"] == {
        "retained source agent outcome is unavailable": 1
    }, response.text
    assert response.json()["created_count"] == 1, response.text


async def test_a_zero_counter_one_trial_regrade_is_offered(
    client, session, users, tmp_path, bundle_storage
) -> None:
    """A stored-trial regrade's proof is its job's validated one-trial count: a
    zero-counter trial with answered calls is offered, where the old length withheld."""
    group_id, tasks, jobs = await _group(
        client, session, count=1, key="zero-counter-offered"
    )
    _fail(jobs[0], stage="grader", reason="grader_transport")
    trial = await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    trial.harbor_payload = {
        "agent_result": {
            "n_input_tokens": 0,
            "n_cache_tokens": 0,
            "n_output_tokens": 0,
        },
        "agent_execution": {"finished_at": "2026-11-21T00:00:00Z"},
        "_ge_gateway_usage": {"requests": 2, "scope": "job"},
        "exception_info": {"exception_type": "VerifierTransportError"},
    }
    await session.flush()

    assert (await _state(client, group_id))["regradable_count"] == 1


async def test_a_source_only_regrade_ingest_reads_its_source_count_once(
    client, session, users, tmp_path, bundle_storage
) -> None:
    """Ingesting a source-only regrade counts its source's trials once for both
    consumers: the failure check and the proof decision share the preloaded count."""
    from ge_api.db.tables import TrialReward
    from ge_api.services.results import _TrialEvidence, ingest_trial_result

    group_id, tasks, jobs = await _group(
        client, session, count=1, key="source-count-once"
    )
    _fail(jobs[0], stage="grader", reason="batch_job_failed")
    jobs[0].retained_output_ref = "cas:sha256:" + "a" * 64 + f":{jobs[0].job_id}"
    await session.flush()
    pressed = await _regrade(client, group_id, "source-count-once-press")
    assert pressed.status_code == 202 and pressed.json()["created_count"] == 1
    replacement = await session.get(
        JobSubmission, UUID(pressed.json()["replacement_job_ids"][0])
    )
    assert replacement.source_agent_job_id == jobs[0].job_id
    _fail(replacement, stage="grader", reason="grader_transport")
    graded = await _keep_trial(session, replacement, tasks[0], tmp_path, bundle_storage)
    source_trial = await _keep_trial(
        session, jobs[0], tasks[0], tmp_path, bundle_storage
    )
    source_trial.harbor_payload = {
        "agent_result": {"completed": True},
        "agent_execution": {"finished_at": "2026-11-21T00:00:00Z"},
        "_ge_gateway_usage": {"requests": 2, "scope": "job"},
        "exception_info": {"exception_type": "VerifierTransportError"},
    }
    await session.flush()
    counts_sent: list[str] = []

    def count(_conn: object, _cursor: object, sql: str, *_: object) -> None:
        """Record each statement that counts a job's trials."""
        if "count(*)" in sql and "GROUP BY trials.job_id" in sql:
            counts_sent.append(sql)

    connection = await session.connection()
    sa.event.listen(connection.sync_connection, "before_cursor_execute", count)
    try:
        await ingest_trial_result(
            session,
            {
                "id": str(graded.trial_id),
                "trial_name": graded.trial_name,
                "task_name": graded.task_name,
                "started_at": "2026-11-21T06:00:00Z",
                "finished_at": "2026-11-21T06:01:00Z",
                "agent_result": {"n_input_tokens": 10},
                "verifier_result": {"rewards": {"reward": 1.0}},
            },
            job_id=replacement.job_id,
            submitted_by=USER,
            _evidence=_TrialEvidence(
                authority="batch_attested",
                agent_record={
                    "agent_result": {
                        "n_input_tokens": 0,
                        "n_cache_tokens": 0,
                        "n_output_tokens": 0,
                    },
                    "agent_execution": {"finished_at": "2026-11-21T06:01:00Z"},
                },
            ),
        )
    finally:
        sa.event.remove(connection.sync_connection, "before_cursor_execute", count)

    assert len(counts_sent) == 1, counts_sent
    # The proof saw the shared count: without it the zero-counter agent would be an
    # unanswered one and the reward would be errored.
    assert set(
        await session.scalars(
            sa.select(TrialReward.status).where(TrialReward.trial_id == graded.trial_id)
        )
    ) == {"scored"}


async def test_a_failed_task_page_regrade_hands_its_slot_to_the_retry_decision(
    client, session, users, tmp_path, stored_bundle, bundle_storage
) -> None:
    """A slot a task-page regrade held when its run failed is decided when that regrade
    fails, since the regrade's finish names it, not at the next reconcile."""
    group_id, tasks, jobs = await _group(
        client, session, count=1, key="held-slot", archive=stored_bundle, retries=2
    )
    _fail(jobs[0], stage="grader", reason="grader_capacity_unavailable")
    jobs[0].failure_retryable = True
    trial = await _keep_trial(session, jobs[0], tasks[0], tmp_path, bundle_storage)
    await session.flush()

    async def due() -> bool | None:
        """Whether the slot's failed run awaits its automatic decision now."""
        return await session.scalar(
            sa.select(
                sa.exists().where(
                    JobSubmission.job_id == jobs[0].job_id, automatic_retry_due()
                )
            )
        )

    assert await due()
    queued = await client.post(
        f"/trials/{trial.trial_id}/retry-grading", headers=as_user(USER)
    )
    assert queued.status_code == 202, queued.text
    regrade = await session.get_one(JobSubmission, UUID(queued.json()["job_id"]))
    assert not await due(), "the queued regrade does not hold the slot"
    _fail(regrade, stage="grader", reason="grader_capacity_unavailable")
    await session.flush()
    assert await due()

    released = await schedule_automatic_run_group_retries(
        session,
        now=datetime.now(UTC),
        limit=10,
        source_job_ids=[regrade.job_id],
        storage=bundle_storage,
    )

    decision = await session.scalar(
        sa.select(RunGroupAttemptExecution.automatic_retry_decision)
        .where(RunGroupAttemptExecution.job_id == jobs[0].job_id)
        .execution_options(populate_existing=True)
    )
    assert released.evaluated == 1, "the released slot waited for the reconcile"
    assert decision is not None
