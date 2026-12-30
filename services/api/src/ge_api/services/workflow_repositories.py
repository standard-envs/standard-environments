"""The repository and folder a workflow's refinement rounds work on (ADR-0088)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

import sqlalchemy as sa
from pydantic import AfterValidator, BaseModel, ConfigDict, Field
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    RepoSource,
    TraceFolder,
    WorkflowLaneRepository,
    WorkflowRepository,
)
from ge_api.services.data_removals import LANE_DELETING, has_open_lane_removal
from ge_api.services.live_changes import notify_trace_folder
from ge_api.services.refinement_roles import RefinementRefused
from ge_api.services.repo_sources import load_own_repo_source
from ge_api.services.traces import require_owned_folder
from ge_cli_core.workflow_names import clean_lane
from ge_core.ports.identity import Principal


def repository_folder(value: str) -> str:
    """*value* as a folder inside a repository, `""` for all of it, or ValueError."""
    # The table's `folder_inside_repository` CHECK, and no NUL, which Postgres refuses.
    if "\x00" in value or (value and {"", ".", ".."} & set(value.split("/"))):
        raise ValueError("must be a folder inside the repository, such as evals/web")
    return value


def target_lane(value: str) -> str:
    """Empty for the workflow itself; any other string must be a valid lane name."""
    return "" if value == "" else clean_lane(value)


TargetLane = Annotated[str, AfterValidator(target_lane)]
GithubRepositoryId = Annotated[int, Field(strict=True, gt=0)]
RepositoryFolder = Annotated[str, AfterValidator(repository_folder)]


class WorkflowRepositoryWrite(BaseModel):
    """The connected repository and folder to link."""

    model_config = ConfigDict(extra="forbid")

    source_id: UUID
    folder: RepositoryFolder


class WorkflowRepositoryRead(BaseModel):
    """A workflow's linked repository and folder; `folder` is empty for all of it."""

    full_name: str
    folder: str
    linked_at: datetime
    #: The owner's own connection; None for anyone the workflow is shared with.
    source_id: UUID | None


class WorkflowRefinementRead(BaseModel):
    """The explicit repository links for the workflow and its lanes."""

    repository: WorkflowRepositoryRead | None
    lane_repositories: dict[str, WorkflowRepositoryRead]


def _repository_read(
    link: WorkflowRepository | WorkflowLaneRepository,
    full_name: str,
    *,
    owned: bool,
) -> WorkflowRepositoryRead:
    """One link as a caller sees it: the connection id goes to the owner alone."""
    return WorkflowRepositoryRead(
        full_name=full_name,
        folder=link.folder,
        linked_at=link.linked_at,
        source_id=link.source_id if owned else None,
    )


async def read_workflow_refinement(
    session: AsyncSession, principal: Principal, workflow: TraceFolder
) -> WorkflowRefinementRead:
    """The explicit links of a workflow the caller was already allowed to read."""
    found = (
        await session.execute(
            sa.select(WorkflowRepository, RepoSource.full_name)
            .join(RepoSource, RepoSource.source_id == WorkflowRepository.source_id)
            .where(WorkflowRepository.workflow_id == workflow.folder_id)
        )
    ).one_or_none()
    repository = None
    if found is not None:
        link, full_name = found
        repository = _repository_read(
            link, full_name, owned=workflow.owner_id == principal.user_id
        )
    return WorkflowRefinementRead(
        repository=repository,
        lane_repositories=await read_workflow_lane_repositories(
            session, principal, workflow
        ),
    )


async def repository_target(
    session: AsyncSession, workflow_id: UUID, lane: str
) -> tuple[RepoSource, WorkflowLaneRepository | WorkflowRepository] | None:
    """Resolve a validated lane override first, then the workflow default."""
    if lane:
        override = (
            await session.execute(
                sa.select(RepoSource, WorkflowLaneRepository)
                .join(
                    WorkflowLaneRepository,
                    WorkflowLaneRepository.source_id == RepoSource.source_id,
                )
                .where(
                    WorkflowLaneRepository.workflow_id == workflow_id,
                    WorkflowLaneRepository.lane == lane,
                )
            )
        ).one_or_none()
        if override is not None:
            return override[0], override[1]
    default = (
        await session.execute(
            sa.select(RepoSource, WorkflowRepository)
            .join(
                WorkflowRepository, WorkflowRepository.source_id == RepoSource.source_id
            )
            .where(WorkflowRepository.workflow_id == workflow_id)
        )
    ).one_or_none()
    return (default[0], default[1]) if default is not None else None


