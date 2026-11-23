"""Load/unload routes for Unsloth Studio endpoints (layer 1 of 3)."""

from __future__ import annotations

import asyncio
import logging
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, status

from ge_api.db.session import get_sessionmaker
from ge_api.deps import CoreServices, CurrentUser, DbSession
from ge_api.routers.endpoints import _owned, _read
from ge_api.schemas import EndpointRead, StudioLoadRequest, StudioLoadStatus
from ge_api.services.endpoints import EndpointNotFound, EndpointRefused
from ge_api.services.studio_control import (
    StudioLoadJob,
    StudioProgressView,
    begin_load,
)
from ge_api.services.studio_control import (
    progress as studio_progress,
)
from ge_api.services.studio_control import (
    unload as studio_unload,
)
from ge_core.adapters.studio_control import StudioControlError, StudioLoadOptions

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/settings/endpoints", tags=["settings"])


def _jobs(request: Request) -> dict[UUID, asyncio.Task[None]]:
    """Return the app's registry of API-owned load task handles, creating it once."""
    jobs = getattr(request.app.state, "studio_loads", None)
    if jobs is None:
        jobs = {}
        request.app.state.studio_loads = jobs
    return jobs


async def stop_loads(app) -> None:
    """Cancel and await API-owned Studio tasks before their dependencies close."""
    jobs = getattr(app.state, "studio_loads", None)
    if jobs is None:
        return
    tasks = list(jobs.values())
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    jobs.clear()


def _job_status(job: StudioLoadJob | None) -> StudioLoadStatus:
    """Return the tracked job status, or idle when none exists."""
    if job is None:
        return StudioLoadStatus(state="idle")
    return StudioLoadStatus(state=job.state, error=job.error, started_at=job.started_at)


def _progress_status(view: StudioProgressView) -> StudioLoadStatus:
    """Merge live progress with the tracked job phase."""
    job_phase = view.phase
    body = StudioLoadStatus(
        state=view.state,
        error=view.job.error if view.job is not None else None,
        started_at=view.job.started_at if view.job is not None else None,
        phase=job_phase,
    )
    if view.progress is not None:
        # Review note: `phase` is not capped. Studio sends a short phase name (recorded
        # probe, 2026-10-04), the response cap already bounds each read, and nothing
        # stores it.
        body.phase = job_phase or view.progress.phase
        body.bytes_loaded = view.progress.bytes_loaded
        body.bytes_total = view.progress.bytes_total
        body.fraction = view.progress.fraction
    return body


@router.post(
    "/{endpoint_id}/models/{gateway_alias}/load",
    response_model=StudioLoadStatus,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Load a model on an Unsloth Studio endpoint",
)
async def load_endpoint_model(
    endpoint_id: UUID,
    gateway_alias: str,
    body: StudioLoadRequest,
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    request: Request,
) -> StudioLoadStatus:
    endpoint = await _owned(session, endpoint_id, principal.user_id)
    options = StudioLoadOptions(
        context_length=body.context_length,
        lanes=body.lanes,
        gguf_variant=body.gguf_variant,
        settings=body.settings(),
    )
    try:
        job = await begin_load(
            session,
            services.secrets,
            services.settings,
            getattr(request.app.state, "endpoint_resolver", None),
            getattr(request.app.state, "endpoint_transport", None),
            services.litellm_proxy,
            endpoint,
            gateway_alias,
            options,
            jobs=_jobs(request),
            sessionmaker=(
                getattr(request.app.state, "sessionmaker", None) or get_sessionmaker()
            ),
        )
    except EndpointNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "model not found") from exc
    except EndpointRefused as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    await session.commit()
    return _job_status(job)


@router.post(
    "/{endpoint_id}/models/{gateway_alias}/unload",
    response_model=EndpointRead,
    summary="Unload a model from an Unsloth Studio endpoint",
)
async def unload_endpoint_model(
    endpoint_id: UUID,
    gateway_alias: str,
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    request: Request,
) -> EndpointRead:
    endpoint = await _owned(session, endpoint_id, principal.user_id)
    try:
        refreshed = await studio_unload(
            session,
            services.secrets,
            services.settings,
            getattr(request.app.state, "endpoint_resolver", None),
            getattr(request.app.state, "endpoint_transport", None),
            services.litellm_proxy,
            endpoint,
            gateway_alias,
            jobs=_jobs(request),
        )
    except EndpointNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "model not found") from exc
    except EndpointRefused as exc:
        # unload() pops the job before this can raise; the endpoint accepted
        # the unload, so its rows are persisted the way a manual refresh's
        # partial gateway refusal is (routers/endpoints.py _persist_partial).
        await session.commit()
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except StudioControlError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, exc.message) from exc
    body = _read(refreshed)
    await session.commit()
    return body


@router.get(
    "/{endpoint_id}/models/{gateway_alias}/load-progress",
    response_model=StudioLoadStatus,
    summary="Read an Unsloth Studio load's progress",
)
async def endpoint_model_load_progress(
    endpoint_id: UUID,
    gateway_alias: str,
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    request: Request,
) -> StudioLoadStatus:
    endpoint = await _owned(session, endpoint_id, principal.user_id)
    try:
        view = await studio_progress(
            session,
            services.secrets,
            services.settings,
            getattr(request.app.state, "endpoint_resolver", None),
            getattr(request.app.state, "endpoint_transport", None),
            endpoint,
            gateway_alias,
        )
    except EndpointNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "model not found") from exc
    except EndpointRefused as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except StudioControlError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, exc.message) from exc
    return _progress_status(view)


__all__ = ["router"]
