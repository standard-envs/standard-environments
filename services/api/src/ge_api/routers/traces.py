"""Authorized reads and owner mutations for uploaded trace folders."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from json import JSONEncoder
from typing import Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ge_api.db.tables import TraceGroupStatus, TraceLane, TraceSource
from ge_api.deps import ApiConfig, CurrentUser, DbSession, Storage
from ge_api.services import traces as trace_service
from ge_api.services.share_accounts import ShareAccountInvalid
from ge_api.services.workflow_repositories import (
    WorkflowRefinementRead,
    read_workflow_refinement,
)

router = APIRouter(tags=["traces"])


class TraceFolderRead(BaseModel):
    """The public fields of an uploaded trace folder."""

    model_config = ConfigDict(from_attributes=True)

    folder_id: UUID
    owner_id: str
    name: str
    #: Whether it keeps the sessions of everybody's refinement jobs, for the admins.
    keeps_refinement: bool
    created_at: datetime


class TraceGroupRead(BaseModel):
    """The public fields of an uploaded trace group."""

    model_config = ConfigDict(from_attributes=True)

    group_id: UUID
    folder_id: UUID
    label: str
    source: TraceSource
    status: TraceGroupStatus
    failure: str | None
    uploaded_at: datetime
    byte_count: int
    lane_count: int


class TraceLaneRead(BaseModel):
    """One public lane in a nested trace tree."""

    lane_id: UUID
    group_id: UUID
    parent_lane_id: UUID | None
    agent_id: str | None
    harness: str
    event_count: int
    started_at: datetime | None
    ended_at: datetime | None
    depth: int
    children: list[TraceLaneRead] = Field(default_factory=list)


class TraceFolderDetailRead(TraceFolderRead):
    """A folder and its uploaded group summaries."""

    groups: list[TraceGroupRead]
    #: None where the refinement service is not set up, and then pages show nothing.
    refinement: WorkflowRefinementRead | None


class TraceGroupDetailRead(TraceGroupRead):
    """A group and its parent-linked lane tree."""

    lanes: list[TraceLaneRead]


class TraceFolderNameWrite(BaseModel):
    """A folder name supplied for creation or rename."""

    model_config = ConfigDict(extra="forbid")

    # Folder writes use the shared request policy. Code rule 12 requires a measured
    # incident before adding a folder-specific length, body, rate or count limit.
    name: str

    @field_validator("name")
    @classmethod
    def trim_name(cls, value: str) -> str:
        """Store a visible folder name for both creation and rename."""
        name = value.strip()
        if not name:
            raise ValueError("folder name must not be empty")
        return name


class RefinementSessionsWrite(BaseModel):
    """Whether a workflow keeps the sessions of everybody's refinement jobs."""

    model_config = ConfigDict(extra="forbid")

    keeps: bool


class TraceFolderShareRead(BaseModel):
    """One account with read access to a workflow."""

    model_config = ConfigDict(from_attributes=True)

    user_id: str
    email: str | None
    display_name: str | None


class TraceFolderShareWrite(BaseModel):
    """The account receiving folder read access, by user id or exact email."""

    model_config = ConfigDict(extra="forbid")

    user_id: str | None = None
    email: str | None = None

    @model_validator(mode="after")
    def one_recipient(self) -> TraceFolderShareWrite:
        """Require exactly one of user_id or email."""
        if (self.user_id is None) == (self.email is None):
            raise ValueError("provide exactly one of user_id or email")
        return self


class TracePlaybackChunkRead(BaseModel):
    """One scrubbed fragment of a trace step."""

    chunk_index: int
    step_index: int
    part_index: int
    part_count: int
    content: str


class TraceLaneDisplayRead(BaseModel):
    """The scrubbed ATIF playback document and its fragments."""

    metadata: dict[str, Any]
    chunks: list[TracePlaybackChunkRead]
    total_bytes: int


def _trace_http_error(exc: Exception) -> HTTPException:
    """Map private trace service failures to stable HTTP statuses."""
    if isinstance(exc, trace_service.TraceNotFound):
        return HTTPException(status.HTTP_404_NOT_FOUND, "Trace not found")
    if isinstance(exc, trace_service.TraceConflict):
        return HTTPException(
            status.HTTP_409_CONFLICT,
            str(exc) or "Trace change conflicts",
        )
    if isinstance(exc, trace_service.TraceDisplayTooLarge):
        return HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE,
            "Trace display exceeds the playback limit",
        )
    if isinstance(exc, ShareAccountInvalid):
        return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))
    raise exc


