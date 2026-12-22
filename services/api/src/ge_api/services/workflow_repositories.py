"""The repository and folder a workflow's refinement rounds work on (ADR-0088)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

import sqlalchemy as sa
from pydantic import AfterValidator, BaseModel, ConfigDict
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import RepoSource, TraceFolder, WorkflowRepository
from ge_api.services.live_changes import notify_trace_folder
from ge_api.services.repo_sources import load_own_repo_source
from ge_api.services.traces import require_owned_folder
from ge_core.ports.identity import Principal


def repository_folder(value: str) -> str:
    """*value* as a folder inside a repository, `""` for all of it, or ValueError."""
    # The table's `folder_inside_repository` CHECK, and no NUL, which Postgres refuses.
    if "\x00" in value or (value and {"", ".", ".."} & set(value.split("/"))):
        raise ValueError("must be a folder inside the repository, such as evals/web")
    return value


class WorkflowRepositoryWrite(BaseModel):
    """The connected repository and folder to link."""

    model_config = ConfigDict(extra="forbid")

    source_id: UUID
    folder: Annotated[str, AfterValidator(repository_folder)]


class WorkflowRepositoryRead(BaseModel):
    """A workflow's linked repository and folder; `folder` is empty for all of it."""

    full_name: str
    folder: str
    linked_at: datetime
    #: The owner's own connection; None for anyone the workflow is shared with.
    source_id: UUID | None


class WorkflowRefinementRead(BaseModel):
    """What refinement knows of a workflow; `repository` is None until one is linked."""

    repository: WorkflowRepositoryRead | None


async def read_workflow_refinement(
    session: AsyncSession, principal: Principal, workflow: TraceFolder
) -> WorkflowRefinementRead:
    """The link of a *workflow* the caller was already allowed to read."""
    found = (
        await session.execute(
            sa.select(WorkflowRepository, RepoSource.full_name)
            .join(RepoSource, RepoSource.source_id == WorkflowRepository.source_id)
            .where(WorkflowRepository.workflow_id == workflow.folder_id)
        )
    ).one_or_none()
    if found is None:
        return WorkflowRefinementRead(repository=None)
    link, full_name = found
    owned = workflow.owner_id == principal.user_id
    return WorkflowRefinementRead(
        repository=WorkflowRepositoryRead(
            full_name=full_name,
            folder=link.folder,
            linked_at=link.linked_at,
            source_id=link.source_id if owned else None,
        )
    )


async def link_workflow_repository(
    session: AsyncSession,
    principal: Principal,
    workflow_id: UUID,
    body: WorkflowRepositoryWrite,
) -> WorkflowRepositoryRead:
    """Set or replace the link between a workflow and a repository the caller owns."""
    await require_owned_folder(session, principal, workflow_id)
    source = await load_own_repo_source(session, principal, body.source_id, lock=True)
    linked_at = await session.scalar(
        insert(WorkflowRepository)
        .values(workflow_id=workflow_id, source_id=source.source_id, folder=body.folder)
        .on_conflict_do_update(
            index_elements=["workflow_id"],
            set_={
                "source_id": source.source_id,
                "folder": body.folder,
                "linked_at": sa.func.now(),
            },
        )
        .returning(WorkflowRepository.linked_at)
    )
    assert linked_at is not None  # the upsert always returns its row
    await notify_trace_folder(session, workflow_id)
    return WorkflowRepositoryRead(
        full_name=source.full_name,
        folder=body.folder,
        linked_at=linked_at,
        source_id=source.source_id,
    )


async def unlink_workflow_repository(
    session: AsyncSession, principal: Principal, workflow_id: UUID
) -> None:
    """Remove the link from the caller's workflow; the repository stays connected."""
    await require_owned_folder(session, principal, workflow_id)
    removed = await session.scalar(
        sa.delete(WorkflowRepository)
        .where(WorkflowRepository.workflow_id == workflow_id)
        .returning(WorkflowRepository.workflow_id)
    )
    if removed is not None:
        await notify_trace_folder(session, workflow_id)
