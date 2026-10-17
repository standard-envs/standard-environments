"""Benchmark View grants read tasks without authorizing execution or editing."""

from datetime import UTC, datetime
from uuid import UUID

import pytest
import sqlalchemy as sa
from run_groups_api_support import _benchmark, _request
from test_custom_benchmarks_api import OWNER, STRANGER, _benchmark_with_forks

from ge_api.db.tables import CanonicalDatasetTask, JobSubmission, TaskShare
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility
from ge_core.ports.runner import RunStatus


async def _grant(session, benchmark_id, can_edit):
    """Persist a benchmark grant with the same fields as the sharing service."""
    share = CustomBenchmarkShare(
        benchmark_id=UUID(str(benchmark_id)),
        user_id=STRANGER,
        can_edit=can_edit,
        granted_by=OWNER,
    )
    session.add(share)
    await session.flush()
    return share


@pytest.mark.parametrize("can_edit", [False, True])
async def test_job_submission_requires_edit_benchmark_grant(
    client, session, users, can_edit
):
    """View-only task reads cannot be used to submit concrete task jobs."""
    benchmark_id, tasks = await _benchmark_with_forks(session, client, 1)
    tasks[0].archive_digest = tasks[0].digest
    await _grant(session, benchmark_id, can_edit)
    response = await client.post(
        "/jobs",
        headers=as_user(STRANGER),
        json={
            "task_id": str(tasks[0].task_id),
            "agents": ["nop"],
        },
    )
    assert response.status_code == (202 if can_edit else 404), response.text


async def test_existing_task_share_can_still_run_with_view_benchmark(
    client, session, users
):
    """An independent pre-existing task grant retains its execution permission."""
    benchmark_id, tasks = await _benchmark_with_forks(session, client, 1)
    tasks[0].archive_digest = tasks[0].digest
    await _grant(session, benchmark_id, False)
    tasks[0].visibility = TaskVisibility.SHARED
    session.add(
        TaskShare(
            task_id=tasks[0].task_id, user_id=STRANGER, can_edit=False, granted_by=OWNER
        )
    )
    await session.flush()
    response = await client.post(
        "/jobs",
        headers=as_user(STRANGER),
        json={
            "task_id": str(tasks[0].task_id),
            "agents": ["nop"],
        },
    )
    assert response.status_code == 202, response.text


@pytest.mark.parametrize("can_edit", [False, True])
async def test_dataset_selector_requires_edit_benchmark_grant(
    client, session, users, can_edit
):
    """Dataset membership does not turn a benchmark View grant into execution."""
    dataset_id, _ = await _benchmark(session, count=1)
    benchmark_id, tasks = await _benchmark_with_forks(session, client, 1)
    tasks[0].archive_digest = tasks[0].digest
    await session.execute(
        sa.update(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.dataset_id == dataset_id)
        .values(task_id=tasks[0].task_id, task_digest=tasks[0].digest)
    )
    await _grant(session, benchmark_id, can_edit)
    response = await client.post(
        "/run-groups",
        headers=as_user(STRANGER),
        json=_request(dataset_id, tasks, key="shared-dataset"),
    )
    assert response.status_code == (202 if can_edit else 409), response.text


async def test_downgraded_benchmark_grant_cannot_retry_job(client, session, users):
    """A job owner cannot retry a task after their benchmark edit grant is removed."""
    benchmark_id, tasks = await _benchmark_with_forks(session, client, 1)
    tasks[0].archive_digest = tasks[0].digest
    share = await _grant(session, benchmark_id, True)
    created = await client.post(
        "/jobs",
        headers=as_user(STRANGER),
        json={
            "task_id": str(tasks[0].task_id),
            "agents": ["nop"],
        },
    )
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, UUID(created.json()["job_id"]))
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    share.can_edit = False
    await session.flush()
    response = await client.post(
        f"/jobs/{source.job_id}/retry-agent", headers=as_user(STRANGER)
    )
    assert response.status_code == 404, response.text


async def test_downgraded_benchmark_grant_cannot_resume_or_write_draft(
    client, session, users, bundle_storage, tmp_path
):
    """Draft creation and retained draft writes continue requiring Edit access."""
    from test_private_versions import _edit, _fork

    fork = await _fork(session, client, bundle_storage, tmp_path, into=1)
    task_id = fork["task"]["task_id"]
    share = await _grant(session, fork["benchmarks"][0], False)
    assert (
        await client.post(f"/tasks/{task_id}/drafts", headers=as_user(STRANGER))
    ).status_code == 404
    share.can_edit = True
    await session.flush()
    draft = await _edit(client, task_id, "Shared editor draft.\n", user=STRANGER)
    share.can_edit = False
    await session.flush()
    assert (
        await client.post(f"/tasks/{task_id}/drafts", headers=as_user(STRANGER))
    ).status_code == 404
    response = await client.put(
        f"/drafts/{draft['draft_id']}/files/instruction.md",
        headers=as_user(STRANGER),
        json={
            "content": "Forbidden edit",
            "expected_revision_id": draft["current"]["revision_id"],
        },
    )
    assert response.status_code == 404, response.text
