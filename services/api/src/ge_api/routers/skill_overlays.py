"""Upload and read skill overlays: skill folders a run injects in place of its
task image's own, so edited prompts run before they are committed."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, status

from ge_api.deps import CoreServices, CurrentUser, DbSession, Storage, UploadSlot
from ge_api.schemas import SkillOverlayRead
from ge_api.services.bundle_stream import UploadRefused
from ge_api.services.local_transfer import LocalTransfer, UploadBytes, record_upload
from ge_api.services.skill_overlays import (
    MAX_OVERLAY_UNPACKED_BYTES,
    SkillOverlayNotFound,
    list_skill_overlays,
    load_skill_overlay,
    store_skill_overlay,
)
from ge_core.storage_stream import TooLarge

router = APIRouter(prefix="/skill-overlays", tags=["runs"])


class _UploadTooLarge(ValueError):
    """The request body passed the overlay's upload cap."""


async def _capped(request: Request, max_bytes: int) -> AsyncIterator[bytes]:
    """The request body as it arrives, refused once it passes *max_bytes*."""
    seen = 0
    async for chunk in request.stream():
        seen += len(chunk)
        if seen > max_bytes:
            raise _UploadTooLarge(f"upload exceeds {max_bytes} bytes")
        yield chunk


@router.post(
    "",
    response_model=SkillOverlayRead,
    status_code=status.HTTP_201_CREATED,
    openapi_extra={
        "requestBody": {
            "content": {
                "application/gzip": {"schema": {"type": "string", "format": "binary"}}
            },
            "required": True,
        }
    },
    summary="Upload skill folders a run can inject in place of the image's own",
)
async def upload_skill_overlay(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    request: Request,
    services: CoreServices,
    _slot: UploadSlot,
    label: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
    allow: Annotated[
        list[str] | None, Query(description="Repeatable path glob, as --allow")
    ] = None,
) -> SkillOverlayRead:
    """The body is a `.tar.gz` whose top level is skill folders, each with a
    `SKILL.md`; it is stored file by file in CAS as it arrives."""
    body = UploadBytes()
    try:
        row = await store_skill_overlay(
            session,
            storage,
            body.count(_capped(request, MAX_OVERLAY_UNPACKED_BYTES)),
            owner_id=principal.user_id,
            label=label,
            key_prefix=services.settings.identity.api_key_prefix,
            allow=allow or (),
        )
    except _UploadTooLarge as exc:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail=str(exc)
        ) from exc
    except (UploadRefused, TooLarge) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    await record_upload(
        session,
        principal.user_id,
        LocalTransfer.SKILL_OVERLAY_PUSH,
        row.overlay_id,
        body.received,
    )
    await session.commit()
    return SkillOverlayRead.model_validate(row)


@router.get(
    "",
    response_model=list[SkillOverlayRead],
    summary="The caller's skill overlays, newest first",
)
async def list_overlays(
    principal: CurrentUser,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[SkillOverlayRead]:
    """Only the caller's own overlays; an admin lists theirs too."""
    rows = await list_skill_overlays(session, principal, limit=limit)
    return [SkillOverlayRead.model_validate(row) for row in rows]


@router.get(
    "/{overlay_id}",
    response_model=SkillOverlayRead,
    summary="One skill overlay",
)
async def read_overlay(
    principal: CurrentUser, session: DbSession, overlay_id: UUID
) -> SkillOverlayRead:
    """Private refinements stay owner-only; ordinary uploads retain admin access."""
    try:
        row = await load_skill_overlay(session, principal, overlay_id)
    except SkillOverlayNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    return SkillOverlayRead.model_validate(row)
