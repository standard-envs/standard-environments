"""Live workflow runs sent by a user's own agents; a workflow is a trace folder."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import PurePosixPath
from typing import Annotated, Any, cast
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import iterate_in_threadpool

from ge_api.db.session import get_sessionmaker
from ge_api.db.tables import TraceFolder, TraceRun
from ge_api.deps import (
    ApiConfig,
    CoreServices,
    CurrentUser,
    DbSession,
    Refinement,
    SessionUser,
    Storage,
    WorkflowTraceStore,
    get_services,
    presented_api_key,
)
from ge_api.services import trace_ingest, trace_reads
from ge_api.services.api_keys import key_opens_workflow
from ge_api.services.data_removals import kept_workflows, remove_now
from ge_api.services.local_transfer import (
    PAYMENT_REQUIRED,
    LocalTransfer,
    paid_download,
)
from ge_api.services.refinement_claim import OwnedWorkflows
from ge_api.services.refinement_roles import RefinementRefused
from ge_api.services.refinement_service import UNAVAILABLE
from ge_api.services.repo_sources import RepoSourceNotFound
from ge_api.services.run_end_calls import (
    EventRefused,
    RunEndedEvent,
    is_event,
    log_refusal,
    read_event,
    read_object,
)
from ge_api.services.task_qa_commands import command_listener_available
from ge_api.services.trace_ingest import (
    BatchReceipt,
    BatchRefused,
    EndReceipt,
    RunEnd,
    SessionBatch,
)
from ge_api.services.trace_ingest import (
    Lane as TraceLane,
)
from ge_api.services.trace_reads import (
    WorkflowLanesRead,
    WorkflowRunDetailRead,
    WorkflowRunsRead,
    WorkflowSessionRead,
)
from ge_api.services.traces import (
    TraceNotFound,
    TraceServiceUnavailable,
    require_owned_folder,
)
from ge_api.services.traces import (
    delete_workflow_lane as remove_workflow_lane,
)
from ge_api.services.transfer_metering import MeteredStreamingResponse
from ge_api.services.trial_stream import (
    open_trial_stream_wakes,
    reauthenticate_stream,
)
from ge_api.services.workflow_archive import (
    RunArchive,
    RunArchiveResponse,
    WorkflowArchive,
    WorkflowArchiveResponse,
    prepare_archive_traces,
    read_ended_sessions,
    read_uploads,
)
from ge_api.services.workflow_repositories import (
    TargetLane,
    WorkflowRepositoryRead,
    WorkflowRepositoryWrite,
    link_workflow_repository,
    unlink_workflow_repository,
)
from ge_core.gcp_batch.objects import NamedObjectMissing, WorkflowSaveStore
from ge_core.live_relay import LiveRelayReader, workflow_prefix, workflow_run_prefix
from ge_core.live_trajectory import MAX_LIVE_STREAM_BYTES
from ge_core.ports.identity import Principal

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


class WorkflowConnectionRead(BaseModel):
    """The workflow a key belongs to, proved before `se workflow connect` saves."""

    workflow_id: UUID
    name: str


class KeptWorkflowRead(BaseModel):
    """A workflow its owner deleted, and when it is removed for good."""

    model_config = ConfigDict(from_attributes=True)

    workflow_id: UUID
    name: str
    remove_at: datetime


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


@contextmanager
def batch_answers() -> Iterator[None]:
    """Answer each reason why a batch isn't stored, but for a workflow that is gone."""
    try:
        yield
    except ValidationError as exc:
        # Without the input: the shared 422 handler would decode it, and it may not be
        # UTF-8.
        errors = exc.errors(include_context=False, include_input=False)
        raise RequestValidationError(errors) from exc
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
    except trace_ingest.StoreUnavailable as exc:
        logger.warning("live batch store failed: %r", exc.__cause__)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "the batch cannot be stored now; send it again",
        ) from exc


async def batch_body(request: Request) -> bytes:
    """The request body, refused with 413 past what a live reader takes as one batch."""
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_LIVE_STREAM_BYTES:
            raise _too_large()
        chunks.append(chunk)
    return b"".join(chunks)


# Before `/{workflow_id}`, which would take `kept` for an id.
@router.get(
    "/kept",
    response_model=list[KeptWorkflowRead],
    summary="The caller's deleted workflows that are still kept",
)
async def list_kept_workflows(
    principal: CurrentUser, session: DbSession
) -> list[KeptWorkflowRead]:
    """The last one deleted first, each with the time its removal is due."""
    return [
        KeptWorkflowRead.model_validate(kept)
        for kept in await kept_workflows(session, principal.user_id)
    ]


