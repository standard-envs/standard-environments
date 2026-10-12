"""Explicit owner-selected deletion of completed runs."""

from uuid import UUID

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ge_api.deps import Contributor, CoreServices, DbSession, LiveRelays
from ge_api.services.owned_run_deletion import (
    MAX_SELECTED_RUNS,
    delete_owned_runs,
    preview_owned_deletion,
)
from ge_api.skill2env_schemas import OwnedRunDeletionPreviewRead, OwnedRunDeletionRead

router = APIRouter(prefix="/runs/delete", tags=["runs"])


class DeletionPreview(BaseModel):
    """Exact run identifiers the owner is considering deleting."""

    job_ids: list[UUID] = Field(min_length=1, max_length=MAX_SELECTED_RUNS)


class DeletionConfirmation(BaseModel):
    """The expiring preview token, scoped to its owner and selected run IDs."""

    preview_token: str = Field(min_length=1, max_length=100)


@router.post("/preview", response_model=OwnedRunDeletionPreviewRead)
async def preview(
    body: DeletionPreview, principal: Contributor, session: DbSession
) -> dict:
    """Preview eligible selected runs without changing any retained history."""
    try:
        return await preview_owned_deletion(session, principal.user_id, body.job_ids)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("", response_model=OwnedRunDeletionRead)
async def confirm(
    body: DeletionConfirmation,
    principal: Contributor,
    session: DbSession,
    services: CoreServices,
    relays: LiveRelays,
) -> dict:
    """Delete only confirmed terminal runs and keep their audit tombstones."""
    try:
        return await delete_owned_runs(
            session,
            principal.user_id,
            body.preview_token,
            live_relay_store=relays,
            data_root=services.settings.runner_work_dir,
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
