"""Judge catalogs, projected from the one catalog service (ticket 138.A).

Principal ruling, 2026-08-27: "i want the list.. query the models and then use
that." Every source here is a provider row; no fixtures and no fallbacks -- a
source that cannot be enumerated right now reports ``unavailable`` with the
reason, never a stale pretend-list.
"""

from __future__ import annotations

from dataclasses import replace
from uuid import UUID

from fastapi import APIRouter, Request
from pydantic import BaseModel

from ge_api.deps import CoreServices, CurrentUser, DbSession, ModelCatalogs
from ge_api.services.credentials import credential_health, list_credentials
from ge_api.services.endpoints import endpoint_catalog, reprobe_stale_endpoints
from ge_api.services.model_catalogs import (
    borrowed_catalog,
    credential_scope,
    selected_account_catalog,
    surface_catalogs,
)
from ge_api.services.platform_spend import may_spend_platform
from ge_core.adapters.litellm_proxy import LiteLlmProxyError
from ge_core.models.credential import RUNNABLE_HEALTH
from ge_core.models.model_providers import (
    AccessMode,
    CatalogSource,
    JudgeSelector,
    ModelProvider,
    ModelSurface,
    judge_billed_by_platform_gateway,
)
from ge_core.models.platform_gateway_providers import PLATFORM_GATEWAY_PROVIDERS
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogUnavailableReason,
    ModelCatalog,
)

router = APIRouter(prefix="/judges", tags=["judges"])


class JudgeModelRead(BaseModel):
    slug: str
    efforts: list[str] = []
    default_effort: str | None = None


class JudgeSourceRead(BaseModel):
    id: str
    state: str  # "live" | "static" | "unavailable"
    reason: CatalogUnavailableReason | None = None
    models: list[JudgeModelRead] = []
    label: str = ""
    credential_provider: str = ""
    access_mode: AccessMode = AccessMode.SUBSCRIPTION_CLI
    judge_selector: JudgeSelector = JudgeSelector.CLI_NAME
    #: False when the row needs no stored credential (self-hosted: the
    #: platform gateway key is the only key), so the client asks for none.
    credential_required: bool = True
    #: The REWARDKIT_JUDGE prefix for provider-route judges (`openrouter/<slug>`,
    #: `openai/<alias>`), read off the provider row rather than a client table.
    judge_route_prefix: str | None = None
    disabled_reason: str | None = None


class JudgeCatalogRead(BaseModel):
    sources: list[JudgeSourceRead]


async def _platform_judge_catalog(
    provider: ModelProvider, services: object
) -> ModelCatalog:
    """425 (Codex): a gateway-routed judge grades on the operator's synced
    platform rows, so its picker lists those, never the caller's own account."""
    platform = PLATFORM_GATEWAY_PROVIDERS[provider.id]
    proxy = getattr(services, "litellm_proxy", None)
    models: tuple = ()
    reason: CatalogUnavailableReason | None = None
    if proxy is None:
        reason = CatalogUnavailableReason.PROVIDER_UNAVAILABLE
    else:
        try:
            listed = await proxy.platform_models(platform)
        except LiteLlmProxyError:
            reason = CatalogUnavailableReason.PROVIDER_UNAVAILABLE
        else:
            prefix = f"{provider.harbor_model_prefix}/"
            models = tuple(
                replace(
                    model,
                    provider_model_id=model.provider_model_id.removeprefix(prefix),
                )
                for model in listed
                if model.availability_reason is None
                and model.provider_model_id.startswith(prefix)
            )
    return ModelCatalog(
        provider=provider.credential_provider,
        credential_id=None,
        endpoint="platform-gateway",
        freshness=CatalogFreshness.UNAVAILABLE if reason else CatalogFreshness.FRESH,
        models=models,
        observed_at=None,
        fresh_until=None,
        stale_until=None,
        provider_total=len(models),
        reason=reason,
    )


OWNERS_JUDGE_REASON = "This judge is billed to the platform key, which is the owner's."


def _owners_judge_catalog(provider: ModelProvider) -> ModelCatalog:
    """A platform-billed judge a non-owner may not spend on: listed, never fetched."""
    return ModelCatalog(
        provider=provider.credential_provider,
        credential_id=None,
        endpoint="platform-gateway",
        freshness=CatalogFreshness.UNAVAILABLE,
        models=(),
        observed_at=None,
        fresh_until=None,
        stale_until=None,
        provider_total=0,
    )