@router.delete(
    "/{workflow_id}/kept",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={404: {"description": "Not a workflow the caller deleted"}},
    summary="Remove the caller's deleted workflow now instead of on its date",
)
async def remove_kept_workflow(
    workflow_id: UUID, principal: CurrentUser, session: DbSession
) -> None:
    """Its traces go within minutes. What the refinement service holds goes once its
    jobs have ended, at least an hour after they stopped."""
    if not await remove_now(session, principal.user_id, workflow_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workflow not found")
    await session.commit()


@router.get(
    "/{workflow_id}",
    response_model=WorkflowConnectionRead,
    responses=_REFUSALS,
    summary="Verify a workflow API key and return its workflow's id and name",
)
async def check_workflow_connection(
    workflow_id: UUID,
    request: Request,
    _principal: CurrentUser,
    session: DbSession,
) -> WorkflowConnectionRead:
    """Prove the request's SE key belongs to this workflow and return its name."""
    await _require_workflow_key(session, request, workflow_id)
    name = await session.scalar(
        sa.select(TraceFolder.name).where(TraceFolder.folder_id == workflow_id)
    )
    if name is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, _NOT_THIS_WORKFLOW)
    return WorkflowConnectionRead(workflow_id=workflow_id, name=name)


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
    body = await batch_body(request)
    try:
        with batch_answers():
            batch = await asyncio.to_thread(SessionBatch.model_validate_json, body)
            return await trace_ingest.add_batch(
                sessions,
                store,
                workflow_id,
                batch,
                n_bytes=len(body),
                se_key_prefix=prefix,
            )
    except trace_ingest.WorkflowGone as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, _NOT_THIS_WORKFLOW) from exc


def _end_schema(model: type[BaseModel]) -> dict[str, Any]:
    """Reference the outcome schemas already published by the run reads."""
    schema = model.model_json_schema(ref_template="#/components/schemas/{model}")
    schema.pop("$defs", None)
    return schema


@router.post(
    "/{workflow_id}/end",
    response_model=EndReceipt,
    responses=_REFUSALS
    | {
        404: {"description": "No such run or session"},
        422: {
            "description": "Not a body this route takes. For an event, or a body that "
            "is not a JSON object, `detail` has a `code` and a `message`"
        },
    },
    openapi_extra={
        "requestBody": {
            "content": {
                "application/json": {
                    "schema": {
                        "anyOf": [
                            _end_schema(model) for model in (RunEndedEvent, RunEnd)
                        ]
                    }
                }
            },
            "required": True,
        }
    },
    summary="End a live run, or one session of it, or say that a run has ended",
)
async def end_workflow_run(
    workflow_id: UUID, request: Request, principal: CurrentUser
) -> EndReceipt:
    """End a run, or one session of it, once; with `type` and `version`, also keep the
    owner's event that it ended. Takes the workflow's key, or its owner signed in."""
    sessions = getattr(request.app.state, "sessionmaker", None) or get_sessionmaker()
    prefix = None
    # The caller is settled before the body is read, on a connection given back at once.
    async with sessions() as session:
        if presented_api_key(request) is not None:
            prefix = await _require_workflow_key(session, request, workflow_id)
        elif principal.user_id != await session.scalar(
            sa.select(TraceFolder.owner_id).where(TraceFolder.folder_id == workflow_id)
        ):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Run not found")
    body = await request.body()
    try:
        sent = read_object(request.headers.get("content-type", ""), body)
        named = read_event(sent) if is_event(sent) else _plain_end(sent)
        try:
            async with sessions.begin() as session:
                return await _end(session, workflow_id, named, prefix)
        except trace_ingest.RunNotFound as exc:
            if isinstance(named, RunEndedEvent):
                raise EventRefused("unknown_run") from exc
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Run not found") from exc
    except EventRefused as exc:
        if prefix is not None:
            # If this fails the answer is a 5xx: sent again, the call is in the log.
            await log_refusal(sessions, workflow_id, exc)
        raise HTTPException(
            status.HTTP_404_NOT_FOUND
            if exc.code == "unknown_run"
            else status.HTTP_422_UNPROCESSABLE_CONTENT,
            {"code": exc.code, "message": exc.message},
        ) from exc


