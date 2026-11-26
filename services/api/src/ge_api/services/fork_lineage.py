"""Bidirectional immutable fork lineage reads."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.base import uuid_array
from ge_api.db.tables import Task, TaskDraft
from ge_api.services.authoring import AuthoringNotFound
from ge_api.services.fork_updates import holds_origin_files
from ge_api.services.visibility import visible_to
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage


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


async def unedited_forks(
    session: AsyncSession,
    principal: Principal,
    storage: ObjectStorage,
    task_ids: Iterable[UUID],
    files: dict[UUID, bool] | None = None,
) -> set[UUID]:
    """Tasks among *task_ids* holding only their origin's files: every version has its
    own lineage and none came from a draft; a deleted version, by *files* or storage."""
    line = aliased(Task)
    rows = await session.execute(
        sa.select(
            Task.task_id,
            Task.version,
            sa.func.count(line.task_id),
            sa.func.count(sa.distinct(line.forked_from_digest)),
            sa.func.count(line.source_draft_revision_id),
        )
        .join(
            line,
            sa.and_(
                line.org == Task.org,
                line.name == Task.name,
                line.version <= Task.version,
            ),
        )
        .where(Task.task_id == sa.any_(uuid_array(task_ids)))
        .group_by(Task.task_id, Task.version)
    )
    unedited: set[UUID] = set()
    for task_id, version, held, lineages, drafts in rows.all():
        if drafts or lineages != held:
            continue
        if held < version:
            # Findings shown invalid: only a member with a deleted version reads its
            # own files (approved cost); get_one is a key load; serial reads await a
            # measured baseline, and a bound is a new cap. Lineage never changes; an
            # in-place Update reaches only a fork already edited, so no verdict flips.
            held_files = None if files is None else files.get(task_id)
            if held_files is None:
                fork = await session.get_one(Task, task_id)
                held_files = await holds_origin_files(session, principal, storage, fork)
                # Review finding shown invalid (PR 2801): no lock orders a visibility
                # change against a build, so a fresh read is as point-in-time as this;
                # a reused True only labels the pick added with the caller's own member,
                # making no fork, reading no origin file and removing no member.
                if files is not None:
                    files[task_id] = held_files
            if not held_files:
                continue
        unedited.add(task_id)
    return unedited
