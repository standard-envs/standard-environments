"""Task uploads straight to object storage: list the files, send the missing ones to
their signed targets, finalize. No file's bytes pass through the web tier."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response, status

from ge_api.deps import (
    CoreServices,
    CurrentUser,
    DbSession,
    Storage,
    TargetSlot,
    UploadSlot,
)
from ge_api.routers.bundles import ingest_refusals, ingest_response
from ge_api.routers.traces import TraceGroupRead
from ge_api.schemas import (
    BundleIngestResponse,
    HistoryImportRead,
    UploadSessionCreate,
    UploadSessionRead,
    UploadTargetPage,
)
from ge_api.services import traces as trace_service
from ge_api.services.bundle_stream import staged_upload
from ge_api.services.upload_sessions import (
    TARGET_PAGE,
    TraceUploadResult,
    UploadForbidden,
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
from ge_core.ports.meter import SpendRefused

router = APIRouter(prefix="/uploads", tags=["bundles"])

_REFUSALS = {
    402: "The trace folder owner's organization has no prepaid credit left",
    403: "The caller's role may not use this upload session kind",
    404: "No open upload or owned trace folder of the caller's has this id",
    409: "The task's org or its open draft refuses the push",
    429: "Too many uploads open or in flight; retry after the stated seconds",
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
    """Map upload session role, not-found, concurrency and prepaid-credit errors to
    HTTP statuses."""
    try:
        yield
    except UploadForbidden as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    except UploadSessionNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except trace_service.TraceNotFound as exc:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, str(exc) or "Trace folder not found"
        ) from exc
    except UploadSessionLimit as exc:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            str(exc),
            headers={"Retry-After": str(exc.retry_after)},
        ) from exc
    except SpendRefused as exc:
        raise HTTPException(status.HTTP_402_PAYMENT_REQUIRED, str(exc)) from exc


@router.post(
    "",
    response_model=UploadSessionRead,
    status_code=status.HTTP_201_CREATED,
    summary="Open a task or trace-group upload from its file list",
    responses=_refusals(403, 404, 409, 429),
)
async def create_upload(
    body: UploadSessionCreate,
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    _slot: UploadSlot,
) -> UploadSessionRead:
    """Check access, layout, and bundle caps, then record which files must be sent."""
    with _session_errors(), ingest_refusals():
        return await open_session(session, storage, principal, body)


@router.get(
    "/{session_id}/targets",
    response_model=UploadTargetPage,
    summary="Where to send the upload's missing files",
    responses=_refusals(403, 404, 429),
)
async def list_targets(
    session_id: UUID,
    principal: CurrentUser,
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
    responses=_refusals(403, 404, 429),
)
async def put_upload_file(
    session_id: UUID,
    ordinal: Annotated[int, Path(ge=0, le=MAX_BUNDLE_ENTRIES)],
    request: Request,
    principal: CurrentUser,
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
    response_model=BundleIngestResponse | TraceGroupRead | HistoryImportRead,
    status_code=status.HTTP_201_CREATED,
    summary="Verify the upload's files and index the task or create the trace group",
    responses={
        200: {
            "model": BundleIngestResponse | TraceGroupRead | HistoryImportRead,
            "description": "Already finalized: the same task or trace group again",
        },
        **_refusals(402, 403, 404, 409, 429),
    },
)
async def finalize_upload(
    session_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    services: CoreServices,
    response: Response,
    _slot: UploadSlot,
) -> BundleIngestResponse | TraceGroupRead | HistoryImportRead:
    """Verify digests, publish to CAS, and index a task or create a trace group."""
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
    if isinstance(result, HistoryImportRead):
        return result
    if isinstance(result, TraceUploadResult):
        return TraceGroupRead.model_validate(result.group)
    return await ingest_response(session, result, principal, storage)


@router.delete(
    "/{session_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Cancel an open upload, freeing its slot",
    responses=_refusals(403, 404),
)
async def cancel_upload(
    session_id: UUID, principal: CurrentUser, session: DbSession, storage: Storage
) -> Response:
    """End the caller's open session and delete its staged files, which `se push`
    does when a push fails; a finalized or unknown one reads as not found."""
    with _session_errors():
        await close_session(session, storage, principal, session_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