def _plain_end(sent: dict[str, Any]) -> RunEnd:
    """The end that is no event, refused as FastAPI refuses a body."""
    try:
        return RunEnd.model_validate(sent)
    except ValidationError as exc:
        errors = exc.errors(include_context=False, include_input=False)
        raise RequestValidationError(
            [error | {"loc": ("body", *error["loc"])} for error in errors]
        ) from exc


async def _end(
    session: AsyncSession,
    workflow_id: UUID,
    named: RunEnd | RunEndedEvent,
    prefix: str | None,
) -> EndReceipt:
    """End what *named* names, and keep the run's event when it is one."""
    if isinstance(named, RunEndedEvent):
        return await trace_ingest.end_run(
            session,
            workflow_id,
            named.run,
            lane=named.lane,
            event=True,
            se_key_prefix=prefix,
            outcomes=named.outcomes,
        )
    return await trace_ingest.end_run(
        session,
        workflow_id,
        named.run,
        lane=named.lane,
        cli=named.cli,
        cli_session_id=named.session,
        outcomes=named.outcomes,
    )


@router.put(
    "/{workflow_id}/repository",
    response_model=WorkflowRepositoryRead,
    responses={
        404: {"description": "Not the caller's workflow or repository"},
        409: {"description": "The targeted lane is currently being deleted"},
    },
    summary="Link the caller's workflow or lane to a connected repository and folder",
)
async def put_workflow_repository(
    workflow_id: UUID,
    body: WorkflowRepositoryWrite,
    principal: CurrentUser,
    session: DbSession,
    lane: Annotated[TargetLane, Query()] = "",
) -> WorkflowRepositoryRead:
    """Replaces an earlier link. GitHub is not asked, so a folder that is not there is
    found when a refinement round starts."""
    try:
        link = await link_workflow_repository(
            session, principal, workflow_id, body, lane=lane
        )
    except TraceNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workflow not found") from exc
    except RepoSourceNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except RefinementRefused as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    await session.commit()
    return link


@router.delete(
    "/{workflow_id}/repository",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={404: {"description": "Not the caller's workflow"}},
    summary="Unlink the caller's workflow or lane from its repository",
)
async def delete_workflow_repository(
    workflow_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    lane: Annotated[TargetLane, Query()] = "",
) -> None:
    """Clear one scope's link and leave its repository connected."""
    try:
        await unlink_workflow_repository(session, principal, workflow_id, lane=lane)
    except TraceNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workflow not found") from exc
    await session.commit()


class _WorkflowEventStreamResponse(StreamingResponse):
    """Server-sent events response whose OpenAPI media type is `text/event-stream`."""

    media_type = "text/event-stream"


def _sse(event: str, data: dict[str, Any], *, event_id: int | None = None) -> str:
    """Format one server-sent event frame with optional `id:` and JSON `data:`."""
    prefix = f"id: {event_id}\n" if event_id is not None else ""
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return f"{prefix}event: {event}\ndata: {payload}\n\n"


@router.get(
    "/{workflow_id}/runs",
    response_model=WorkflowRunsRead,
    responses={404: {"description": "Workflow not found"}},
    summary="List a workflow's live runs, newest start first",
)
async def list_workflow_runs(
    workflow_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    # Review note (#4299): no upper cap on `limit` (CLAUDE.md Code rule 12 forbids
    # caps with no measured incident); the route cursor-pages with default 50.
    limit: Annotated[int, Query(ge=1)] = 50,
    before: Annotated[UUID | None, Query()] = None,
    lane: Annotated[str | None, Query()] = None,
) -> WorkflowRunsRead:
    """Return a page of runs for a workflow the caller owns or has a share on."""
    try:
        runs = await trace_reads.list_workflow_runs(
            session, principal, workflow_id, limit=limit, before=before, lane=lane
        )
    except TraceNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workflow not found") from exc
    return WorkflowRunsRead(runs=runs)


@router.get(
    "/{workflow_id}/lanes",
    response_model=WorkflowLanesRead,
    responses={404: {"description": "Workflow not found"}},
    summary="List a workflow's lanes, each with its run count and newest run",
)
async def list_workflow_lanes(
    workflow_id: UUID, principal: CurrentUser, session: DbSession
) -> WorkflowLanesRead:
    """Every lane with a run, with the runs list's access rule and 404."""
    try:
        lanes = await trace_reads.list_workflow_lanes(session, principal, workflow_id)
    except TraceNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workflow not found") from exc
    return WorkflowLanesRead(lanes=lanes)