@router.get(
    "/models",
    response_model=JudgeCatalogRead,
    summary="Judge catalogs and source metadata, from the provider table",
)
async def judge_model_catalogs(
    principal: CurrentUser,
    session: DbSession,
    catalogs: ModelCatalogs,
    services: CoreServices,
    request: Request,
    credential_id: UUID | None = None,
) -> JudgeCatalogRead:
    await reprobe_stale_endpoints(
        session,
        services.secrets,
        services.settings,
        services.litellm_proxy,
        user_id=principal.user_id,
        transport=getattr(request.app.state, "endpoint_transport", None),
        resolver=getattr(request.app.state, "endpoint_resolver", None),
    )
    credentials = await list_credentials(session, user_id=principal.user_id)
    scope = credential_scope(catalogs.providers, credentials)
    # 441: gateway-billed judges list the platform rows, so their account
    # catalogs are never fetched only to be discarded.
    platform_judges = tuple(
        provider
        for provider in catalogs.providers_for(ModelSurface.JUDGE)
        if judge_billed_by_platform_gateway(provider)
    )
    owners_judges = (
        frozenset(provider.id for provider in platform_judges)
        if not may_spend_platform(principal, services.settings)
        else frozenset()
    )
    served, _ = await surface_catalogs(
        session,
        catalogs,
        ModelSurface.JUDGE,
        scope=scope,
        exclude=frozenset(provider.id for provider in platform_judges),
    )
    # Self-hosted judges are the caller's certified endpoint models, not a
    # credential-scoped provider fetch (ticket 144).
    served["self-hosted"] = await endpoint_catalog(
        session, user_id=principal.user_id, judge_only=True
    )
    for provider in platform_judges:
        served[provider.id] = (
            _owners_judge_catalog(provider)
            if provider.id in owners_judges
            else await _platform_judge_catalog(provider, services)
        )
    # The judge credential the caller picked lists its own sources, as on the
    # roster: another key picked for the whole path, or refused, never hides it.
    selected = next((c for c in credentials if c.credential_id == credential_id), None)
    if selected is not None and credential_health(selected) in RUNNABLE_HEALTH:
        for provider in catalogs.providers_for(ModelSurface.JUDGE):
            if (
                provider not in platform_judges
                and provider.credential_provider is selected.provider
                and (
                    (
                        selected.kind in provider.catalog_credential_kinds
                        and served[provider.id].credential_id != selected.credential_id
                    )
                    or borrowed_catalog(provider, served[provider.id], selected)
                )
            ):
                served[provider.id] = await selected_account_catalog(
                    session, catalogs, provider, selected
                )
    sources = []
    for provider in catalogs.providers_for(ModelSurface.JUDGE):
        catalog = served[provider.id]
        unavailable = catalog.freshness is CatalogFreshness.UNAVAILABLE
        sources.append(
            JudgeSourceRead(
                id=provider.id,
                state=(
                    "unavailable"
                    if unavailable
                    else (
                        "live"
                        if provider.catalog_source
                        in (CatalogSource.LIVE_ENUMERATED, CatalogSource.USER_LISTED)
                        else "static"
                    )
                ),
                reason=catalog.reason,
                models=[
                    JudgeModelRead(
                        slug=model.provider_model_id,
                        efforts=list(model.efforts),
                        default_effort=model.default_effort,
                    )
                    for model in catalog.models
                ],
                label=provider.label,
                credential_provider=provider.credential_provider.value,
                access_mode=provider.access_mode,
                judge_selector=provider.judge_selector,
                credential_required=(
                    bool(provider.credential_kinds)
                    and not provider.judge_via_platform_gateway
                ),
                judge_route_prefix=(
                    provider.judge_route_prefix
                    if provider.judge_selector is JudgeSelector.PROVIDER_ROUTE
                    else None
                ),
                disabled_reason=(
                    OWNERS_JUDGE_REASON
                    if provider.id in owners_judges
                    else provider.disabled_reason
                ),
            )
        )
    return JudgeCatalogRead(sources=sources)
