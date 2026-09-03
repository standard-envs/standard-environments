"""The caller-specific native Harbor agent roster."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query

from ge_api.deps import (
    ApiConfig,
    CoreServices,
    CurrentUser,
    DbSession,
    HarnessRegistry,
    ModelCatalogs,
)
from ge_api.schemas import AgentRosterRead, Page
from ge_api.services.agents import list_agent_roster
from ge_api.services.endpoints import endpoint_catalog
from ge_core.adapters.litellm_proxy import LiteLlmProxyError

router = APIRouter(prefix="/agents", tags=["agents"])


@router.get(
    "",
    response_model=Page[AgentRosterRead],
    response_model_exclude_unset=True,
    summary="List native Harbor agents and caller-specific availability",
)
async def list_agents(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    catalogs: ModelCatalogs,
    registry: HarnessRegistry,
    services: CoreServices,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[AgentRosterRead]:
    limit = min(limit, settings.max_page_size)
    gateway_models: tuple[str, ...] = ()
    if services.litellm_proxy is not None:
        try:
            gateway_models = await services.litellm_proxy.list_model_ids()
        except LiteLlmProxyError:
            # The retained canary remains an honest fallback while the proxy's
            # display catalog is transiently unavailable.
            gateway_models = ()
    roster = await list_agent_roster(
        session,
        user_id=principal.user_id,
        catalogs=catalogs,
        model_catalogs=settings.credential_model_catalogs,
        harness_registry=registry,
        platform_gateway_available=services.gateway_route_lifecycle is not None,
        platform_gateway_models=gateway_models,
        self_hosted_catalog=await endpoint_catalog(session, user_id=principal.user_id),
    )
    return Page(
        items=roster[offset : offset + limit],
        total=len(roster),
        limit=limit,
        offset=offset,
    )