def _service_lane_state(
    document: dict[str, Any], workflow_id: UUID, lane: str
) -> tuple[bool, list[str]]:
    """Whether *document* holds *lane* and every hosted round ID targeting it."""
    wf_id = str(workflow_id)
    has_lane = any(
        isinstance(item, dict)
        and item.get("workflow") == wf_id
        and item.get("name") == lane
        for item in document.get("lanes") or []
    ) or any(
        isinstance(item, dict)
        and item.get("workflow") == wf_id
        and item.get("lane") == lane
        for item in document.get("runs") or []
    )
    rounds: list[str] = []
    for item in document.get("rounds") or []:
        if not isinstance(item, dict) or item.get("workflow") != wf_id:
            continue
        matches = item.get("lane") == lane or any(
            isinstance(src, dict) and src.get("lane") == lane
            for src in item.get("sources") or []
        )
        if matches:
            has_lane = True
            if isinstance(item.get("id"), str):
                rounds.append(item["id"])
    return has_lane, rounds


@router.delete(
    "/{workflow_id}/lanes",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        404: {"description": "Workflow not found"},
        503: {"description": "Refinement is unavailable"},
    },
    summary="Delete one lane of the caller's workflow",
)
async def delete_workflow_lane(
    workflow_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    config: ApiConfig,
    refinement: Refinement,
    lane: Annotated[TraceLane, Query()],
) -> None:
    """Delete the lane's runs, saved config and, when configured, refinement state."""
    refinement_configured = bool(config.refinement_service_url)
    service_has_lane: bool | None = False
    affected_rounds: list[str] = []
    if refinement_configured:
        owned = await session.scalar(
            sa.select(TraceFolder.folder_id).where(
                TraceFolder.folder_id == workflow_id,
                TraceFolder.owner_id == principal.user_id,
            )
        )
        # Release the DB connection before querying the refinement service.
        await session.commit()
        if owned is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Workflow not found")
        try:
            # Review, shown invalid: reading service state before inserting a removal
            # prevents unbounded rows on nonexistent lanes; a concurrent create on one
            # linearizes after delete, matching delete_trace_folder.
            document = await refinement.read(
                principal.user_id,
                OwnedWorkflows(principal.user_id, (workflow_id,)),
                f"/v1/workflows/{workflow_id}",
            )
        except HTTPException as exc:
            if exc.status_code != status.HTTP_503_SERVICE_UNAVAILABLE:
                raise
            service_has_lane = None
        else:
            service_has_lane, affected_rounds = _service_lane_state(
                document, workflow_id, lane
            )
    try:
        await remove_workflow_lane(
            session,
            principal,
            workflow_id,
            lane,
            refinement_configured=refinement_configured,
            service_has_lane=service_has_lane,
            affected_rounds=affected_rounds,
        )
    except TraceNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workflow not found") from exc
    except TraceServiceUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, UNAVAILABLE) from exc
    await session.commit()


@router.get(
    "/{workflow_id}/runs/{run_id}",
    response_model=WorkflowRunDetailRead,
    responses={404: {"description": "Run not found"}},
    summary="Read one live workflow run and its sessions",
)
async def get_workflow_run(
    workflow_id: UUID,
    run_id: UUID,
    principal: CurrentUser,
    session: DbSession,
) -> WorkflowRunDetailRead:
    """Return sessions oldest first and agents in order of their first session."""
    try:
        return await trace_reads.read_workflow_run(
            session, principal, workflow_id, run_id
        )
    except TraceNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Run not found") from exc


def _saved_file_path(path: str) -> bool:
    """Accept the manifest or one canonical ATIF path within this run."""
    if path == "run.json":
        return True
    parts = PurePosixPath(path).parts
    return (
        len(parts) == 3
        and parts[0] == "atif"
        and str(PurePosixPath(path)) == path
        and all(part not in {".", ".."} for part in parts)
        and "\\" not in path
        and "\x00" not in path
    )


