"""`POST /tasks/{id}/delete`: an owner deletes a task version and its runs.

Rows follow what a repository import and a benchmark launch write: a private task
version, its custom benchmark membership and import row (repo_imports.py), a run
group pinning it (`run_group_tasks`), and a harbor job with a scored trial.
"""

from __future__ import annotations

import hashlib
from decimal import Decimal
from uuid import uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.base import Base
from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    Job,
    JobSubmission,
    RunGroup,
    RunGroupTask,
    Task,
    Trial,
    TrialReward,
)
from ge_api.db.tables.repo_sources import RepoImport, RepoImportTask, RepoSource
from ge_api.services import owned_run_deletion
from ge_api.services.task_deletion import _blocking_columns
from ge_api.testing import as_user
from ge_core.models.market import CredentialSource
from ge_core.models.task import TaskVisibility
from ge_core.ports.runner import RunStatus

OWNER = "dev-contributor"
STRANGER = "dev-reviewer"


def _digest(seed: str) -> str:
    """A well-formed sha256 digest derived from `seed`."""
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


@pytest.fixture(autouse=True)
def _no_files(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run deletion's bucket and local steps succeed without real storage."""

    async def freed(*_args) -> int:
        """Nothing to free in a test."""
        return 0

    monkeypatch.setattr(owned_run_deletion, "_purge_bucket", freed)
    monkeypatch.setattr(owned_run_deletion, "_purge_local", freed)


async def _imported_task(session, *, visibility=TaskVisibility.PRIVATE) -> Task:
    """A private version a repository import wrote, in a benchmark and a run group."""
    task = Task(
        org="code-review-team",
        name=f"ge-d{uuid4().hex[:4]}",
        version=2,
        digest=_digest(f"task-{uuid4()}"),
        archive_digest=_digest(f"archive-{uuid4()}"),
        contributor_id=OWNER,
        title="Team review",
    )
    task.visibility = visibility
    benchmark = CustomBenchmark(
        owner_id=OWNER,
        name=f"repo-{uuid4().hex[:6]}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    source = RepoSource(
        owner_id=OWNER,
        installation_id=1,
        github_repo_id=uuid4().int % 2**62,
        github_user_id=3,
        full_name="davidbzyk/general-environments",
        default_branch="main",
        manifest_path="packages/plugins/code-review/ge.toml",
    )
    session.add_all([task, benchmark, source])
    await session.flush()
    imported = RepoImport(source_id=source.source_id, commit_sha="a" * 40)
    session.add(imported)
    await session.flush()
    group = RunGroup(
        custom_benchmark_id=benchmark.benchmark_id,
        dataset_manifest_digest=_digest("manifest"),
        submitted_by=OWNER,
        idempotency_key=uuid4().hex,
        request_digest=_digest(f"request-{uuid4()}"),
        task_set_digest=_digest("set"),
        n_attempts=1,
        selected_task_count=1,
        target_count=1,
        retry_max_retries=0,
        retry_spend_ceiling_usd=Decimal(0),
        planned_trial_count=1,
        environment="gcpbatch",
    )
    session.add(group)
    await session.flush()
    session.add_all(
        [
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=0,
                task_id=task.task_id,
                task_digest=task.digest,
            ),
            RepoImportTask(
                import_id=imported.import_id,
                path="packages/plugins/code-review/evals/team-tasks/ge-d02",
                tree_sha="b" * 40,
                state="done",
                task_id=task.task_id,
            ),
            RunGroupTask(
                group_id=group.group_id,
                ordinal=0,
                task_id=task.task_id,
                task_digest=task.digest,
                archive_digest=task.archive_digest,
            ),
        ]
    )
    await session.flush()
    return task


async def _run(session, task: Task, *, status=RunStatus.SUCCEEDED) -> JobSubmission:
    """A harbor job on `task` with one scored trial, as a finished run leaves it."""
    job = JobSubmission(
        submitted_by=OWNER,
        kind="harbor_run",
        status=status,
        environment="gcpbatch",
        task_id=task.task_id,
        harbor_job_config={},
    )
    session.add(job)
    await session.flush()
    session.add(Job(job_id=job.job_id, harbor_payload={}))
    trial = Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        trial_name="ge-d02__1",
        task_id=task.task_id,
        task_name=f"{task.org}/{task.name}",
        task_digest=task.digest,
        agent_name="claude-code",
        submitted_by=OWNER,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=trial.trial_id, dimension="reward", value=0.5, status="scored"
        )
    )
    await session.commit()
    return job


async def _references(session, row: dict) -> dict[str, int]:
    """Every row any foreign key still points at the task `row` with, by column."""
    tasks = Base.metadata.tables["tasks"]
    found = {}
    for table in Base.metadata.tables.values():
        for fk in table.foreign_keys:
            if fk.column.table is not tasks or row[fk.column.name] is None:
                continue
            value = row[fk.column.name]
            count = await session.scalar(
                sa.select(sa.func.count()).select_from(table).where(fk.parent == value)
            )
            if count:
                found[f"{table.name}.{fk.parent.name}"] = count
    return found


