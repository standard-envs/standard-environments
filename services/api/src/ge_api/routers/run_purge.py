"""455: an admin permanently deletes failed or cancelled runs, preview first."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, status

from ge_api.deps import Admin, CoreServices, DbSession, FreshAdmin, LiveRelays
from ge_api.schemas import (
    RunPurgeCountRead,
    RunPurgePreviewRead,
    RunPurgePreviewRequest,
    RunPurgeRead,
    RunPurgeRequest,
)
from ge_api.services.run_purge import PreviewExpired, execute_purge, preview_purge

router = APIRouter(prefix="/admin/runs", tags=["admin"])


@router.post("/purge/preview", response_model=RunPurgePreviewRead)
async def preview_run_purge(
    principal: Admin,
    session: DbSession,
    services: CoreServices,
    body: RunPurgePreviewRequest,
) -> RunPurgePreviewRead:
    del principal
    preview = await preview_purge(
        session,
        statuses=body.statuses,
        lanes=body.lanes,
        older_than_days=body.older_than_days,
        data_root=services.settings.runner_work_dir,
    )
    return RunPurgePreviewRead(
        preview_token=preview.preview_token,
        total=preview.total,
        counts=[
            RunPurgeCountRead(lane=c.lane, status=c.status, count=c.count)
            for c in preview.counts
        ],
        job_ids=preview.job_ids,
        job_ids_truncated=preview.job_ids_truncated,
        local_bytes_estimate=preview.local_bytes_estimate,
        expires_at=preview.expires_at,
    )


@router.post(
    "/purge",
    response_model=RunPurgeRead,
    responses={409: {"description": "`purge_preview_expired`: no live preview"}},
)
async def run_purge_route(
    principal: FreshAdmin,
    session: DbSession,
    services: CoreServices,
    live_relay_store: LiveRelays,
    body: RunPurgeRequest,
) -> RunPurgeRead:
    """Execute a previewed run purge for an admin with a fresh OIDC sign-in."""
    try:
        purge = await execute_purge(
            session,
            requested_by=principal.user_id,
            live_relay_store=live_relay_store,
            data_root=services.settings.runner_work_dir,
            preview_token=body.preview_token,
        )
    except PreviewExpired as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "purge_preview_expired"},
        ) from exc
    return RunPurgeRead.model_validate(purge)
