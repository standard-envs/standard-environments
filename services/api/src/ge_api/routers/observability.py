"""Compact, authorized observations for benchmark comparisons."""

from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException

from ge_api.deps import (
    ArtifactStorage,
    CurrentUser,
    DbSession,
    LaneOutputs,
    OriginalArtifactStorage,
)
from ge_api.schemas import ObservabilitySnapshotRead, TraceMetricsRead
from ge_api.services import trace_metrics
from ge_api.services.observability import indexed_snapshot

router = APIRouter(prefix="/observability", tags=["observability"])


@router.get(
    "/{kind}/{target_id}",
    response_model=ObservabilitySnapshotRead,
    response_model_exclude_unset=True,
)
async def read_observability(
    principal: CurrentUser,
    session: DbSession,
    kind: Literal["run_group", "round"],
    target_id: UUID,
) -> dict[str, Any]:
    """Return indexed observations independently of expensive trace extraction."""
    return await indexed_snapshot(session, principal, kind, target_id)


@router.get(
    "/trials/{trial_id}/trace-metrics",
    response_model=TraceMetricsRead,
    response_model_exclude_unset=True,
)
async def read_trace_metrics(
    principal: CurrentUser,
    session: DbSession,
    artifact_storage: ArtifactStorage,
    original_artifact_storage: OriginalArtifactStorage,
    lane_outputs: LaneOutputs,
    trial_id: UUID,
) -> dict[str, Any]:
    """Authorize cached numeric metrics; cold reads return no transcript text."""
    result = await trace_metrics.read_metrics(
        session,
        principal,
        trial_id,
        artifact_storage,
        original_artifact_storage,
        lane_outputs,
    )
    if result is None:
        raise HTTPException(404, "Trial unavailable")
    return result
