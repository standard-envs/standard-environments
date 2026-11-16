"""Bidirectional immutable fork lineage reads."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Task, TaskDraft
from ge_api.services.authoring import AuthoringNotFound
from ge_api.services.visibility import visible_to
from ge_core.ports.identity import Principal


@dataclass(frozen=True, slots=True)
class ForkDraftRef:
    draft_id: UUID
    contributor_id: str
    org: str
    name: str
    current_revision_id: UUID


@dataclass(frozen=True, slots=True)
class ForkTaskRef:
    task_id: UUID
    contributor_id: str
    org: str
    name: str
    version: int
    digest: str


@dataclass(frozen=True, slots=True)
class TaskForkLineage:
    parent_task_id: UUID
    parent_digest: str
    drafts: tuple[ForkDraftRef, ...]
    tasks: tuple[ForkTaskRef, ...]


async def read_task_forks(
    session: AsyncSession,
    principal: Principal,
    task_id: UUID,
) -> TaskForkLineage:
    """List exact fork descendants only for the immutable parent's owner/admin."""
    parent = await session.scalar(
        sa.select(Task).where(
            Task.task_id == task_id,
            sa.or_(
                sa.true() if principal.is_admin else sa.false(),
                Task.contributor_id == principal.user_id,
            ),
        )
    )
    if parent is None:
        raise AuthoringNotFound(f"no task {task_id}")
    # Review finding shown invalid: a fork that caught up (`fork_catchups`) still lists
    # under the version it was forked from; this list is provenance, like the run and
    # reward attribution reading the same lineage, not whether the fork is current.
    draft_filters = [TaskDraft.forked_from_digest == parent.digest]
    task_filters = [
        Task.forked_from_digest == parent.digest,
        Task.superseded_by_task_id.is_(None),
    ]
    if not principal.is_admin:
        draft_filters.append(TaskDraft.contributor_id == principal.user_id)
        task_filters.append(visible_to(principal))
    drafts = (
        await session.scalars(
            sa.select(TaskDraft)
            .where(
                *draft_filters,
                ~sa.exists().where(
                    Task.source_draft_revision_id == TaskDraft.current_revision_id
                ),
            )
            .order_by(TaskDraft.created_at, TaskDraft.draft_id)
        )
    ).all()
    tasks = (
        await session.scalars(
            sa.select(Task).where(*task_filters).order_by(Task.created_at, Task.task_id)
        )
    ).all()
    return TaskForkLineage(
        parent_task_id=parent.task_id,
        parent_digest=parent.digest,
        drafts=tuple(
            ForkDraftRef(
                draft_id=draft.draft_id,
                contributor_id=draft.contributor_id,
                org=draft.org,
                name=draft.name,
                current_revision_id=draft.current_revision_id,
            )
            for draft in drafts
        ),
        tasks=tuple(
            ForkTaskRef(
                task_id=task.task_id,
                contributor_id=task.contributor_id,
                org=task.org,
                name=task.name,
                version=task.version,
                digest=task.digest,
            )
            for task in tasks
        ),
    )
