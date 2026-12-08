"""The caller-specific native Harbor agent roster."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request, status

from ge_api.adapters.harbor_roster import native_agent_definitions
from ge_api.db.session import get_sessionmaker
from ge_api.deps import (
    Admin,
    ApiConfig,
    CoreServices,
    CurrentUser,
    DbSession,
    HarnessRegistry,
    ModelCatalogs,
    reprobe_after_response,
)
from ge_api.schemas import (
    AgentCatalogModelRead,
    AgentRosterPage,
    OpenRouterModelSearchRead,
)
from ge_api.services.agent_catalog import list_agent_catalog
from ge_api.services.agents import list_agent_roster
from ge_api.services.endpoints import endpoint_catalog
from ge_api.services.harness_releases import (
    UncatalogedHarnessVersion,
    freeze_harness_versions,
    refresh_missing_picks,
    sync_harness_releases,
)
from ge_api.services.model_catalogs import (
    ListingVersionRefused,
    single_provider_catalog,
)
from ge_api.services.owner_key_spend import may_spend_owner_keys
from ge_api.services.platform_catalogs import gateway_providers, stored_gateway_models
from ge_api.services.roster_payload import dedupe_roster_models
from ge_core.adapters.model_catalogs import rank_and_filter_models
from ge_core.agent_catalog import AgentCatalog
from ge_core.harbor.harness_releases import harness_release
from ge_core.ports.model_gateway import CatalogModel

router = APIRouter(prefix="/agents", tags=["agents"])


@router.post(
    "/harness-releases/{harness}/refresh", status_code=status.HTTP_204_NO_CONTENT
)
async def refresh_harness_release(
    harness: str, request: Request, principal: Admin
) -> None:
    """Refresh one harness's stored versions for administrators."""
    del principal
    if harness_release(harness) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown harness")
    sessions = getattr(request.app.state, "sessionmaker", None) or get_sessionmaker()
    report = await sync_harness_releases(sessions, harnesses=(harness,))
    if report.failed:
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, f"Could not refresh {harness} releases"
        )


@router.get(
    "/catalog",
    response_model=AgentCatalog,
    summary="List agent provenance and integration status",
)
def agent_catalog(principal: CurrentUser) -> AgentCatalog:
    return list_agent_catalog()


@router.post(
    "/reprobe",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Re-probe the caller's stale public endpoints after the response",
)
async def reprobe_endpoints(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    request: Request,
    background: BackgroundTasks,
) -> None:
    """Sent once by a reader holding a `reprobe_due` verdict; each re-probe's commit
    re-marks the viewer, and the rebuild clears the flag."""
    await reprobe_after_response(principal, session, services, request, background)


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
    versions_enabled = services.settings.harness_versions_enabled
    if agent is not None and version is not None:
        await refresh_missing_picks(
            session, [{agent: version}], enabled=versions_enabled
        )
    if (
        agent is not None
        and version is not None
        and versions_enabled
        and harness_release(agent) is not None
    ):
        try:
            await freeze_harness_versions(
                session,
                harnesses=(agent,),
                requested={agent: version},
                enabled=versions_enabled,
            )
        except UncatalogedHarnessVersion as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                f"{agent} has no release {version!r}",
            ) from exc
    await reprobe_after_response(principal, session, services, request, background)
    owner_keys_routes = may_spend_owner_keys(principal, services.settings)
    platform_gateway_models: list[CatalogModel] = []
    # Only the owner's platform route lists these rows; a plugin pick never does.
    if (
        not defer_models
        and owner_keys_routes
        and not plugin_picks
        and services.gateway_route_lifecycle is not None
        and services.litellm_proxy is not None
    ):
        for provider_id in gateway_providers():
            stored = await stored_gateway_models(
                session, provider_id, gateway_id=services.litellm_proxy.base_url
            )
            platform_gateway_models.extend(stored or ())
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
            harness_versions_enabled=versions_enabled,
            owner_keys_routes=owner_keys_routes,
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
