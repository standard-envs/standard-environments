"""The caller-specific native Harbor agent roster."""

from __future__ import annotations

import logging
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
from ge_api.schemas import (
    AgentCatalogModelRead,
    AgentRosterRead,
    OpenRouterModelSearchRead,
    Page,
)
from ge_api.services.agents import list_agent_roster
from ge_api.services.endpoints import endpoint_catalog
from ge_api.services.model_catalogs import single_provider_catalog
from ge_core.adapters.litellm_proxy import LiteLlmProxyError
from ge_core.adapters.model_catalogs import rank_and_filter_models
from ge_core.models.platform_gateway_providers import PLATFORM_GATEWAY_PROVIDERS
from ge_core.ports.model_gateway import CatalogModel

logger = logging.getLogger(__name__)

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
    platform_gateway_models: tuple[CatalogModel, ...] = ()
    if (
        services.gateway_route_lifecycle is not None
        and services.litellm_proxy is not None
    ):
        try:
            platform_gateway_models = await services.litellm_proxy.platform_models(
                PLATFORM_GATEWAY_PROVIDERS["cheaperinference"]
            )
        except LiteLlmProxyError as exc:
            logger.warning("platform gateway catalog unavailable: %s", exc)
    roster = await list_agent_roster(
        session,
        user_id=principal.user_id,
        catalogs=catalogs,
        model_catalogs=settings.credential_model_catalogs,
        harness_registry=registry,
        platform_gateway_available=services.gateway_route_lifecycle is not None,
        platform_gateway_models=platform_gateway_models,
        self_hosted_catalog=await endpoint_catalog(session, user_id=principal.user_id),
    )
    return Page(
        items=roster[offset : offset + limit],
        total=len(roster),
        limit=limit,
        offset=offset,
    )


@router.get(
    "/openrouter/models",
    response_model=OpenRouterModelSearchRead,
    summary="Search the caller's full retained OpenRouter model catalog",
)
async def search_openrouter_models(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    catalogs: ModelCatalogs,
    q: Annotated[str | None, Query(max_length=200)] = None,
    free_only: Annotated[bool, Query()] = False,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> OpenRouterModelSearchRead:
    """Search and page over the full snapshot (ticket 169), not just the
    first page already sent to the browser."""
    limit = min(limit, settings.max_page_size)
    catalog = await single_provider_catalog(
        session, catalogs, "openrouter", user_id=principal.user_id
    )
    ranked = rank_and_filter_models(catalog.models, query=q, free_only=free_only)
    page = ranked[offset : offset + limit]
    return OpenRouterModelSearchRead(
        items=[
            AgentCatalogModelRead.model_validate(model, from_attributes=True)
            for model in page
        ],
        total=len(ranked),
        limit=limit,
        offset=offset,
        provider_total=catalog.provider_total,
        freshness=catalog.freshness,
        reason=catalog.reason,
        observed_at=catalog.observed_at,
        fresh_until=catalog.fresh_until,
        stale_until=catalog.stale_until,
    )
