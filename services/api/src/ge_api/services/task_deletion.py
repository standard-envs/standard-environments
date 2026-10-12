"""Owner deletion of one task version: its runs through owned-run deletion first,
then the version and the rows that only exist because of it."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import Base
from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    JobSubmission,
    RunGroup,
    RunGroupTask,
    RunPurgePreviewToken,
    Task,
    Trial,
)
from ge_api.db.tables.repo_sources import RepoImport, RepoImportTask, RepoSource
from ge_api.services.bundles import lock_task_identity
from ge_api.services.owned_run_deletion import (
    delete_owned_runs,
    preview_owned_deletion,
)
from ge_api.services.run_outputs import LiveRelayStore
from ge_api.services.run_purge import _token_sha256
from ge_core.models.task import TaskVisibility
from ge_core.ports.runner import RunStatus

#: Only a version nobody else can see: a shared one may hold other people's runs.
DELETABLE = frozenset({TaskVisibility.PRIVATE})
#: Rows the delete removes itself: its benchmark, run group and import entries.
CLEARED = (CustomBenchmarkTask, RunGroupTask, RepoImportTask)
#: Cascading rows that mean someone else holds the version, so they refuse, not cascade.
HELD_BY_OTHERS = frozenset({"access_grants", "listing_sample_tasks", "submissions"})
_ACTIVE = (RunStatus.PENDING, RunStatus.RUNNING)


class TaskDeletionRefused(ValueError):
    """The version cannot be deleted; the message says why."""


def _blocking_columns() -> list[tuple[sa.Table, sa.Column, str]]:
    """Each reference to a task row that would block its delete or take someone
    else's rows with it, with the `tasks` column it names; derived from the schema."""
    tasks = Base.metadata.tables["tasks"]
    cleared = {model.__tablename__ for model in CLEARED}
    found = []
    for table in Base.metadata.tables.values():
        if table.name in cleared:
            continue
        for fk in table.foreign_keys:
            if fk.column.table is not tasks or table is tasks:
                continue
            ondelete = (fk.ondelete or "").upper()
            if table.name in HELD_BY_OTHERS or ondelete not in ("CASCADE", "SET NULL"):
                found.append((table, fk.parent, fk.column.name))
    return found


async def _owned_task(session: AsyncSession, owner_id: str, task_id: UUID) -> Task:
    """The caller's own deletable version, or a refusal naming why it is not."""
    task = await session.get(Task, task_id, populate_existing=True)
    if task is None or task.contributor_id != owner_id:
        raise TaskDeletionRefused(f"no task {task_id} of yours to delete")
    if task.visibility not in DELETABLE:
        raise TaskDeletionRefused(
            f"task {task.org}/{task.name} v{task.version} is {task.visibility.value}; "
            "only a private version is deleted"
        )
    return task


async def _blockers(session: AsyncSession, task: Task) -> list[str]:
    """`table (rows)` for each reference the delete does not clear."""
    tasks = Base.metadata.tables["tasks"]
    row = (
        (await session.execute(sa.select(tasks).where(tasks.c.task_id == task.task_id)))
        .mappings()
        .one()
    )
    held = []
    for table, column, target in _blocking_columns():
        value = row[target]
        if value is None:
            continue
        count = await session.scalar(
            sa.select(sa.func.count()).select_from(table).where(column == value)
        )
        if count:
            held.append(f"{table.name} ({count})")
    return sorted(set(held))


async def _others(session: AsyncSession, task_id: UUID, owner_id: str) -> list[str]:
    """What other people hold of this version: their runs, trials, benchmarks, run
    groups or imports. The delete never removes or orphans another person's rows."""
    checks: dict[str, sa.Select] = {
        "runs": sa.select(JobSubmission.job_id).where(
            JobSubmission.task_id == task_id, JobSubmission.submitted_by != owner_id
        ),
        "trials": sa.select(Trial.trial_id).where(
            Trial.task_id == task_id, Trial.submitted_by != owner_id
        ),
        "benchmarks": sa.select(CustomBenchmarkTask.benchmark_id)
        .join(CustomBenchmark)
        .where(
            CustomBenchmarkTask.task_id == task_id,
            CustomBenchmark.owner_id != owner_id,
        ),
        "run groups": sa.select(RunGroupTask.group_id)
        .join(RunGroup, RunGroup.group_id == RunGroupTask.group_id)
        .where(RunGroupTask.task_id == task_id, RunGroup.submitted_by != owner_id),
        "imports": sa.select(RepoImportTask.path)
        .join(RepoImport, RepoImport.import_id == RepoImportTask.import_id)
        .join(RepoSource, RepoSource.source_id == RepoImport.source_id)
        .where(RepoImportTask.task_id == task_id, RepoSource.owner_id != owner_id),
    }
    held = []
    for label, query in checks.items():
        count = await session.scalar(
            sa.select(sa.func.count()).select_from(query.subquery())
        )
        if count:
            held.append(f"{count} of other people's {label}")
    return held


