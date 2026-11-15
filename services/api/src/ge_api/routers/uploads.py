"""Task uploads straight to object storage: list the files, send the missing ones to
their signed targets, finalize. No file's bytes pass through the web tier."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response, status

from ge_api.deps import (
    Contributor,
    CoreServices,
    DbSession,
    Storage,
    TargetSlot,
    UploadSlot,
)
from ge_api.routers.bundles import ingest_refusals, ingest_response
from ge_api.schemas import (
    BundleIngestResponse,
    UploadSessionCreate,
    UploadSessionRead,
    UploadTargetPage,
)
from ge_api.services.bundle_stream import staged_upload
from ge_api.services.upload_sessions import (
    TARGET_PAGE,
    UploadSessionLimit,
    UploadSessionNotFound,
    close_session,
    finalize,
    keeping_active,
    needed_file,
    open_session,
    upload_targets,
)
from ge_core.bundle import MAX_BUNDLE_ENTRIES

router = APIRouter(prefix="/uploads", tags=["bundles"])

_REFUSALS = {
    404: "No open upload of the caller's has this id",
    409: "The task's org or its open draft refuses the push",
    429: "Too many uploads open, in flight or opened this hour; retry after the "
    "stated seconds",
}


def _refusals(*codes: int) -> dict[int | str, dict[str, Any]]:
    """The route's refusals for its OpenAPI entry, each a `detail` string; a 422 is
    left as documented, since it is that or a validation error's list."""
    detail = {
        "type": "object",
        "properties": {"detail": {"type": "string"}},
        "required": ["detail"],
    }
    return {
        code: {
            "description": _REFUSALS[code],
            "content": {"application/json": {"schema": detail}},
        }
        for code in codes
    }


@contextmanager
def _session_errors() -> Iterator[None]:
    """A missing or replaced session as 404, and a cap on opening one as 429."""
    try:
        yield
    except UploadSessionNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except UploadSessionLimit as exc:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            str(exc),
            headers={"Retry-After": str(exc.retry_after)},
        ) from exc


@router.post(
    "",
    response_model=UploadSessionRead,
    status_code=status.HTTP_201_CREATED,
    summary="Open a task upload from its file list",
    responses=_refusals(429),
)
async def create_upload(
    body: UploadSessionCreate,
    principal: Contributor,
    session: DbSession,
    storage: Storage,
    _slot: UploadSlot,
) -> UploadSessionRead:
    """Check the list against the bundle caps and record which files must be sent:
    every one the caller's own versions of the task do not already hold."""
    with _session_errors(), ingest_refusals():
        return await open_session(session, storage, principal, body)


@router.get(
    "/{session_id}/targets",
    response_model=UploadTargetPage,
    summary="Where to send the upload's missing files",
    responses=_refusals(404, 429),
)
async def list_targets(
    session_id: UUID,
    principal: Contributor,
    session: DbSession,
    storage: Storage,
    _slot: TargetSlot,
    start: Annotated[int, Query(ge=0, le=MAX_BUNDLE_ENTRIES)] = 0,
    limit: Annotated[int, Query(ge=1, le=TARGET_PAGE)] = TARGET_PAGE,
) -> UploadTargetPage:
    """Signed storage PUT URLs, or API PUT paths on a store that signs nothing."""
    with _session_errors():
        return await upload_targets(
            session, storage, principal, session_id, start=start, limit=limit
        )


@router.put(
    "/{session_id}/files/{ordinal}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Send one file through the API, where the store signs no upload URL",
    responses=_refusals(404, 429),
)
async def put_upload_file(
    session_id: UUID,
    ordinal: Annotated[int, Path(ge=0, le=MAX_BUNDLE_ENTRIES)],
    request: Request,
    principal: Contributor,
    session: DbSession,
    storage: Storage,
    _slot: UploadSlot,
) -> Response:
    """Stream the body to the file's staging object; a store that signs uploads
    refuses this, so on GCS no file's bytes reach the API."""
    with _session_errors(), ingest_refusals():
        name, size = await needed_file(session, storage, principal, session_id, ordinal)
        await session.commit()
        body = keeping_active(session, session_id, request.stream())
        await staged_upload(storage, name, body, size=size)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{session_id}/finalize",
    response_model=BundleIngestResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Verify the upload's files and index the task",
    responses={
        200: {
            "model": BundleIngestResponse,
            "description": "Already finalized: the same task again",
        },
        **_refusals(404, 409, 429),
    },
)
async def finalize_upload(
    session_id: UUID,
    principal: Contributor,
    session: DbSession,
    storage: Storage,
    services: CoreServices,
    response: Response,
    _slot: UploadSlot,
) -> BundleIngestResponse:
    """Read each file back against its listed sha256 and size, run the credential
    check, publish and index; a repeat answers with the same task (200)."""
    with _session_errors(), ingest_refusals():
        result = await finalize(
            session,
            storage,
            principal,
            session_id,
            key_prefix=services.settings.identity.api_key_prefix,
        )
    if not result.created:
        response.status_code = status.HTTP_200_OK
    return await ingest_response(session, result, principal)


@router.delete(
    "/{session_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Cancel an open upload, freeing its slot",
    responses=_refusals(404),
)
async def cancel_upload(
    session_id: UUID, principal: Contributor, session: DbSession, storage: Storage
) -> Response:
    """End the caller's open session and delete its staged files, which `se push`
    does when a push fails; a finalized or unknown one reads as not found."""
    with _session_errors():
        await close_session(session, storage, principal, session_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
