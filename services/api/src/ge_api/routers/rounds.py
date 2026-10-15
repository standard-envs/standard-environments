"""Completed benchmark rounds by their stored id, and their published analyses."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, status

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import CompletedRound
from ge_api.deps import (
    Contributor,
    CoreServices,
    CurrentUser,
    DbSession,
    Storage,
    UploadSlot,
)

# Shown invalid (CI review, PR 814): these routes are aliases of /analyses and must
# behave exactly as it does, so they call its handler instead of a second copy.
from ge_api.routers.analyses import _GZIP_BODY, publish, readable_analyses
from ge_api.schemas import AnalysisRead, CompletedRoundRead
from ge_api.services.analyses import target_spec
from ge_api.services.completed_rounds import round_members

router = APIRouter(prefix="/rounds", tags=["datasets"])


async def _round(session: DbSession, round_id: UUID) -> CompletedRound:
    """The stored round, or 404."""
    found = await session.get(CompletedRound, round_id)
    if found is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no round {round_id}"
        )
    return found


@router.get(
    "/{round_id}",
    response_model=CompletedRoundRead,
    summary="A completed round's position, revision and member trials",
)
async def read_completed_round(
    principal: CurrentUser, session: DbSession, round_id: UUID
) -> CompletedRoundRead:
    """Signed-in callers only, and only the members whose job the caller may see: the
    members name jobs and run groups, which the public leaderboard does not show."""
    found = await _round(session, round_id)
    return CompletedRoundRead(
        round_id=found.round_id,
        dataset_id=found.dataset_id,
        config_digest=found.config_digest,
        round_pool=found.round_pool,
        round_number=found.round_number,
        revision=found.revision,
        membership_digest=found.membership_digest,
        completed_at=found.completed_at,
        incomplete_since=found.incomplete_since,
        registered_at=found.registered_at,
        members=await round_members(session, found, principal),
    )


@router.post(
    "/{round_id}/analyses",
    response_model=AnalysisRead,
    status_code=status.HTTP_201_CREATED,
    openapi_extra=_GZIP_BODY,
    summary="Publish an analysis of a completed round",
)
async def publish_round_analysis(
    principal: Contributor,
    session: DbSession,
    storage: Storage,
    request: Request,
    round_id: UUID,
    _slot: UploadSlot,
    services: CoreServices,
    producer: Annotated[str, Query(min_length=1, max_length=200)],
    model: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
    revision: Annotated[int | None, Query(ge=1)] = None,
) -> AnalysisRead:
    """`POST /analyses?round_id=` under the round's own path."""
    return await publish(
        principal,
        session,
        storage,
        request,
        target_spec(round_id=round_id, group_id=None, job_ids=[]),
        producer=producer,
        model=model,
        revision=revision,
        key_prefix=services.settings.identity.api_key_prefix,
    )


@router.get(
    "/{round_id}/analyses",
    response_model=list[AnalysisRead],
    name="list_analyses",
    summary="A completed round's published analyses, newest first",
)
async def list_round_analyses(
    principal: CurrentUser,
    session: DbSession,
    round_id: UUID,
    # Security review (PR 973), shown invalid: no cap without a measured need.
    # Each row is a launched or uploaded analysis; list_analyses reads pages of 50.
    limit: Annotated[int | None, Query(ge=1)] = None,
) -> list[AnalysisRead]:
    """Every signed-in member reads every round analysis, as the leaderboard; this route
    predates in-app runs, so it lists published reports only, each with its files."""
    spec = target_spec(round_id=round_id, group_id=None, job_ids=[])
    return await readable_analyses(
        session, spec, principal, limit, only=AnalysisStatus.READY
    )
