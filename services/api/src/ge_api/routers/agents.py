"""The caller-specific native Harbor agent roster."""

from __future__ import annotations

import asyncio
import logging
from functools import partial
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request, status

from ge_api.adapters.harbor_roster import native_agent_definitions
from ge_api.db.session import get_sessionmaker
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
    AgentRosterPage,
    OpenRouterModelSearchRead,
)
from ge_api.services.agent_catalog import list_agent_catalog
from ge_api.services.agents import list_agent_roster
from ge_api.services.endpoints import endpoint_catalog, reprobe_stale_endpoints
from ge_api.services.live_changes import wake_platform_model_pages
from ge_api.services.model_catalogs import (
    ListingVersionRefused,
    single_provider_catalog,
)
from ge_api.services.platform_spend import may_spend_platform
from ge_api.services.roster_payload import dedupe_roster_models
from ge_core.adapters.litellm_proxy import LiteLlmProxyError
from ge_core.adapters.model_catalogs import rank_and_filter_models
from ge_core.agent_catalog import AgentCatalog
from ge_core.models.platform_gateway_providers import PLATFORM_GATEWAY_PROVIDERS
from ge_core.ports.model_gateway import CatalogModel

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/agents", tags=["agents"])


@router.get(
    "/catalog",
    response_model=AgentCatalog,
    summary="List agent provenance and integration status",
)
def agent_catalog(principal: CurrentUser) -> AgentCatalog:
    return list_agent_catalog()


@router.get(
    "",
    response_model=AgentRosterPage,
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
    request: Request,
    background: BackgroundTasks,
    limit: Annotated[int, Query(ge=1)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    compact_models: Annotated[bool, Query()] = False,
    agent: Annotated[str | None, Query(max_length=200)] = None,
    defer_models: Annotated[bool, Query()] = False,
    version: Annotated[str | None, Query(max_length=100)] = None,
    plugin_picks: Annotated[bool, Query()] = False,
    credential: Annotated[
        list[UUID] | None,
        Query(description="Choices whose model lists a full read also loads"),
    ] = None,
) -> AgentRosterPage:
    """`defer_models` lists verdicts with no model lists; `agent` resolves one agent in
    full at `version`; `plugin_picks` judges each harness as a plugin run does."""
    limit = min(limit, settings.max_page_size)
    if agent is not None and agent not in {d.name for d in native_agent_definitions()}:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no native agent {agent!r}")
    if version is not None and agent is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "version needs the agent it picks"
        )
    # The repo's one idiom for the app's maker (deps.get_session and eight routes).
    sessions = getattr(request.app.state, "sessionmaker", None) or get_sessionmaker()
    # A stale public endpoint is re-probed after this response; the read never waits.
    await reprobe_stale_endpoints(
        session,
        services.secrets,
        services.settings,
        services.litellm_proxy,
        user_id=principal.user_id,
        defer=background.add_task,
        sessions=sessions,
        transport=getattr(request.app.state, "endpoint_transport", None),
        resolver=getattr(request.app.state, "endpoint_resolver", None),
    )
    platform_gateway_models: list[CatalogModel] = []
    if (
        not defer_models
        and services.gateway_route_lifecycle is not None
        and services.litellm_proxy is not None
    ):
        providers = tuple(
            provider
            for provider in PLATFORM_GATEWAY_PROVIDERS.values()
            if provider.id != "openrouter"
        )
        results = await asyncio.gather(
            *(
                services.litellm_proxy.platform_models(
                    provider, on_change=partial(wake_platform_model_pages, sessions)
                )
                for provider in providers
            ),
            return_exceptions=True,
        )
        for provider, result in zip(providers, results, strict=True):
            if isinstance(result, BaseException):
                if isinstance(result, LiteLlmProxyError):
                    logger.warning(
                        "platform gateway catalog unavailable for %s: %s",
                        provider.id,
                        result,
                    )
                    continue
                raise result
            platform_gateway_models.extend(result)
    try:
        roster = await list_agent_roster(
            session,
            user_id=principal.user_id,
            catalogs=catalogs,
            model_catalogs=settings.credential_model_catalogs,
            harness_registry=registry,
            platform_gateway_available=services.gateway_route_lifecycle is not None,
            platform_gateway_models=tuple(platform_gateway_models),
            self_hosted_catalog=await endpoint_catalog(
                session, user_id=principal.user_id
            ),
            cheaperinference_byok_enabled=(
                services.settings.cheaperinference_byok_enabled
            ),
            harness_version_window=(
                services.settings.harness_version_window
                if services.settings.harness_versions_enabled
                else None
            ),
            platform_funded_routes=may_spend_platform(principal, services.settings),
            only=agent,
            include_models=not defer_models,
            harness_version=version,
            plugin_picks=plugin_picks,
            credential_ids=frozenset(credential or ()),
        )
    except ListingVersionRefused as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    # Opt-in (ticket 236): a client that does not send the flag keeps every
    # list inline, so an older web build never reads an empty `models`.
    items = roster[offset : offset + limit]
    shared_models: dict[str, list[AgentCatalogModelRead]] = {}
    if compact_models:
        items, shared_models = dedupe_roster_models(items)
    page = AgentRosterPage(items=items, total=len(roster), limit=limit, offset=offset)
    # Set only when something repeats, so a plain page keeps its old shape.
    if shared_models:
        page.shared_models = shared_models
    if defer_models:
        page.models_deferred = True
    return page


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
