"""Live workflow runs sent by a user's own agents; a workflow is a trace folder."""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.session import get_sessionmaker
from ge_api.db.tables import TraceFolder
from ge_api.deps import (
    CurrentUser,
    DbSession,
    WorkflowTraceStore,
    get_services,
    presented_api_key,
)
from ge_api.services import trace_ingest
from ge_api.services.api_keys import key_opens_workflow
from ge_api.services.trace_ingest import (
    BatchReceipt,
    BatchRefused,
    EndReceipt,
    RunEnd,
    SessionBatch,
)
from ge_core.live_trajectory import MAX_LIVE_STREAM_BYTES

router = APIRouter(prefix="/workflows", tags=["workflows"])
logger = logging.getLogger(__name__)

_NOT_THIS_WORKFLOW = "this key does not belong to this workflow"


class BatchRefusal(BaseModel):
    """Why a batch does not follow, and the counters to resume from."""

    code: str
    message: str
    last_batch: int
    last_step_id: int


class BatchRefusalRead(BaseModel):
    """The 409 body of a batch that leaves a gap."""

    detail: BatchRefusal


_REFUSALS: dict[int | str, dict[str, Any]] = {
    403: {"description": "The key belongs to no workflow, or to another one"},
}


async def _require_workflow_key(
    session: AsyncSession, request: Request, workflow_id: UUID
) -> str:
    """The public prefix of the request's key, refused with 403 unless the key is
    mapped to this workflow; the answer is the same when no such workflow exists."""
    key = presented_api_key(request)
    key_prefix = get_services(request).settings.identity.api_key_prefix
    prefix = (
        await key_opens_workflow(session, key, key_prefix, workflow_id) if key else None
    )
    if prefix is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, _NOT_THIS_WORKFLOW)
    return prefix


def _too_large() -> HTTPException:
    """The 413 for a batch over the live reader's limit, as sent or once masked."""
    return HTTPException(
        status.HTTP_413_CONTENT_TOO_LARGE,
        f"a batch is at most {MAX_LIVE_STREAM_BYTES} bytes, also once masked",
    )


async def _batch_body(request: Request) -> bytes:
    """The request body, refused with 413 past what a live reader takes as one batch."""
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_LIVE_STREAM_BYTES:
            raise _too_large()
        chunks.append(chunk)
    return b"".join(chunks)


@router.post(
    "/{workflow_id}/batches",
    response_model=BatchReceipt,
    responses=_REFUSALS
    | {
        409: {"model": BatchRefusalRead, "description": "The batch leaves a gap"},
        413: {"description": "The batch is too large, as sent or once masked"},
        422: {"description": "The body is not a batch"},
        503: {"description": "The batch cannot be stored now; send it again"},
    },
    openapi_extra={
        "requestBody": {
            "content": {
                "application/json": {
                    "schema": SessionBatch.model_json_schema(
                        ref_template="#/components/schemas/{model}"
                    )
                }
            },
            "required": True,
        }
    },
    summary="Send one numbered batch of a live session's steps",
)
async def send_batch(
    workflow_id: UUID,
    request: Request,
    _principal: CurrentUser,
    store: WorkflowTraceStore,
) -> BatchReceipt:
    """Store the batch after the last one; the same number twice changes nothing.

    Takes an SE key made for this workflow; a first batch makes the run and session."""
    sessions = getattr(request.app.state, "sessionmaker", None) or get_sessionmaker()
    # The key is settled before the body is read, on a connection given back at once.
    async with sessions() as session:
        prefix = await _require_workflow_key(session, request, workflow_id)
    body = await _batch_body(request)
    try:
        batch = await asyncio.to_thread(SessionBatch.model_validate_json, body)
    except ValidationError as exc:
        # Without the input: the shared 422 handler would decode it, and it may not be
        # UTF-8.
        errors = exc.errors(include_context=False, include_input=False)
        raise RequestValidationError(errors) from exc
    try:
        return await trace_ingest.add_batch(
            sessions,
            store,
            workflow_id,
            batch,
            n_bytes=len(body),
            se_key_prefix=prefix,
        )
    except trace_ingest.BatchTooLarge as exc:
        raise _too_large() from exc
    except BatchRefused as exc:
        refusal = BatchRefusal(
            code=exc.code,
            message=str(exc),
            last_batch=exc.last_batch,
            last_step_id=exc.last_step_id,
        )
        raise HTTPException(status.HTTP_409_CONFLICT, refusal.model_dump()) from exc
    except trace_ingest.WorkflowGone as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, _NOT_THIS_WORKFLOW) from exc
    except trace_ingest.StoreUnavailable as exc:
        logger.warning("live batch store failed: %r", exc.__cause__)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "the batch cannot be stored now; send it again",
        ) from exc


@router.post(
    "/{workflow_id}/end",
    response_model=EndReceipt,
    responses=_REFUSALS | {404: {"description": "No such run or session"}},
    summary="End a live run, or one session of it",
)
async def end_workflow_run(
    workflow_id: UUID,
    body: RunEnd,
    request: Request,
    principal: CurrentUser,
    session: DbSession,
) -> EndReceipt:
    """End the run and its open sessions, or the one session named; ending twice
    returns the first time. Takes the workflow's key, or its owner signed in."""
    if presented_api_key(request) is not None:
        await _require_workflow_key(session, request, workflow_id)
    elif principal.user_id != await session.scalar(
        sa.select(TraceFolder.owner_id).where(TraceFolder.folder_id == workflow_id)
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Run not found")
    try:
        return await trace_ingest.end_run(
            session,
            workflow_id,
            body.run,
            lane=body.lane,
            cli=body.cli,
            cli_session_id=body.session,
        )
    except trace_ingest.RunNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Run not found") from exc