def _lane_tree(lanes: list[TraceLane]) -> list[TraceLaneRead]:
    """Build deterministic roots while leaving orphaned and cyclic rows hidden."""
    by_id = {lane.lane_id: lane for lane in lanes}
    child_ids: dict[UUID, list[UUID]] = defaultdict(list)
    root_ids: list[UUID] = []
    for lane in lanes:
        if lane.parent_lane_id is None:
            root_ids.append(lane.lane_id)
        elif lane.parent_lane_id in by_id:
            child_ids[lane.parent_lane_id].append(lane.lane_id)

    for ids in child_ids.values():
        ids.sort()
    root_ids.sort()

    roots: list[TraceLaneRead] = []
    pending = [(lane_id, roots) for lane_id in reversed(root_ids)]
    while pending:
        lane_id, siblings = pending.pop()
        lane = by_id[lane_id]
        projected = TraceLaneRead(
            lane_id=lane.lane_id,
            group_id=lane.group_id,
            parent_lane_id=lane.parent_lane_id,
            agent_id=lane.agent_id,
            harness=lane.harness,
            event_count=lane.event_count,
            started_at=lane.started_at,
            ended_at=lane.ended_at,
            depth=lane.depth,
        )
        siblings.append(projected)
        # Each stored lane has one parent, so a cycle cannot be reached from a root.
        pending.extend(
            (child_id, projected.children) for child_id in reversed(child_ids[lane_id])
        )

    return roots


def _trace_group_json(group: TraceGroupRead, lanes: list[TraceLaneRead]) -> bytes:
    """Encode public fields and nested children without recursive serializers."""
    encoder = JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    content = bytearray(
        encoder.encode(group.model_dump(mode="json")).encode("utf-8")[:-1]
    )
    content.extend(b',"lanes":[')
    pending: list[tuple[TraceLaneRead, bool] | bytes] = [b"]}"]
    pending.extend((lanes[index], index > 0) for index in range(len(lanes) - 1, -1, -1))
    while pending:
        item = pending.pop()
        if isinstance(item, bytes):
            content.extend(item)
            continue
        lane, comma = item
        if comma:
            content.extend(b",")
        fields = lane.model_dump(mode="json", exclude={"children"})
        content.extend(encoder.encode(fields).encode("utf-8")[:-1])
        content.extend(b',"children":[')
        pending.append(b"]}")
        pending.extend(
            (lane.children[index], index > 0)
            for index in range(len(lane.children) - 1, -1, -1)
        )
    return bytes(content)


@router.get("/trace-folders", response_model=list[TraceFolderRead])
async def list_trace_folders(
    principal: CurrentUser, session: DbSession
) -> list[TraceFolderRead]:
    """List folders visible to the caller."""
    folders = await trace_service.list_trace_folders(session, principal)
    return [TraceFolderRead.model_validate(folder) for folder in folders]


@router.get("/trace-folders/{folder_id}", response_model=TraceFolderDetailRead)
async def get_trace_folder(
    principal: CurrentUser, session: DbSession, config: ApiConfig, folder_id: UUID
) -> TraceFolderDetailRead:
    """Return an authorized folder and its group summaries."""
    try:
        folder, groups = await trace_service.read_trace_folder(
            session, principal, folder_id
        )
    except trace_service.TraceNotFound as exc:
        raise _trace_http_error(exc) from exc
    return TraceFolderDetailRead(
        **TraceFolderRead.model_validate(folder).model_dump(),
        groups=[TraceGroupRead.model_validate(group) for group in groups],
        refinement=(
            await read_workflow_refinement(session, principal, folder)
            if config.refinement_service_url
            else None
        ),
    )


@router.get("/trace-groups/{group_id}", response_model=TraceGroupDetailRead)
async def get_trace_group(
    principal: CurrentUser, session: DbSession, group_id: UUID
) -> Response:
    """Return an authorized group and its nested lane tree."""
    try:
        group, lanes = await trace_service.read_trace_group(
            session, principal, group_id
        )
    except trace_service.TraceNotFound as exc:
        raise _trace_http_error(exc) from exc
    return Response(
        content=_trace_group_json(
            TraceGroupRead.model_validate(group), _lane_tree(lanes)
        ),
        media_type="application/json",
    )


@router.get("/trace-lanes/{lane_id}/display", response_model=TraceLaneDisplayRead)
async def get_trace_lane_display(
    principal: CurrentUser, session: DbSession, storage: Storage, lane_id: UUID
) -> TraceLaneDisplayRead:
    """Return the authorized lane's scrubbed ATIF playback."""
    try:
        metadata, chunks, total_bytes = await trace_service.read_trace_lane_display(
            session, principal, storage, lane_id
        )
    except (
        trace_service.TraceNotFound,
        trace_service.TraceDisplayTooLarge,
    ) as exc:
        raise _trace_http_error(exc) from exc
    return TraceLaneDisplayRead(
        metadata=metadata,
        chunks=[TracePlaybackChunkRead.model_validate(chunk) for chunk in chunks],
        total_bytes=total_bytes,
    )


