"""Completed benchmark rounds by their stored id."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, HTTPException, status

from ge_api.db.tables import CompletedRound
from ge_api.deps import CurrentUser, DbSession
from ge_api.schemas import CompletedRoundMemberRead, CompletedRoundRead
from ge_api.services.completed_rounds import round_members

router = APIRouter(prefix="/rounds", tags=["datasets"])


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
    found = await session.get(CompletedRound, round_id)
    if found is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no round {round_id}"
        )
    members = await round_members(session, found, principal)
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
        members=[
            CompletedRoundMemberRead(
                trial_id=trial_id, task_id=task_id, job_id=job_id, run_group_id=group
            )
            for trial_id, task_id, job_id, group in members
        ],
    )
