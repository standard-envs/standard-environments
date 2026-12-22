"""Admin control plane and read model for dataset publication workflows."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from ge_api.deps import Admin, ApiConfig, CoreServices, CurrentUser, DbSession
from ge_api.schemas import (
    DatasetCatalogSyncRead,
    DatasetPipelineDefinitionRead,
    DatasetPipelineRunCreate,
    DatasetPipelineRunRead,
    Page,
)
from ge_api.services.dataset_catalog import (
    CatalogCheckoutRefused,
)
from ge_api.services.dataset_pipelines import (
    CatalogSyncClient,
    DatasetWorkflowClient,
    PipelineBlocked,
    PipelineCancellationDispatchFailed,
    PipelineNotFound,
    PipelineRunActive,
    PipelineRunNotFound,
    PipelineRunTerminal,
    PipelineWorkflowDispatchFailed,
    list_definitions,
    list_runs,
    request_cancel,
    resume_run,
    start_run,
)
from ge_api.services.owner_key_spend import (
    OWNER_KEYS_SPEND_REFUSAL,
    may_spend_owner_keys,
)
from ge_api.services.temporal_control import TemporalDatasetWorkflowClient
from ge_core.config import get_settings

router = APIRouter(prefix="/dataset-pipelines", tags=["dataset-pipelines"])


def get_dataset_workflow_client(request: Request) -> DatasetWorkflowClient:
    configured = getattr(request.app.state, "dataset_workflow_client", None)
    if configured is not None:
        return configured
    client = TemporalDatasetWorkflowClient(get_settings().temporal)
    request.app.state.dataset_workflow_client = client
    return client


WorkflowClient = Annotated[DatasetWorkflowClient, Depends(get_dataset_workflow_client)]
SyncClient = Annotated[CatalogSyncClient, Depends(get_dataset_workflow_client)]


@router.post("/sync", response_model=DatasetCatalogSyncRead)
async def sync_dataset_pipeline_catalog(
    principal: Admin,
    workflow: SyncClient,
) -> DatasetCatalogSyncRead:
    del principal
    try:
        synced = await workflow.sync_catalog()
    except CatalogCheckoutRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "detail": exc.detail},
        ) from exc
    except PipelineWorkflowDispatchFailed as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "workflow_dispatch_failed"},
        ) from exc
    return DatasetCatalogSyncRead(
        active=synced.active,
        blocked=synced.blocked,
        catalog_digest=synced.catalog_digest,
    )


@router.get("", response_model=Page[DatasetPipelineDefinitionRead])
async def get_dataset_pipelines(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[DatasetPipelineDefinitionRead]:
    del principal
    limit = min(limit, settings.max_page_size)
    rows, total = await list_definitions(session, limit=limit, offset=offset)
    return Page(
        items=[DatasetPipelineDefinitionRead.model_validate(row) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/runs", response_model=Page[DatasetPipelineRunRead])
async def get_dataset_pipeline_runs(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[DatasetPipelineRunRead]:
    del principal
    limit = min(limit, settings.max_page_size)
    rows, total = await list_runs(session, limit=limit, offset=offset)
    return Page(
        items=[DatasetPipelineRunRead.model_validate(row) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/runs/{run_id}/cancel",
    response_model=DatasetPipelineRunRead,
    status_code=status.HTTP_202_ACCEPTED,
)
async def cancel_dataset_pipeline_run(
    principal: Admin,
    session: DbSession,
    workflow: WorkflowClient,
    run_id: UUID,
) -> DatasetPipelineRunRead:
    del principal
    try:
        run = await request_cancel(session, workflow, run_id=run_id)
    except PipelineRunNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "pipeline_run_not_found"},
        ) from exc
    except PipelineRunTerminal as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "pipeline_run_terminal", "status": exc.status},
        ) from exc
    except PipelineCancellationDispatchFailed as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "cancellation_dispatch_failed"},
        ) from exc
    return DatasetPipelineRunRead.model_validate(run)


@router.post(
    "/{definition_id}/runs",
    response_model=DatasetPipelineRunRead,
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_dataset_pipeline_run(
    principal: Admin,
    session: DbSession,
    services: CoreServices,
    workflow: WorkflowClient,
    definition_id: UUID,
    body: DatasetPipelineRunCreate | None = None,
) -> DatasetPipelineRunRead:
    """Start a run of the definition (202); 403 without owner-key spend, 404 unknown,
    409 when blocked or a run is unfinished (naming it), 503 when dispatch fails."""
    if not may_spend_owner_keys(principal, services.settings):
        raise HTTPException(status.HTTP_403_FORBIDDEN, OWNER_KEYS_SPEND_REFUSAL)
    try:
        run = await start_run(
            session,
            workflow,
            definition_id=definition_id,
            requested_by=principal.user_id,
            force_add=body.force_add if body is not None else False,
        )
    except PipelineNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="dataset pipeline not found",
        ) from exc
    except PipelineBlocked as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "pipeline_blocked", "reasons": exc.reasons},
        ) from exc
    except PipelineRunActive as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "pipeline_run_active", "run_id": str(exc.run_id)},
        ) from exc
    except PipelineWorkflowDispatchFailed as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "workflow_dispatch_failed",
                "run_id": None if exc.run_id is None else str(exc.run_id),
            },
        ) from exc
    return DatasetPipelineRunRead.model_validate(run)


@router.post(
    "/runs/{run_id}/resume",
    response_model=DatasetPipelineRunRead,
    status_code=status.HTTP_202_ACCEPTED,
)
async def resume_dataset_pipeline_run(
    principal: Admin,
    session: DbSession,
    services: CoreServices,
    workflow: WorkflowClient,
    run_id: UUID,
) -> DatasetPipelineRunRead:
    """Join a retained publication after an interrupted upload."""
    if not may_spend_owner_keys(principal, services.settings):
        raise HTTPException(status.HTTP_403_FORBIDDEN, OWNER_KEYS_SPEND_REFUSAL)
    try:
        run = await resume_run(
            session, workflow, run_id=run_id, requested_by=principal.user_id
        )
    except PipelineRunNotFound as exc:
        raise HTTPException(404, {"code": "pipeline_run_not_found"}) from exc
    except PipelineBlocked as exc:
        raise HTTPException(
            409, {"code": "pipeline_blocked", "reasons": exc.reasons}
        ) from exc
    except PipelineWorkflowDispatchFailed as exc:
        raise HTTPException(
            503, {"code": "workflow_dispatch_failed", "run_id": str(exc.run_id)}
        ) from exc
    return DatasetPipelineRunRead.model_validate(run)


__all__ = ["router"]
