"""Task search, list, and detail (SPEC 7 `bundles` service, read side).

Search runs against promoted columns only. That is the point of promoting them:
`tasks` is a thin index over content that lives in object storage, so a filter
that cannot be expressed against a column here is a filter that would have to
open every bundle.

Two list shapes, because "tasks" means two things:

* `/tasks` lists *current* versions -- the catalog view. Superseded rows are
  hidden by default, since a contributor with six iterations should appear once.
* `/tasks/{org}/{name}/versions` lists every version of one task, newest first.
  That is the history view, and it exists without SCD-2 tables because a version
  is just another row.
"""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Query, status

from ge_api.db.tables import Task, ValidityGateResult
from ge_api.deps import ApiConfig, CurrentUser, DbSession, Storage
from ge_api.schemas import Page, TaskDetail, TaskRead, ValidityGateRead
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance

router = APIRouter(prefix="/tasks", tags=["tasks"])


@router.get("", response_model=Page[TaskRead], summary="Search tasks")
async def list_tasks(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    q: Annotated[str | None, Query(description="Substring of title or name")] = None,
    domain: Annotated[str | None, Query()] = None,
    difficulty: Annotated[str | None, Query()] = None,
    state: Annotated[ReviewState | None, Query()] = None,
    provenance: Annotated[TaskProvenance | None, Query()] = None,
    tag: Annotated[list[str] | None, Query(description="Repeatable; ANDed")] = None,
    app_slug: Annotated[
        list[str] | None, Query(description="Repeatable; ANDed")
    ] = None,
    contributor_id: Annotated[str | None, Query()] = None,
    profile_version: Annotated[str | None, Query()] = None,
    has_golden_trajectory: Annotated[bool | None, Query()] = None,
    include_superseded: Annotated[bool, Query()] = False,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[TaskRead]:
    """List task versions, filtered.

    A contributor sees their own drafts; everyone else sees accepted work only.
    That is a one-line rule here rather than a second endpoint, which is the
    whole reason SPEC 6.2 collapses nine page trees into one route tree.
    """
    limit = min(limit, settings.max_page_size)
    conditions: list[sa.ColumnElement[bool]] = []

    if not principal.is_admin:
        visible = Task.state == ReviewState.ACCEPTED
        if principal.role.value == "contributor":
            visible = sa.or_(visible, Task.contributor_id == principal.user_id)
        conditions.append(visible)

    if q:
        # Case-insensitive substring over the two things a human types. Good
        # enough for a POC catalog; when it stops being, the replacement is a
        # tsvector column here, not a search service.
        pattern = f"%{q}%"
        conditions.append(sa.or_(Task.title.ilike(pattern), Task.name.ilike(pattern)))
    if domain:
        conditions.append(Task.domain == domain)
    if difficulty:
        conditions.append(Task.difficulty == difficulty)
    if state is not None:
        conditions.append(Task.state == state)
    if provenance is not None:
        # A filter, not a restriction. The benchmark corpus is *meant* to be
        # browsable -- SPEC 8.5 makes it the task explorer's day-one content.
        # What it must never do is reach a listing, and that is enforced in the
        # database (`LISTING_PROVENANCE_TRIGGER`) rather than here, because a
        # query parameter no caller is obliged to pass is not an invariant.
        conditions.append(Task.provenance == provenance)
    if tag:
        # `@>` (contains) rather than `&&` (overlaps): repeating ?tag= should
        # narrow the result, not widen it.
        conditions.append(Task.tags.contains(tag))
    if app_slug:
        conditions.append(Task.app_slugs.contains(app_slug))
    if contributor_id:
        conditions.append(Task.contributor_id == contributor_id)
    if profile_version:
        conditions.append(Task.profile_version == profile_version)
    if has_golden_trajectory is not None:
        conditions.append(Task.has_golden_trajectory.is_(has_golden_trajectory))
    if not include_superseded:
        conditions.append(Task.superseded_by_task_id.is_(None))

    where = sa.and_(*conditions) if conditions else sa.true()

    total = await session.scalar(
        sa.select(sa.func.count()).select_from(Task).where(where)
    )
    rows = await session.scalars(
        sa.select(Task)
        .where(where)
        # `task_id` breaks ties: ordering by a timestamp alone is not a total
        # order, and a non-total order makes pagination drop and repeat rows.
        .order_by(Task.created_at.desc(), Task.task_id.desc())
        .limit(limit)
        .offset(offset)
    )
    return Page(
        items=[TaskRead.model_validate(row) for row in rows],
        total=total or 0,
        limit=limit,
        offset=offset,
    )


@router.get("/{task_id}", response_model=TaskDetail, summary="Task detail")
async def get_task(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    task_id: UUID,
) -> TaskDetail:
    """One task version, with its gate result and a bundle download URL."""
    task = await session.get(Task, task_id)
    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no task {task_id}"
        )
    if (
        task.state is not ReviewState.ACCEPTED
        and task.contributor_id != principal.user_id
        and not principal.is_admin
    ):
        # 404 rather than 403: telling a stranger that a draft exists leaks the
        # existence of unreleased work, and the id is guessable enough to
        # matter once tasks are commercial.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no task {task_id}"
        )

    gate = await session.get(ValidityGateResult, task_id)
    detail = TaskDetail.model_validate(task)
    detail.validity_gate = (
        ValidityGateRead.model_validate(gate) if gate is not None else None
    )
    # Through the port, never assembled from a bucket name -- that is what lets
    # the bucket stop being public without touching this response. Addressed by
    # `archive_digest`: `digest` is Harbor's content hash, which names no object.
    detail.bundle_url = (
        storage.url_for(task.archive_digest) if task.archive_digest else None
    )
    return detail


@router.get(
    "/{org}/{name}/versions",
    response_model=Page[TaskRead],
    summary="Every version of one task",
)
async def list_versions(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    org: str,
    name: str,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[TaskRead]:
    """The version history, newest first.

    This is what replaced SCD-2 versioning across ~65 tables: one row per
    version, ordered by a counter, with the digest as the real identity.
    """
    del principal
    limit = min(limit, settings.max_page_size)
    where = sa.and_(Task.org == org, Task.name == name)
    total = await session.scalar(
        sa.select(sa.func.count()).select_from(Task).where(where)
    )
    rows = await session.scalars(
        sa.select(Task)
        .where(where)
        .order_by(Task.version.desc())
        .limit(limit)
        .offset(offset)
    )
    return Page(
        items=[TaskRead.model_validate(row) for row in rows],
        total=total or 0,
        limit=limit,
        offset=offset,
    )
