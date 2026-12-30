"""Build the viewer's judge catalog from the provider registry and stored lists."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import ModelEndpoint, UserCredential
from ge_api.services.api_proxy import proxy_catalog
from ge_api.services.credentials import credential_health
from ge_api.services.endpoints import endpoint_catalog
from ge_api.services.model_catalogs import (
    borrowed_catalog,
    credential_scope,
    selected_account_catalog,
    surface_catalogs,
)
from ge_api.services.owner_key_spend import may_spend_owner_keys
from ge_api.services.platform_catalogs import stored_gateway_models
from ge_cli_core.models.credential import GATEWAY_KINDS
from ge_cli_core.models.model_providers import (
    AccessMode,
    CatalogSource,
    JudgeSelector,
    ModelProvider,
    ModelSurface,
    judge_billed_by_platform_gateway,
)
from ge_cli_core.models.model_shapes import DEFAULT_JUDGE_EFFORT, OWN_KEY_JUDGE_WRAPPER
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.config import Settings
from ge_core.models.credential import RUNNABLE_HEALTH, CredentialKind
from ge_core.ports.identity import Principal
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    CatalogUnavailableReason,
    ModelCatalog,
)


def _judge_schema(schema: dict[str, Any]) -> None:
    """Preserve the published schema fields when the models have Python docstrings."""
    schema.pop("description", None)


class _JudgeRead(BaseModel):
    """Base for the stable judge response schemas."""

    model_config = ConfigDict(json_schema_extra=_judge_schema)


class JudgeModelRead(_JudgeRead):
    """One model and its admitted reasoning levels."""

    slug: str
    efforts: list[str] = []
    default_effort: str | None = None


class JudgeSourceRead(_JudgeRead):
    """One judge provider and the models it offers this viewer."""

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


class JudgeCatalogRead(_JudgeRead):
    """Judge sources in provider order."""

    sources: list[JudgeSourceRead]


def _holds_runnable_key(
    provider: ModelProvider, credentials: Sequence[UserCredential]
) -> bool:
    """Whether the caller has a usable API key of this row's provider of their own."""
    return any(
        credential.provider is provider.credential_provider
        and credential.kind in GATEWAY_KINDS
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
    provider: ModelProvider, gateway_id: str | None, session: AsyncSession
) -> ModelCatalog:
    """List the gateway's synced models under this judge's route prefix."""
    listed = (
        None
        if gateway_id is None
        else await stored_gateway_models(session, provider.id, gateway_id=gateway_id)
    )
    models: tuple[CatalogModel, ...] = ()
    reason: CatalogUnavailableReason | None = None
    if listed is None:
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
    """A platform-billed judge a non-owner may see but cannot spend on."""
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


def _judge_source(
    provider: ModelProvider,
    catalog: ModelCatalog,
    *,
    owners_only: bool,
    own_key_routing: bool,
) -> JudgeSourceRead:
    """Render a source with the provider's selector, efforts and eligibility."""
    unavailable = catalog.freshness is CatalogFreshness.UNAVAILABLE
    return JudgeSourceRead(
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
            bool(provider.credential_kinds) and not provider.judge_via_platform_gateway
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
        credential_kinds=list(provider.judge_kinds(own_key=own_key_routing)),
        effort_selector=provider.judge_effort_env,
        effort_values=sorted(provider.judge_unlisted_levels),
        default_effort=(DEFAULT_JUDGE_EFFORT if provider.judge_effort_env else None),
        disabled_reason=_disabled_reason(
            provider,
            owners_only=owners_only,
            own_key_routing=own_key_routing,
        ),
    )


@dataclass(frozen=True)
class JudgeCatalogProjection:
    """Default judge sources, selected-credential overrides and shared models."""

    sources: dict[str, JudgeSourceRead]
    overrides: dict[UUID, dict[str, JudgeSourceRead]]
    shared_models: frozenset[str]

    def for_credential(self, credential_id: UUID | None) -> JudgeCatalogRead:
        """Overlay the credential's sources while keeping the default provider order."""
        overrides = self.overrides.get(credential_id, {}) if credential_id else {}
        return JudgeCatalogRead(
            sources=[
                overrides.get(name, source) for name, source in self.sources.items()
            ]
        )


