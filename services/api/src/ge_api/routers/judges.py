"""Judge catalogs, projected from the one catalog service (ticket 138.A).

Principal ruling, 2026-08-27: "i want the list.. query the models and then use
that." Every source here is a provider row; no fixtures and no fallbacks -- a
source that cannot be enumerated right now reports ``unavailable`` with the
reason, never a stale pretend-list.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from functools import partial
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Request
from pydantic import BaseModel

from ge_api.db.session import get_sessionmaker
from ge_api.db.tables import UserCredential
from ge_api.deps import CoreServices, CurrentUser, DbSession, ModelCatalogs
from ge_api.services.credentials import credential_health, list_credentials
from ge_api.services.endpoints import endpoint_catalog, reprobe_stale_endpoints
from ge_api.services.live_changes import wake_platform_model_pages
from ge_api.services.model_catalogs import (
    borrowed_catalog,
    credential_scope,
    selected_account_catalog,
    surface_catalogs,
)
from ge_api.services.owner_key_spend import may_spend_owner_keys
from ge_core.adapters.litellm_proxy import LiteLlmProxyError
from ge_core.models.credential import RUNNABLE_HEALTH, CredentialKind
from ge_core.models.model_providers import (
    AccessMode,
    CatalogSource,
    JudgeSelector,
    ModelProvider,
    ModelSurface,
    judge_billed_by_platform_gateway,
)
from ge_core.models.model_shapes import DEFAULT_JUDGE_EFFORT, OWN_KEY_JUDGE_WRAPPER
from ge_core.models.platform_gateway_providers import PLATFORM_GATEWAY_PROVIDERS
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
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
    #: The prefix a picked saved API key uses instead: every key reaches its judge
    #: through the gateway. `None` when the gateway cannot call this provider.
    own_key_route_prefix: str | None = None
    #: The stored kinds this row can run on, so an API-key row lists API keys only.
    credential_kinds: list[CredentialKind] = []
    disabled_reason: str | None = None
    #: The env selector carrying this judge's level, and the levels a model whose own
    #: `JudgeModelRead.efforts` is empty runs at (none on agy: its slugs carry theirs).
    effort_selector: str | None = None
    effort_values: list[str] = []
    #: The level a launch that names none gives this judge, where its model takes it.
    default_effort: str | None = None


class JudgeCatalogRead(BaseModel):
    sources: list[JudgeSourceRead]


def _holds_runnable_key(
    provider: ModelProvider, credentials: Sequence[UserCredential]
) -> bool:
    """Whether the caller has a usable API key of this row's provider of their own."""
    return any(
        credential.provider is provider.credential_provider
        and credential.kind is CredentialKind.API_KEY
        and credential_health(credential) in RUNNABLE_HEALTH
        for credential in credentials
    )


def _judge_model(provider: ModelProvider, model: CatalogModel) -> JudgeModelRead:
    """*model* with only the levels its judge's selector admits (DeepSeek lists max)."""
    admitted = provider.judge_effort_values
    return JudgeModelRead(
        slug=model.provider_model_id,
        efforts=[effort for effort in model.efforts if effort in admitted],
        default_effort=model.default_effort
        if model.default_effort in admitted
        else None,
    )


def _disabled_reason(
    provider: ModelProvider, *, owners_only: bool, own_key_routing: bool
) -> str | None:
    """Why this judge row cannot be picked, if it cannot."""
    if owners_only:
        return OWNERS_JUDGE_REASON
    if provider.judge_route_wrapper == OWN_KEY_JUDGE_WRAPPER and not own_key_routing:
        return OWN_KEY_JUDGE_OFF_REASON
    return provider.disabled_reason


async def _platform_judge_catalog(
    provider: ModelProvider,
    services: object,
    on_change: Callable[[], Awaitable[None]],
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
            listed = await proxy.platform_models(platform, on_change=on_change)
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


OWNERS_JUDGE_REASON = "This judge is billed to the owner's own key."
OWN_KEY_JUDGE_OFF_REASON = (
    "A judge on a saved API key needs the gateway, which is off here."
)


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
    background: BackgroundTasks,
    credential_id: UUID | None = None,
) -> JudgeCatalogRead:
    """Each judge source's catalog; stale public endpoints are re-probed only after
    the response is sent."""
    sessions = getattr(request.app.state, "sessionmaker", None) or get_sessionmaker()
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
        if not may_spend_owner_keys(principal, services.settings)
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
            else await _platform_judge_catalog(
                provider, services, partial(wake_platform_model_pages, sessions)
            )
        )
    # The judge credential the caller picked lists its own sources, as on the
    # roster: another key picked for the whole path, or refused, never hides it.
    selected = next((c for c in credentials if c.credential_id == credential_id), None)
    if selected is not None and credential_health(selected) in RUNNABLE_HEALTH:
        for provider in catalogs.providers_for(ModelSurface.JUDGE):
            # A platform row with the caller's own key picked lists that key's models.
            if provider.credential_provider is selected.provider and (
                (
                    selected.kind in provider.catalog_credential_kinds
                    and served[provider.id].credential_id != selected.credential_id
                )
                or borrowed_catalog(provider, served[provider.id], selected)
            ):
                served[provider.id] = await selected_account_catalog(
                    session, catalogs, provider, selected
                )
    own_key_routing = (
        services.gateway_route_lifecycle is not None
        and services.settings.cheaperinference_byok_enabled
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
                models=[_judge_model(provider, model) for model in catalog.models],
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
                own_key_route_prefix=(
                    provider.own_key_judge_prefix
                    if own_key_routing and provider.serves(ModelSurface.JUDGE)
                    else None
                ),
                credential_kinds=list(provider.credential_kinds),
                effort_selector=provider.judge_effort_env,
                effort_values=sorted(provider.judge_unlisted_levels),
                default_effort=(
                    DEFAULT_JUDGE_EFFORT if provider.judge_effort_env else None
                ),
                disabled_reason=_disabled_reason(
                    provider,
                    owners_only=provider.id in owners_judges
                    and not (
                        own_key_routing and _holds_runnable_key(provider, credentials)
                    ),
                    own_key_routing=own_key_routing,
                ),
            )
        )
    return JudgeCatalogRead(sources=sources)
