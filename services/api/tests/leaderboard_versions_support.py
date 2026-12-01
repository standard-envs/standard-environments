"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

import sqlalchemy as sa
from dataset_reads_api_support import (
    READER,
    _digest,
    _publication,
    _run,
    _score,
    two_publications,  # noqa: F401  (fixture)
)
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Task,
)
from ge_api.services.completed_rounds import register_completed_rounds
from ge_api.testing import as_user, drain_score_queue
from ge_core.models.task import TaskVisibility
from ge_core.ports.runner import RunStatus

FIRST = datetime(2026, 9, 20, tzinfo=UTC)


async def _republish(
    session: AsyncSession, alpha: UUID, *, changed: int, version: int = 2
) -> tuple[UUID, list[Task]]:
    """Alpha 2.0.0 with task `changed` rewritten as `version`: its id, pinned tasks."""
    new = await _publication(
        session,
        name="alpha",
        version="2.0.0",
        seed="a2",
        task_count=3,
    )
    # The catalog lists a name's newest publication; one transaction ties created_at.
    await session.execute(
        sa.update(CanonicalDatasetPublication)
        .where(CanonicalDatasetPublication.dataset_id == new)
        .values(created_at=sa.func.now() + timedelta(seconds=1))
    )
    members = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == alpha)
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    pinned: list[Task] = []
    for member in members:
        task = await session.get(Task, member.task_id)
        assert task is not None
        if member.ordinal == changed:
            task = await _task_version(session, task, version)
        pinned.append(task)
        session.add(
            CanonicalDatasetTask(
                dataset_id=new,
                ordinal=member.ordinal,
                source_task_id=member.source_task_id,
                harbor_name=member.harbor_name,
                bundle_path=member.bundle_path,
                task_id=task.task_id,
                task_digest=task.digest,
                bundle_manifest_digest=member.bundle_manifest_digest,
                step_count=member.step_count,
                verifier_environment_mode=member.verifier_environment_mode,
                environment_type=member.environment_type,
                criterion_count=member.criterion_count,
                dimensions=member.dimensions,
                app_identities=member.app_identities,
            )
        )
    await session.flush()
    return new, pinned


async def _task_version(session: AsyncSession, task: Task, version: int) -> Task:
    """A new version row of *task*'s org/name, with its own bytes."""
    row = Task(
        org=task.org,
        name=task.name,
        version=version,
        digest=_digest(f"{task.digest}-v{version}"),
        archive_digest=_digest(f"{task.digest}-a{version}"),
        contributor_id=task.contributor_id,
        title=task.title,
        domain=task.domain,
        state=task.state,
        provenance=task.provenance,
    )
    row.visibility = TaskVisibility.BENCHMARK
    session.add(row)
    await session.flush()
    return row


async def _complete_round(
    session: AsyncSession, tasks: list[Task], *, at: datetime = FIRST
) -> None:
    """One scored run per task, all in one configuration."""
    for index, task in enumerate(tasks):
        job = await _run(session, task, status=RunStatus.SUCCEEDED)
        await _score(
            session,
            job,
            task,
            seed=f"{task.digest}-{index}-{at.isoformat()}",
            value=0.5,
            config_version="1.0.0",
            finished_at=at,
        )


async def _board(client, dataset_id: UUID) -> dict:
    """The dataset's public leaderboard page."""
    response = await client.get(
        f"/datasets/{dataset_id}/leaderboard", headers=as_user(READER)
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _first_alpha_tasks(session: AsyncSession, alpha: UUID) -> list[Task]:
    """Alpha 1.0.0's pinned tasks in order."""
    return list(
        await session.scalars(
            sa.select(Task)
            .join(CanonicalDatasetTask, CanonicalDatasetTask.task_id == Task.task_id)
            .where(CanonicalDatasetTask.dataset_id == alpha)
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )


async def _register(session):
    """Project queued families, then run the round sweep, as the worker does."""
    await drain_score_queue(session)
    return await register_completed_rounds(session)
