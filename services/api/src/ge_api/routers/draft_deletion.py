"""Owner deletion of a draft and everything it alone holds, after a preview."""

from dataclasses import asdict
from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ge_api.deps import Contributor, CoreServices, DbSession, LiveRelays
from ge_api.services.draft_deletion import (
    DraftDeletionNotFound,
    delete_draft,
    preview_draft_deletion,
)

router = APIRouter(prefix="/drafts", tags=["authoring"])


class DraftDeletionPreviewRead(BaseModel):
    """What one delete confirmation removes, and what waits for a later one."""

    preview_token: str
    expires_at: datetime
    deletable: int
    #: Deletable now but past the 200-run cap; a later delete takes them.
    later: int
    still_running: int
    held_back: int
    revisions: int
    #: The private task versions published from the draft, deleted with it.
    published_versions: list[str]
    #: Their task ids, so a page can drop them from a run selection.
    published_task_ids: list[UUID]


class DraftDeletionConfirm(BaseModel):
    """The preview token one confirmation consumes."""

    preview_token: str = Field(min_length=1, max_length=100)


class DraftDeletionRead(BaseModel):
    """One round's outcome: `deleted`, or `kept` until its remaining runs go."""

    deleted_job_ids: list[UUID]
    failed_job_ids: list[UUID]
    remaining: int
    outcome: Literal["deleted", "kept"]


@router.post("/{draft_id}/delete/preview", response_model=DraftDeletionPreviewRead)
async def preview_draft_delete(
    draft_id: UUID, principal: Contributor, session: DbSession
) -> DraftDeletionPreviewRead:
    """Count what deleting this draft removes, changing nothing."""
    try:
        preview = await preview_draft_deletion(session, principal.user_id, draft_id)
    except DraftDeletionNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return DraftDeletionPreviewRead(**asdict(preview))


@router.post("/{draft_id}/delete", response_model=DraftDeletionRead)
async def confirm_draft_delete(
    draft_id: UUID,
    body: DraftDeletionConfirm,
    principal: Contributor,
    session: DbSession,
    services: CoreServices,
    relays: LiveRelays,
) -> DraftDeletionRead:
    """Delete the previewed runs, then the draft once none of its runs is left."""
    try:
        result = await delete_draft(
            session,
            principal.user_id,
            draft_id,
            body.preview_token,
            live_relay_store=relays,
            data_root=services.settings.runner_work_dir,
        )
    except DraftDeletionNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return DraftDeletionRead(**asdict(result))
