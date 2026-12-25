"""The admins' page of the sessions collected of everybody's refinement jobs (ADR-0099).
A run and its sessions are read through the workflow routes, by the id given here."""

from __future__ import annotations

from functools import partial
from typing import cast
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import iterate_in_threadpool

from ge_api.db.tables import TraceFolder
from ge_api.deps import DbSession, Owner, WorkflowTraceStore, require_session
from ge_api.services.refinement_collected import (
    collected_run_prefix,
    collection,
    turn_collecting,
)
from ge_api.services.zip_stream import zipped
from ge_core.gcp_batch.objects import WorkflowSaveStore

router = APIRouter(prefix="/refinement-sessions", tags=["refinement-sessions"])


class RefinementSessionsWrite(BaseModel):
    """Whether the sessions of the jobs that run from now on are collected."""

    model_config = ConfigDict(extra="forbid")

    collecting: bool


class RefinementSessionsRead(BaseModel):
    """Whether sessions are collected now, and under which id their runs are listed."""

    collecting: bool
    #: None until collecting was first turned on.
    workflow_id: UUID | None


def _read(folder: TraceFolder | None) -> RefinementSessionsRead:
    """The public fields; off while there is nothing yet."""
    if folder is None:
        return RefinementSessionsRead(collecting=False, workflow_id=None)
    return RefinementSessionsRead(
        collecting=folder.collecting, workflow_id=folder.folder_id
    )


@router.get("", response_model=RefinementSessionsRead)
async def read_refinement_sessions(
    _admin: Owner, session: DbSession
) -> RefinementSessionsRead:
    """Whether the sessions of refinement jobs are collected, for an admin alone."""
    return _read(await collection(session))


@router.put("", response_model=RefinementSessionsRead)
async def turn_refinement_sessions(
    _admin: Owner, session: DbSession, body: RefinementSessionsWrite
) -> RefinementSessionsRead:
    """Turn collecting on or off, as any admin may. Off leaves what is there."""
    return _read(await turn_collecting(session, on=body.collecting))


@router.get(
    "/runs/{run_id}/archive",
    dependencies=[Depends(require_session)],
    response_class=StreamingResponse,
    responses={404: {"description": "Not one of the collected runs"}},
    summary="Download one collected run, as one .zip",
)
async def download_refinement_session_run(
    run_id: UUID, _admin: Owner, session: DbSession, store: WorkflowTraceStore
) -> StreamingResponse:
    """All files of the run, zipped as they are sent: whole or broken off, and free as a
    workflow's own download is."""
    prefix = await collected_run_prefix(session, run_id)
    if prefix is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Run not found")
    # Authorized: release the pooled connection before opening a long download.
    await session.commit()
    await session.close()
    names = [name async for name in store.names(prefix)]
    files = cast(WorkflowSaveStore, store)
    members = (
        (name.removeprefix(prefix), partial(files.open_read, name)) for name in names
    )
    root = f"run-{run_id}"
    return StreamingResponse(
        iterate_in_threadpool(zipped(members, root, whole=True)),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{root}.zip"',
            "Cache-Control": "private, no-store",
        },
    )