async def _selected_catalog(
    session: AsyncSession,
    catalogs: ModelCatalogService,
    provider: ModelProvider,
    base: ModelCatalog,
    selected: UserCredential,
) -> ModelCatalog | None:
    """Find the selected credential's override on a provider row it can enumerate."""
    if selected.provider is not provider.credential_provider:
        return None
    if (
        selected.kind is CredentialKind.API_PROXY
        and selected.kind in provider.cli_kinds
    ):
        return proxy_catalog(selected)
    if (
        selected.kind in provider.catalog_credential_kinds
        and base.credential_id != selected.credential_id
    ) or borrowed_catalog(provider, base, selected):
        return await selected_account_catalog(session, catalogs, provider, selected)
    return None


async def build_judge_catalogs(
    session: AsyncSession,
    catalogs: ModelCatalogService,
    principal: Principal,
    credentials: Sequence[UserCredential],
    *,
    settings: Settings,
    gateway_available: bool,
    gateway_id: str | None,
    credential_ids: Collection[UUID],
    endpoints: Sequence[ModelEndpoint] | None = None,
) -> JudgeCatalogProjection:
    """Read default and selected judge sources for the caller's own credentials."""
    providers = catalogs.providers_for(ModelSurface.JUDGE)
    platform_judges = {
        provider.id
        for provider in providers
        if judge_billed_by_platform_gateway(provider)
    }
    owners_judges = (
        platform_judges if not may_spend_owner_keys(principal, settings) else set()
    )
    served, _ = await surface_catalogs(
        session,
        catalogs,
        ModelSurface.JUDGE,
        scope=credential_scope(catalogs.providers, credentials),
        exclude=frozenset(platform_judges),
    )
    served["self-hosted"] = await endpoint_catalog(
        session, user_id=principal.user_id, judge_only=True, endpoints=endpoints
    )
    for provider in providers:
        if provider.id in platform_judges:
            served[provider.id] = (
                _owners_judge_catalog(provider)
                if provider.id in owners_judges
                else await _platform_judge_catalog(provider, gateway_id, session)
            )

    alternates: dict[UUID, dict[str, ModelCatalog]] = {}
    for selected in credentials:
        if (
            selected.credential_id not in credential_ids
            or credential_health(selected) not in RUNNABLE_HEALTH
        ):
            continue
        for provider in providers:
            override = await _selected_catalog(
                session, catalogs, provider, served[provider.id], selected
            )
            if override is not None:
                alternates.setdefault(selected.credential_id, {})[provider.id] = (
                    override
                )

    own_key_routing = gateway_available and settings.cheaperinference_byok_enabled

    def render(provider: ModelProvider, catalog: ModelCatalog) -> JudgeSourceRead:
        """Apply the viewer's current eligibility to a default or picked catalog."""
        return _judge_source(
            provider,
            catalog,
            owners_only=provider.id in owners_judges
            and not (own_key_routing and _holds_runnable_key(provider, credentials)),
            own_key_routing=own_key_routing,
        )

    sources = {
        provider.id: render(provider, served[provider.id]) for provider in providers
    }
    overrides = {}
    for key, picked in alternates.items():
        overrides[key] = {
            provider.id: source
            for provider in providers
            if provider.id in picked
            and (source := render(provider, picked[provider.id]))
            != sources[provider.id]
        }
    shared = (platform_judges - owners_judges) | set(catalogs.stored_provider_ids())
    return JudgeCatalogProjection(
        sources,
        overrides,
        frozenset(
            name
            for name in shared
            if name in sources
            and served[name].credential_id is None
            and sources[name].models
        ),
    )