async def test_an_owner_deletes_a_task_version_and_its_runs(
    client, session, users
) -> None:
    """The preview counts what goes; the delete purges the run and leaves no row
    pointing at the version, benchmark, run group and import included."""
    task = await _imported_task(session)
    job = await _run(session, task)
    tasks = Base.metadata.tables["tasks"]
    row = dict(
        (await session.execute(sa.select(tasks).where(tasks.c.task_id == task.task_id)))
        .mappings()
        .one()
    )
    task_id, job_id = task.task_id, job.job_id

    preview = await client.post(
        f"/tasks/{task_id}/delete/preview", headers=as_user(OWNER)
    )
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert (
        body["run_count"],
        body["trial_count"],
        body["benchmark_count"],
        body["run_group_count"],
        body["version"],
    ) == (1, 1, 1, 1, 2)
    deleted = await client.post(
        f"/tasks/{task_id}/delete",
        json={"preview_token": body["preview_token"]},
        headers=as_user(OWNER),
    )

    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["deleted_job_ids"] == [str(job_id)]
    session.expire_all()
    assert await session.get(Task, task_id) is None
    assert await _references(session, row) == {}
    purged = await session.get(JobSubmission, job_id)
    assert purged is not None and purged.purged_at is not None
    rewards = await session.scalar(sa.select(sa.func.count()).select_from(TrialReward))
    assert rewards == 0


async def test_a_task_with_no_runs_deletes_without_a_token(
    client, session, users
) -> None:
    """Nothing to purge, so the preview mints no token and the delete needs none."""
    task = await _imported_task(session)
    await session.commit()

    preview = await client.post(
        f"/tasks/{task.task_id}/delete/preview", headers=as_user(OWNER)
    )
    assert preview.json()["preview_token"] is None
    deleted = await client.post(
        f"/tasks/{task.task_id}/delete", json={}, headers=as_user(OWNER)
    )

    assert deleted.status_code == 200, deleted.text
    session.expire_all()
    assert await session.get(Task, task.task_id) is None


async def test_a_running_run_blocks_the_delete(client, session, users) -> None:
    """A queued or running job keeps its task until it ends or is cancelled."""
    task = await _imported_task(session)
    await _run(session, task, status=RunStatus.RUNNING)

    preview = await client.post(
        f"/tasks/{task.task_id}/delete/preview", headers=as_user(OWNER)
    )

    assert preview.status_code == 409
    assert "still queued or running" in preview.json()["detail"]


async def test_runs_must_be_previewed_and_the_token_must_be_this_tasks(
    client, session, users
) -> None:
    """No token, or another task's token, deletes nothing."""
    task = await _imported_task(session)
    other = await _imported_task(session)
    task_id, other_id = task.task_id, other.task_id
    await _run(session, task)
    await _run(session, other)
    elsewhere = await client.post(
        f"/tasks/{other_id}/delete/preview", headers=as_user(OWNER)
    )

    missing = await client.post(
        f"/tasks/{task_id}/delete", json={}, headers=as_user(OWNER)
    )
    borrowed = await client.post(
        f"/tasks/{task_id}/delete",
        json={"preview_token": elsewhere.json()["preview_token"]},
        headers=as_user(OWNER),
    )

    assert missing.status_code == 409
    assert "preview the deletion first" in missing.json()["detail"]
    assert borrowed.status_code == 409
    assert "preview again" in borrowed.json()["detail"]
    session.expire_all()
    assert await session.get(Task, task_id) is not None


async def test_only_the_owner_deletes_and_only_a_private_version(
    client, session, users
) -> None:
    """Another user, or a version others can see, refuses before anything goes."""
    task = await _imported_task(session)
    public = await _imported_task(session, visibility=TaskVisibility.BENCHMARK)
    await session.commit()

    stranger = await client.post(
        f"/tasks/{task.task_id}/delete/preview", headers=as_user(STRANGER)
    )
    benchmark = await client.post(
        f"/tasks/{public.task_id}/delete/preview", headers=as_user(OWNER)
    )

    assert stranger.status_code == 409
    assert "of yours" in stranger.json()["detail"]
    assert benchmark.status_code == 409
    assert "only a private version" in benchmark.json()["detail"]


async def test_a_shared_version_or_another_persons_run_group_refuses(
    client, session, users
) -> None:
    """Review (security, PR task-delete): a shared version may hold other people's
    runs, and another person's run group pinning a private one is theirs to keep."""
    shared = await _imported_task(session, visibility=TaskVisibility.SHARED)
    pinned = await _imported_task(session)
    group = await session.scalar(
        sa.select(RunGroup)
        .join(RunGroupTask, RunGroupTask.group_id == RunGroup.group_id)
        .where(RunGroupTask.task_id == pinned.task_id)
    )
    group.submitted_by = STRANGER
    shared_id, pinned_id = shared.task_id, pinned.task_id
    await session.commit()

    refused_shared = await client.post(
        f"/tasks/{shared_id}/delete/preview", headers=as_user(OWNER)
    )
    refused_pinned = await client.post(
        f"/tasks/{pinned_id}/delete", json={}, headers=as_user(OWNER)
    )

    assert refused_shared.status_code == 409
    assert "only a private version" in refused_shared.json()["detail"]
    assert refused_pinned.status_code == 409
    assert "1 of other people's run groups" in refused_pinned.json()["detail"]
    session.expire_all()
    assert await session.get(Task, pinned_id) is not None


def test_what_refuses_a_delete_is_read_from_the_schema() -> None:
    """A reference that would block the delete or take someone else's rows refuses;
    what the delete clears itself, and what the database nulls, does not."""
    blocking = {table.name for table, _column, _target in _blocking_columns()}

    assert {"listings", "access_grants", "submissions", "prompt_workspace_drafts"} <= (
        blocking
    )
    assert not blocking & {
        "custom_benchmark_tasks",
        "run_group_tasks",
        "repo_import_tasks",
        "job_submissions",
        "trials",
        "tasks",
    }