@router.get(
    "/{workflow_id}/runs/{run_id}/files/{path:path}",
    response_class=StreamingResponse,
    responses={402: PAYMENT_REQUIRED},
    summary="Download a file from an ended workflow run",
)
async def download_workflow_run_file(
    workflow_id: UUID,
    run_id: UUID,
    path: str,
    principal: CurrentUser,
    session: DbSession,
    store: WorkflowTraceStore,
) -> StreamingResponse:
    """Stream run.json or an ATIF file in the run's folder to an authorized reader."""
    try:
        run = await trace_reads.resolve_saved_run(
            session, principal, workflow_id, run_id
        )
    except TraceNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Run not found") from exc
    if run.ended_at is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "run has not ended")
    if not _saved_file_path(path):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such file")
    transfer = await paid_download(
        session, principal.user_id, LocalTransfer.WORKFLOW_DOWNLOAD, run_id
    )
    prefix = workflow_run_prefix(run.owner_id, workflow_id, run.lane, run.folder)
    await session.commit()
    await session.close()
    try:
        handle = await asyncio.to_thread(
            cast(WorkflowSaveStore, store).open_read, prefix + path
        )
    except NamedObjectMissing as exc:
        if path == "run.json":
            raise HTTPException(status.HTTP_409_CONFLICT, "run not saved") from exc
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such file") from exc

    def chunks() -> Iterator[bytes]:
        """Read and close the file without blocking the event loop."""
        with handle:
            yield from iter(lambda: handle.read(1024 * 1024), b"")

    return MeteredStreamingResponse(
        iterate_in_threadpool(chunks()),
        transfer=transfer,
        media_type="application/octet-stream",
        headers={"Cache-Control": "private, no-store", "Vary": "X-Dev-User"},
    )


@router.get(
    "/{workflow_id}/archive",
    response_class=StreamingResponse,
    responses={
        404: {"description": "Not a workflow of the caller's own"},
        503: {"description": "Refinement is unavailable"},
    },
    summary="Download everything kept of a workflow, as one .zip",
)
async def download_workflow(
    workflow_id: UUID,
    principal: SessionUser,
    session: DbSession,
    store: WorkflowTraceStore,
    storage: Storage,
    config: ApiConfig,
    refinement: Refinement,
) -> StreamingResponse:
    """Its owner only: the runs' traces, the uploads and what the refinement service
    holds, zipped as it is sent. Free, stored nowhere, and whole or broken off."""
    try:
        folder = await require_owned_folder(session, principal, workflow_id)
    except TraceNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workflow not found") from exc
    owner, name = principal.user_id, folder.name
    uploads = await read_uploads(session, workflow_id)
    ended_sessions = await read_ended_sessions(session, workflow_id)
    # Authorized: release the pooled connection before opening a long download.
    await session.commit()
    await session.close()
    prefix = workflow_prefix(owner, workflow_id)
    # Review note: every name is read before the first byte on purpose, so a bucket that
    # can't be read is a plain error, not a zip that breaks off. No credit is asked and
    # no bytes are counted: the product's owner decided it is free (ADR-0048).
    traces, listed = await prepare_archive_traces(store, prefix, ended_sessions)
    refined = bool(config.refinement_service_url)
    archive = WorkflowArchive(
        workflow_id,
        name,
        prefix,
        traces,
        uploads,
        refined,
        await refinement.archive(OwnedWorkflows(owner, (workflow_id,)))
        if refined
        else None,
        listed=listed,
    )
    return WorkflowArchiveResponse(archive, cast(WorkflowSaveStore, store), storage)


@router.get(
    "/{workflow_id}/runs/{run_id}/archive",
    response_class=StreamingResponse,
    responses={404: {"description": "Not a run of a workflow the caller owns"}},
    summary="Download one workflow run, as one .zip",
)
async def download_workflow_run(
    workflow_id: UUID,
    run_id: UUID,
    principal: SessionUser,
    session: DbSession,
    store: WorkflowTraceStore,
) -> StreamingResponse:
    """Owner only: stream one run's files as a zip, skipping covered `live/` batches."""
    try:
        folder = await require_owned_folder(session, principal, workflow_id)
    except TraceNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workflow not found") from exc
    run = await session.scalar(
        sa.select(TraceRun).where(
            TraceRun.workflow_id == workflow_id,
            TraceRun.run_id == run_id,
        )
    )
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Run not found")
    owner, workflow_name = principal.user_id, folder.name
    lane, run_folder, run_name = run.lane, run.folder, run.name
    ended_sessions = await read_ended_sessions(session, workflow_id, run_id=run_id)
    # Release the pooled DB connection before listing and streaming the zip.
    await session.commit()
    await session.close()
    wf_prefix = workflow_prefix(owner, workflow_id)
    run_prefix = workflow_run_prefix(owner, workflow_id, lane, run_folder)
    run_rel = f"{lane}/{run_folder}/"
    kept, wf_listed = await prepare_archive_traces(
        store, wf_prefix, ended_sessions, scope_prefix=run_prefix
    )
    traces = [name.removeprefix(run_rel) for name in kept]
    listed = (
        {name.removeprefix(run_rel): entry for name, entry in wf_listed.items()}
        if wf_listed is not None
        else None
    )
    archive = RunArchive(
        run_id,
        workflow_id,
        workflow_name,
        lane,
        run_folder,
        run_name,
        run_prefix,
        traces,
        listed=listed,
    )
    return RunArchiveResponse(archive, cast(WorkflowSaveStore, store))


