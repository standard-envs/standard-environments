"""Compact, authorized observations for benchmark comparisons."""

from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException

from ge_api.db.tables.harbor import TrialMetricProjection
from ge_api.deps import (
    ArtifactStorage,
    CurrentUser,
    DbSession,
    LaneOutputs,
    OriginalArtifactStorage,
)
from ge_api.services.observability import indexed_snapshot
from ge_api.services.trace_metrics import (
    METRIC_SLOTS,
    authorized_trial,
    current_projection,
    extract_async,
    source_revision,
    store_metrics,
)
from ge_api.services.trial_artifacts import resolve_trial_artifacts

router = APIRouter(prefix="/observability", tags=["observability"])


@router.get("/{kind}/{target_id}")
async def read_observability(
    principal: CurrentUser,
    session: DbSession,
    kind: Literal["run_group", "round"],
    target_id: UUID,
) -> dict[str, Any]:
    """Return indexed observations independently of expensive trace extraction."""
    return await indexed_snapshot(session, principal, kind, target_id)


@router.get("/trials/{trial_id}/trace-metrics")
async def read_trace_metrics(
    principal: CurrentUser,
    session: DbSession,
    artifact_storage: ArtifactStorage,
    original_artifact_storage: OriginalArtifactStorage,
    lane_outputs: LaneOutputs,
    trial_id: UUID,
) -> dict[str, Any]:
    """Authorize cached numeric metrics; cold reads return no transcript text."""
    authorized = await authorized_trial(session, principal, trial_id)
    if authorized is None:
        raise HTTPException(404, "Trial unavailable")
    trial, job = authorized
    revision = source_revision(trial, job)
    step_names = [
        s["step_name"]
        for s in (trial.harbor_payload or {}).get("step_results", [])
        if isinstance(s, dict) and isinstance(s.get("step_name"), str)
    ]
    cached = await session.get(TrialMetricProjection, trial_id)
    projection = current_projection(cached, revision)
    if projection is not None:
        return {"state": "available", "revision": revision, "projection": projection}
    await session.close()
    async with METRIC_SLOTS:
        resolved = await resolve_trial_artifacts(
            session,
            principal,
            trial_id,
            storage=artifact_storage,
            original_storage=original_artifact_storage,
            lane_output_storage=lane_outputs,
        )
        if resolved is None:
            return {"state": "unavailable", "revision": revision}
        await session.close()
        try:
            document = await extract_async(resolved, step_names)
        finally:
            await resolved.aclose()
    current = await authorized_trial(session, principal, trial_id)
    if current is None:
        raise HTTPException(404, "Trial unavailable")
    if revision != source_revision(*current):
        return {"state": "pending", "revision": source_revision(*current)}
    # Missing files and reader admission refusals can recover without a DB revision.
    # Do not persist negative cache entries; the client exposes a retry for these reads.
    if document is None:
        return {"state": "unavailable", "revision": revision}
    if current[0].finished_at is not None and document["trace_status"] == "available":
        await store_metrics(session, trial_id, revision, document)
    return {"state": "available", "revision": revision, "projection": document}
