"""The caller-specific native Harbor agent roster."""

from __future__ import annotations

from fastapi import APIRouter

from ge_api.deps import CurrentUser, DbSession
from ge_api.schemas import AgentRosterRead
from ge_api.services.agents import list_agent_roster

router = APIRouter(prefix="/agents", tags=["agents"])


@router.get(
    "",
    response_model=list[AgentRosterRead],
    summary="List native Harbor agents and caller-specific availability",
)
async def list_agents(
    principal: CurrentUser, session: DbSession
) -> list[AgentRosterRead]:
    return await list_agent_roster(session, user_id=principal.user_id)