async def read_lane_repository(
    session: AsyncSession, principal: Principal, workflow: TraceFolder, lane: str
) -> WorkflowRepositoryRead | None:
    """The effective link for one lane of an authorized workflow."""
    found = await repository_target(session, workflow.folder_id, clean_lane(lane))
    if found is None:
        return None
    source, link = found
    return _repository_read(
        link, source.full_name, owned=workflow.owner_id == principal.user_id
    )


async def read_workflow_lane_repositories(
    session: AsyncSession, principal: Principal, workflow: TraceFolder
) -> dict[str, WorkflowRepositoryRead]:
    """Every explicit lane link of an authorized *workflow*, ordered by lane."""
    rows = (
        await session.execute(
            sa.select(WorkflowLaneRepository, RepoSource.full_name)
            .join(RepoSource, RepoSource.source_id == WorkflowLaneRepository.source_id)
            .where(WorkflowLaneRepository.workflow_id == workflow.folder_id)
            .order_by(WorkflowLaneRepository.lane)
        )
    ).all()
    owned = workflow.owner_id == principal.user_id
    return {
        link.lane: _repository_read(link, full_name, owned=owned)
        for link, full_name in rows
    }


async def link_workflow_repository(
    session: AsyncSession,
    principal: Principal,
    workflow_id: UUID,
    body: WorkflowRepositoryWrite,
    *,
    lane: str = "",
) -> WorkflowRepositoryRead:
    """Set or replace the link for a workflow or one explicit *lane* owned by caller."""
    cleaned = target_lane(lane)
    await require_owned_folder(session, principal, workflow_id)
    if cleaned and await has_open_lane_removal(session, workflow_id, cleaned):
        raise RefinementRefused("lane_deleting", LANE_DELETING)
    source = await load_own_repo_source(session, principal, body.source_id, lock=True)
    shared = {"source_id": source.source_id, "folder": body.folder}
    updated = {**shared, "linked_at": sa.func.now()}
    if cleaned:
        statement = (
            insert(WorkflowLaneRepository)
            .values(workflow_id=workflow_id, lane=cleaned, **shared)
            .on_conflict_do_update(index_elements=["workflow_id", "lane"], set_=updated)
            .returning(WorkflowLaneRepository.linked_at)
        )
    else:
        statement = (
            insert(WorkflowRepository)
            .values(workflow_id=workflow_id, **shared)
            .on_conflict_do_update(index_elements=["workflow_id"], set_=updated)
            .returning(WorkflowRepository.linked_at)
        )
    linked_at = await session.scalar(statement)
    assert linked_at is not None  # the upsert always returns its row
    await notify_trace_folder(session, workflow_id)
    return WorkflowRepositoryRead(
        full_name=source.full_name,
        folder=body.folder,
        linked_at=linked_at,
        source_id=source.source_id,
    )


async def unlink_workflow_repository(
    session: AsyncSession, principal: Principal, workflow_id: UUID, *, lane: str = ""
) -> None:
    """Remove the link from the caller's workflow or explicit *lane*; source stays."""
    cleaned = target_lane(lane)
    await require_owned_folder(session, principal, workflow_id)
    if cleaned:
        statement = (
            sa.delete(WorkflowLaneRepository)
            .where(
                WorkflowLaneRepository.workflow_id == workflow_id,
                WorkflowLaneRepository.lane == cleaned,
            )
            .returning(WorkflowLaneRepository.workflow_id)
        )
    else:
        statement = (
            sa.delete(WorkflowRepository)
            .where(WorkflowRepository.workflow_id == workflow_id)
            .returning(WorkflowRepository.workflow_id)
        )
    removed = await session.scalar(statement)
    if removed is not None:
        await notify_trace_folder(session, workflow_id)