@router.get(
    "/{workflow_id}/sessions/{session_id}/stream",
    response_class=_WorkflowEventStreamResponse,
    responses={
        404: {"description": "Session not found"},
        503: {"description": "Live listener reconnecting"},
    },
    summary="Stream live ATIF steps and state for one workflow session",
)
async def stream_workflow_session(
    workflow_id: UUID,
    session_id: UUID,
    request: Request,
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    store: WorkflowTraceStore,
) -> StreamingResponse:
    """Stream `step` and `state` SSE frames from stored batches, woken by database
    notices with no polling; stays open past session end so late batches arrive."""
    if not command_listener_available(request):
        # Review note (#4299): refused before any read, matching trials.py, so a
        # disconnected listener never opens a stream that cannot hear revocations.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Command listener reconnecting",
        )
    resolved = await trace_reads.resolve_workflow_session_stream(
        session, principal, workflow_id, session_id
    )
    if resolved is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    # Release the request's database connection before holding a long-lived stream.
    await session.close()
    sessions = getattr(request.app.state, "sessionmaker", None) or get_sessionmaker()
    headers = dict(request.headers)
    try:
        cursor = max(int(request.headers.get("last-event-id", "0")), 0)
    except ValueError:
        cursor = 0

    async def reauthenticate() -> Principal | None:
        """Revalidate the presented credential for the original caller."""
        return await reauthenticate_stream(
            services.identity, headers, principal.user_id
        )

    async def events() -> AsyncIterator[str]:
        """Catch up across stored pages, reauthorize per page, then await wakes."""
        shutdown = getattr(request.app.state, "stream_shutdown", None)
        if shutdown is not None and shutdown.is_set():
            return
        nonlocal cursor
        sequence = 0
        previous_state: WorkflowSessionRead | None = None
        # Review note (#4299): no per-user stream cap (CLAUDE.md Code rules 12, 14;
        # live.py); no stream exhaustion incident has been measured.
        reader = LiveRelayReader(store, prefix=resolved.live_prefix())
        subjects = (
            f"trace_session:{session_id}",
            f"trace_run:{resolved.run_id}",
            f"trace_folder:{workflow_id}",
        )
        with open_trial_stream_wakes(request, subjects) as wakes:
            wakes.identify({f"user:{principal.user_id}"})
            while True:
                # Clear before reads so any notice landing mid-read survives to wait.
                wakes.data.clear()
                steps, reached = await reader.steps(
                    str(session_id), after_sequence=sequence, after_step=cursor
                )
                # Ignore `reader.restarted` (step ids never restart); stop on stalls.
                stalled = reader.stalled_at is not None
                advanced, sequence = reached > sequence and not stalled, reached
                # Re-verify credential and folder access after async storage I/O and
                # again if an auth hint lands during the DB read, before yielding.
                wakes.take_hint()
                current_principal = await reauthenticate()
                if current_principal is None:
                    return
                async with sessions() as read_session:
                    state = await trace_reads.read_workflow_session(
                        read_session, current_principal, workflow_id, session_id
                    )
                if state is None:
                    return
                if wakes.take_hint():
                    current_principal = await reauthenticate()
                    if current_principal is None:
                        return
                    async with sessions() as read_session:
                        state = await trace_reads.read_workflow_session(
                            read_session, current_principal, workflow_id, session_id
                        )
                    if state is None:
                        return
                for step in steps:
                    step_id = step.get("step_id")
                    if type(step_id) is not int or step_id <= cursor:
                        continue
                    cursor = step_id
                    yield _sse("step", step, event_id=cursor)
                if state != previous_state:
                    yield _sse("state", state.model_dump(mode="json"))
                    previous_state = state
                if await request.is_disconnected() or wakes.shutting_down():
                    return
                if not wakes.listening():
                    return
                if not advanced:
                    async for frame in wakes.keepalive():
                        yield frame
                    if await request.is_disconnected() or wakes.shutting_down():
                        return

    return _WorkflowEventStreamResponse(
        events(),
        headers={
            "Cache-Control": "private, no-store",
            "Vary": "X-Dev-User",
            "X-Accel-Buffering": "no",
        },
    )