@router.post(
    "/trace-folders",
    response_model=TraceFolderRead,
    status_code=status.HTTP_201_CREATED,
)
async def create_trace_folder(
    principal: CurrentUser, session: DbSession, body: TraceFolderNameWrite
) -> TraceFolderRead:
    """Create a private trace folder for the caller."""
    try:
        folder = await trace_service.create_trace_folder(session, principal, body.name)
    except trace_service.TraceConflict as exc:
        raise _trace_http_error(exc) from exc
    return TraceFolderRead.model_validate(folder)


@router.patch("/trace-folders/{folder_id}", response_model=TraceFolderRead)
async def rename_trace_folder(
    principal: CurrentUser,
    session: DbSession,
    folder_id: UUID,
    body: TraceFolderNameWrite,
) -> TraceFolderRead:
    """Rename a folder owned by the caller."""
    try:
        folder = await trace_service.rename_trace_folder(
            session, principal, folder_id, body.name
        )
    except (trace_service.TraceNotFound, trace_service.TraceConflict) as exc:
        raise _trace_http_error(exc) from exc
    return TraceFolderRead.model_validate(folder)


@router.put(
    "/trace-folders/{folder_id}/refinement-sessions", response_model=TraceFolderRead
)
async def keep_refinement_sessions(
    principal: CurrentUser,
    session: DbSession,
    folder_id: UUID,
    body: RefinementSessionsWrite,
) -> TraceFolderRead:
    """Keep the sessions of refinement jobs in a workflow of an admin's own, or stop."""
    try:
        folder = await trace_service.keep_refinement_sessions(
            session, principal, folder_id, keeps=body.keeps
        )
    except (trace_service.TraceNotFound, trace_service.TraceConflict) as exc:
        raise _trace_http_error(exc) from exc
    return TraceFolderRead.model_validate(folder)


@router.delete("/trace-folders/{folder_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_trace_folder(
    principal: CurrentUser, session: DbSession, folder_id: UUID
) -> None:
    """Delete a folder owned by the caller."""
    try:
        await trace_service.delete_trace_folder(session, principal, folder_id)
    except trace_service.TraceNotFound as exc:
        raise _trace_http_error(exc) from exc


@router.get(
    "/trace-folders/{folder_id}/shares", response_model=list[TraceFolderShareRead]
)
async def list_trace_folder_shares(
    principal: CurrentUser, session: DbSession, folder_id: UUID
) -> list[TraceFolderShareRead]:
    """List the accounts a folder is shared with, to its owner."""
    try:
        users = await trace_service.list_trace_folder_shares(
            session, principal, folder_id
        )
    except trace_service.TraceNotFound as exc:
        raise _trace_http_error(exc) from exc
    return [
        TraceFolderShareRead(
            user_id=user.user_id,
            email=user.email,
            display_name=user.display_name,
        )
        for user in users
    ]


@router.post(
    "/trace-folders/{folder_id}/shares", status_code=status.HTTP_204_NO_CONTENT
)
async def share_trace_folder(
    principal: CurrentUser,
    session: DbSession,
    folder_id: UUID,
    body: TraceFolderShareWrite,
) -> None:
    """Grant a reader access to a folder owned by the caller."""
    try:
        await trace_service.share_trace_folder(
            session, principal, folder_id, body.user_id, email=body.email
        )
    except (
        trace_service.TraceNotFound,
        trace_service.TraceConflict,
        ShareAccountInvalid,
    ) as exc:
        raise _trace_http_error(exc) from exc


@router.delete(
    "/trace-folders/{folder_id}/shares/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def unshare_trace_folder(
    principal: CurrentUser, session: DbSession, folder_id: UUID, user_id: str
) -> None:
    """Withdraw a reader's access to a folder owned by the caller."""
    try:
        await trace_service.unshare_trace_folder(session, principal, folder_id, user_id)
    except trace_service.TraceNotFound as exc:
        raise _trace_http_error(exc) from exc


@router.delete("/trace-groups/{group_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_trace_group(
    principal: CurrentUser, session: DbSession, group_id: UUID
) -> None:
    """Delete a trace group owned by the caller."""
    try:
        await trace_service.delete_trace_group(session, principal, group_id)
    except trace_service.TraceNotFound as exc:
        raise _trace_http_error(exc) from exc
