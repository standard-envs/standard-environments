"""Owner deletion of a task version and its runs, after a preview."""

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ge_api.deps import Contributor, CoreServices, DbSession, LiveRelays
from ge_api.services.task_deletion import (
    TaskDeletionNotFound,
    delete_task,
    preview_task_deletion,
)

router = APIRouter(prefix="/tasks", tags=["tasks"])


class TaskDeletionPreviewRead(BaseModel):
    """What deleting the version removes; the token binds its runs to the delete."""

    task_id: UUID
    name: str
    version: int
    run_count: int
    trial_count: int
    benchmark_count: int
    run_group_count: int
    preview_token: str | None
    expires_at: datetime | None


class TaskDeletionConfirmation(BaseModel):
    """The preview's token; absent when the version has no runs."""

    preview_token: str | None = Field(default=None, min_length=1, max_length=100)


class TaskDeletionRead(BaseModel):
    """The deleted version and the runs deleted with it."""

    task_id: UUID
    deleted_job_ids: list[UUID]


@router.post("/{task_id}/delete/preview", response_model=TaskDeletionPreviewRead)
async def preview_task_delete(
    task_id: UUID, principal: Contributor, session: DbSession
) -> dict:
    """Count what deleting this version removes, changing nothing."""
    try:
        return await preview_task_deletion(
            session, principal.user_id, task_id, is_admin=principal.is_admin
        )
    except TaskDeletionNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/{task_id}/delete", response_model=TaskDeletionRead)
async def confirm_task_delete(
    task_id: UUID,
    body: TaskDeletionConfirmation,
    principal: Contributor,
    session: DbSession,
    services: CoreServices,
    relays: LiveRelays,
) -> dict:
    """Delete the previewed runs, then the version."""
    try:
        return await delete_task(
            session,
            principal.user_id,
            task_id,
            body.preview_token,
            live_relay_store=relays,
            data_root=services.settings.runner_work_dir,
            is_admin=principal.is_admin,
        )
    except TaskDeletionNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
