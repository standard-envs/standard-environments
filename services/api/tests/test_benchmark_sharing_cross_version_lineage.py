"""Shared pinned history never grants a private successor through retry ancestry."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from test_analyses_api import GZIP, _report
from test_custom_benchmark_rounds_api import OWNER, STRANGER, _benchmark, _group, _trial

from ge_api.db.tables import CustomBenchmarkTask, JobSubmission, Task, TaskShare, Trial
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.routers import jobs
from ge_api.services.benchmark_access import shared_job
from ge_api.services.job_logs import LogReadAdmission
from ge_api.services.trial_stream import _may_read_job_stream
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


@pytest.mark.parametrize("can_edit", [False, True])
@pytest.mark.parametrize("edge", ["regrade", "agent_source", "retry"])
async def test_cross_version_descendant_needs_its_own_task_access(
    client, session, users, monkeypatch, tmp_path, can_edit, edge
):
    """All retry links retain pinned history but require access to a changed task."""
    benchmark, tasks = await _benchmark(session, 1)
    _, successors = await _benchmark(session, 1)
    old, successor = tasks[0], successors[0]
    old.visibility = successor.visibility = TaskVisibility.PRIVATE
    successor.org, successor.name, successor.version = old.org, old.name, 2
    old.superseded_by_task_id = successor.task_id
    benchmark.archived_at = datetime.now(UTC)
    group = await _group(session, benchmark, tasks)
    source, source_trial = await _trial(session, group, old)
    same, _ = await _trial(session, group, old, retry_of=source, member=False)
    changed, changed_trial = await _trial(session, group, successor, member=False)
    if edge == "regrade":
        changed.retry_of_trial_id = source_trial.trial_id
        changed.source_agent_job_id = source.job_id
    elif edge == "agent_source":
        changed.source_agent_job_id = source.job_id
    else:
        changed.retry_of_job_id = same.job_id
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=can_edit,
        )
    )
    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id
        )
    )
    source_id, same_id, changed_id = source.job_id, same.job_id, changed.job_id
    trial_id, successor_id = changed_trial.trial_id, successor.task_id
    await session.commit()
    published = await client.post(
        f"/analyses?job_id={source_id}&job_id={changed_id}&producer=run-analysis",
        content=_report(tmp_path / "report"),
        headers={**as_user(OWNER), **GZIP},
    )
    assert published.status_code == 201, published.text
    report_path = f"/analyses/{published.json()['analysis_id']}"
    monkeypatch.setattr(
        jobs,
        "credential_scrubber",
        AsyncMock(return_value=(lambda text: text, "fingerprint")),
    )
    monkeypatch.setattr(jobs, "read_job_logs", AsyncMock(return_value=[]))

    async def reads(user, status):
        """Use the central predicate's job, trial, log, live and report consumers."""
        monkeypatch.setattr(jobs, "LOG_READS", LogReadAdmission())
        for path in (
            f"/jobs/{changed_id}",
            f"/jobs/{changed_id}/logs",
            f"/trials/{trial_id}",
            report_path,
        ):
            response = await client.get(path, headers=as_user(user))
            assert response.status_code == status, (path, response.text)
        principal = Principal(
            user_id=user, role=Role.ADMIN if user == "dev-admin" else Role.CONTRIBUTOR
        )
        changed = await session.get(JobSubmission, changed_id)
        changed_trial = await session.get(Trial, trial_id)
        allowed, _, _ = await _may_read_job_stream(
            session, principal, changed, changed_trial, changed_trial.trial_name
        )
        assert allowed is (status == 200)

    principal = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    visible = set(
        await session.scalars(
            sa.select(JobSubmission.job_id).where(
                shared_job(principal, JobSubmission.job_id)
            )
        )
    )
    assert source_id in visible and same_id in visible
    assert changed_id not in visible
    await reads(STRANGER, 404)
    await reads(OWNER, 200)
    await reads("dev-admin", 200)
    successor = await session.get(Task, successor_id)
    successor.visibility = TaskVisibility.SHARED
    session.add(
        TaskShare(
            task_id=successor.task_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=False,
        )
    )
    await session.commit()
    await reads(STRANGER, 200)


async def test_legacy_multitask_parent_preserves_only_exact_trial_task(session, users):
    """A legacy null-task parent preserves exact trial regrades, never another task."""
    benchmark, tasks = await _benchmark(session, 2)
    for task in tasks:
        task.visibility = TaskVisibility.PRIVATE
    group = await _group(session, benchmark, tasks)
    source, trial = await _trial(session, group, tasks[0])
    source.task_id = None
    _, unrelated_trial = await _trial(session, group, tasks[1], member=False)
    unrelated_trial.job_id = source.job_id
    aggregate, _ = await _trial(session, group, tasks[0], retry_of=source, member=False)
    aggregate.task_id = None
    same, _ = await _trial(session, group, tasks[0], member=False)
    same.retry_of_trial_id = trial.trial_id
    changed, _ = await _trial(session, group, tasks[1], member=False)
    changed.retry_of_trial_id = trial.trial_id
    changed.source_agent_job_id = source.job_id
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=False,
        )
    )
    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id
        )
    )
    await session.flush()
    principal = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    visible = set(
        await session.scalars(
            sa.select(JobSubmission.job_id).where(
                shared_job(principal, JobSubmission.job_id)
            )
        )
    )
    assert same.job_id in visible and aggregate.job_id in visible
    assert changed.job_id not in visible


async def test_a_regrade_on_a_private_successor_counts_only_for_its_readers(
    client, session, users
):
    """A shared benchmark's rounds count a regrade on a newer version only for a
    reader who may read that version, as every other retry-lineage read requires."""
    benchmark, tasks = await _benchmark(session, 1)
    _, successors = await _benchmark(session, 1)
    old, successor = tasks[0], successors[0]
    old.visibility = successor.visibility = TaskVisibility.PRIVATE
    successor.org, successor.name, successor.version = old.org, old.name, 2
    old.superseded_by_task_id = successor.task_id
    group = await _group(session, benchmark, tasks)
    source, graded = await _trial(session, group, old, reward=0.25)
    regrade, _ = await _trial(session, group, successor, member=False, reward=0.75)
    regrade.retry_of_trial_id = graded.trial_id
    regrade.source_agent_job_id = source.job_id
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=False,
        )
    )
    rounds_path = f"/custom-benchmarks/{benchmark.benchmark_id}/rounds"
    successor_id = successor.task_id
    await session.commit()

    async def scores(user):
        """The round scores *user* reads on the benchmark's rounds page."""
        response = await client.get(rounds_path, headers=as_user(user))
        assert response.status_code == 200, response.text
        return [row["score"] for row in response.json()["items"]]

    assert await scores(OWNER) == [0.75]
    assert await scores(STRANGER) == []
    successor = await session.get(Task, successor_id)
    successor.visibility = TaskVisibility.SHARED
    session.add(
        TaskShare(
            task_id=successor_id, user_id=STRANGER, granted_by=OWNER, can_edit=False
        )
    )
    await session.commit()
    assert await scores(STRANGER) == [0.75]