async def _runs(session: AsyncSession, task_id: UUID) -> list[JobSubmission]:
    """Harbor runs of this version not yet deleted: by job, or by a trial in it."""
    by_trial = sa.select(Trial.job_id).where(Trial.task_id == task_id)
    return list(
        await session.scalars(
            sa.select(JobSubmission)
            .where(
                sa.or_(
                    JobSubmission.task_id == task_id,
                    JobSubmission.job_id.in_(by_trial),
                ),
                JobSubmission.kind == "harbor_run",
                JobSubmission.purged_at.is_(None),
            )
            .order_by(JobSubmission.job_id)
        )
    )


async def _admit(
    session: AsyncSession, owner_id: str, task_id: UUID
) -> tuple[Task, list[JobSubmission]]:
    """The owned version and its runs, refused while held or a run is live."""
    task = await _owned_task(session, owner_id, task_id)
    held = await _blockers(session, task) + await _others(session, task_id, owner_id)
    if held:
        raise TaskDeletionRefused(
            f"task {task.org}/{task.name} v{task.version} is still used by "
            + ", ".join(held)
        )
    runs = await _runs(session, task_id)
    if any(run.status in _ACTIVE for run in runs):
        raise TaskDeletionRefused(
            "a run of this task is still queued or running; cancel it or let it finish"
        )
    return task, runs


async def preview_task_deletion(
    session: AsyncSession, owner_id: str, task_id: UUID
) -> dict:
    """What deleting this version removes, and the run-deletion token that binds it."""
    task, runs = await _admit(session, owner_id, task_id)
    token = expires = None
    if runs:
        preview = await preview_owned_deletion(
            session, owner_id, [run.job_id for run in runs]
        )
        token, expires = preview["preview_token"], preview["expires_at"]
    trials = await session.scalar(
        sa.select(sa.func.count())
        .select_from(Trial)
        .where(Trial.job_id.in_([run.job_id for run in runs]))
    )
    benchmarks = await session.scalar(
        sa.select(sa.func.count())
        .select_from(CustomBenchmarkTask)
        .where(CustomBenchmarkTask.task_id == task_id)
    )
    groups = await session.scalar(
        sa.select(sa.func.count())
        .select_from(RunGroupTask)
        .where(RunGroupTask.task_id == task_id)
    )
    return {
        "task_id": task.task_id,
        "name": f"{task.org}/{task.name}",
        "version": task.version,
        "run_count": len(runs),
        "trial_count": trials or 0,
        "benchmark_count": benchmarks or 0,
        "run_group_count": groups or 0,
        "preview_token": token,
        "expires_at": expires,
    }


async def delete_task(
    session: AsyncSession,
    owner_id: str,
    task_id: UUID,
    preview_token: str | None,
    *,
    live_relay_store: LiveRelayStore,
    data_root: Path,
) -> dict:
    """Delete this version's previewed runs, then the version itself."""
    first, runs = await _admit(session, owner_id, task_id)
    org, name = first.org, first.name
    run_ids = {run.job_id for run in runs}
    deleted: list[UUID] = []
    if run_ids:
        if preview_token is None:
            raise TaskDeletionRefused("this task has runs; preview the deletion first")
        previewed = await session.scalar(
            sa.select(RunPurgePreviewToken.job_ids).where(
                RunPurgePreviewToken.token_sha256 == _token_sha256(preview_token),
                RunPurgePreviewToken.owner_id == owner_id,
            )
        )
        if previewed is None or set(previewed) != run_ids:
            raise TaskDeletionRefused("this task's runs changed; preview again")
        outcome = await delete_owned_runs(
            session,
            owner_id,
            preview_token,
            live_relay_store=live_relay_store,
            data_root=data_root,
        )
        if outcome["failed_job_ids"]:
            raise TaskDeletionRefused(
                f"{len(outcome['failed_job_ids'])} runs could not be deleted; "
                "the task was kept, so deleting again retries them"
            )
        deleted = list(outcome["deleted_job_ids"])
    # Lock the identity first, then check again, so nothing lands between the two.
    await lock_task_identity(session, org, name)
    task, remaining = await _admit(session, owner_id, task_id)
    if remaining:
        raise TaskDeletionRefused("a new run of this task started; preview again")
    await session.execute(
        sa.delete(CustomBenchmarkTask).where(CustomBenchmarkTask.task_id == task_id)
    )
    await session.execute(
        sa.delete(RunGroupTask).where(RunGroupTask.task_id == task_id)
    )
    # An import reuses a done row's version by folder and tree; with the row gone the
    # next import reads the folder again and makes a fresh version.
    await session.execute(
        sa.delete(RepoImportTask).where(RepoImportTask.task_id == task_id)
    )
    await session.delete(task)
    await session.commit()
    return {"task_id": task_id, "deleted_job_ids": deleted}
