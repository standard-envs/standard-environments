"""Resolve Harbor's native roster against one caller's credential metadata."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import islice
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.adapters.harbor_roster import (
    native_agent_definitions,
    native_key_provider,
    resolves_openrouter_model,
    routes_openrouter_model,
)
from ge_api.db.tables import UserCredential
from ge_api.schemas import (
    AgentCredentialChoiceRead,
    AgentModelCatalogRead,
    AgentModelRouteRead,
    AgentRosterRead,
    HarnessRoutingRead,
    HarnessVersionsRead,
    LaunchOptionRead,
)
from ge_api.services.agent_catalog_reads import (
    _catalog_model,
    _deferred_catalog,
    _live_catalog,
    _own_key_choices,
    _platform_gateway_catalog,
)
from ge_api.services.api_proxy import proxy_catalog
from ge_api.services.credentials import (
    credential_health,
    list_credentials,
    preferred_credential,
    unusable_reason,
)
from ge_api.services.endpoints import endpoint_catalog
from ge_api.services.harness_releases import last_synced_at, live_release_versions
from ge_api.services.model_catalogs import (
    borrowed_catalog,
    credential_scope,
    listing_key,
    rejected_elsewhere,
    selected_account_catalog,
    surface_catalogs,
    user_listed_catalog,
)
from ge_api.services.own_key_catalogs import own_key_catalogs, routable_keys
from ge_api.services.owner_key_spend import may_spend_owner_keys
from ge_api.services.platform_catalogs import gateway_providers, stored_gateway_models
from ge_api.services.plugin_runs import own_key_gateway_pair, plugin_gateway_channel
from ge_api.settings import CredentialModelCatalog
from ge_cli_core.models.credential import GATEWAY_KINDS
from ge_cli_core.models.model_providers import (
    CatalogSource,
    ModelSurface,
    gateway_only_credential_providers,
)
from ge_cli_core.models.model_shapes import gateway_selection_id
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.config import Settings
from ge_core.harbor.harness_registry import HarnessRegistryRow, HarnessRegistryView
from ge_core.harbor.harness_releases import harness_release
from ge_core.harbor.launch_options import (
    LaunchOptionRefused,
    plugin_launch_options,
    user_facing_launch_options,
)
from ge_core.harbor.provider_support import (
    HARBOR_PINNED_VERSION,
    OPENROUTER_API_KEY_ENV,
    compaction_setting_for,
    harness_accepts_provider,
    harness_admits_model,
    harness_is_credentialless,
    harness_key_path_is_reachable,
    launch_proxy_supported,
    offers_proxy,
    supports_proxy,
)
from ge_core.models.agent_roster import (
    AgentAvailability,
    ModelCatalogState,
    NativeAgentDefinition,
)
from ge_core.models.credential import (
    RUNNABLE_HEALTH,
    CredentialKind,
    CredentialProvider,
    credential_source_for,
    subscription_max_concurrency_default,
)
from ge_core.pinned_clis import pinned_cli
from ge_core.ports.gateway_route import GatewayProtocol
from ge_core.ports.identity import Principal
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    ModelCatalog,
)

__all__ = ["ViewerRosterReads", "list_agent_roster", "viewer_roster"]


_OPENROUTER = CredentialProvider.OPENROUTER.value
_UNPROVEN_CREDENTIAL_PATH = (
    "Pinned Harbor does not declare one supported credential provider for this "
    "agent; provider-selectable models are not offered until their credential "
    "path can be proven."
)


def _unproven_credential_path_reason(
    name: str, *, declared_but_refused: bool, key_path_unreachable: bool
) -> str:
    """Say which half of the proof is missing, not merely that one is.

    Only reached when the agent declares no credential provider of its own, so
    the generic sentence stays true in all three cases.  The specific halves
    are what tell an operator whether the answer is a different harness or a
    different provider.
    """
    if key_path_unreachable:
        return (
            f"Pinned Harbor {HARBOR_PINNED_VERSION} {name} reads "
            f"{OPENROUTER_API_KEY_ENV} from the process environment, which the "
            "platform never populates; the credential reaches Harbor only "
            "through the agent's configured env."
        )
    if declared_but_refused:
        return (
            f"Pinned Harbor {HARBOR_PINNED_VERSION} {name} does not accept "
            f"provider {CredentialProvider.OPENROUTER.value}, and declares no "
            "supported credential provider of its own; provider-selectable "
            "models are not offered until their credential path can be proven."
        )
    return _UNPROVEN_CREDENTIAL_PATH


def _routing_facts(
    row: HarnessRegistryRow,
    *,
    registry: HarnessRegistryView,
    evidence_error: str | None,
) -> HarnessRoutingRead:
    return HarnessRoutingRead(
        classification=row.classification,
        routing_mechanism=row.routing_mechanism,
        accepted_providers=list(row.accepted_providers),
        model_name_separator=row.model_name_separator,
        credential_channel=row.credential_channel,
        source_sha256=row.source_sha256,
        gateway_blocker=row.gateway_blocker,
        gateway_smoke_proven=row.gateway_smoke_proven,
        gateway_smoke_model=row.gateway_smoke_model,
        self_hosted_smoke_proven=row.self_hosted_smoke_proven,
        self_hosted_smoke_model=row.self_hosted_smoke_model,
        evidence_freshness=registry.freshness,
        evidence_error=evidence_error,
    )


def _openrouter_compatible(
    definition: Any, catalog: ModelCatalog | None, *, include_models: bool = True
) -> list[CatalogModel]:
    """Models of a served OpenRouter catalog that route through this harness; a read
    that lists no models stops at the first, which is all its verdict asks."""
    if catalog is None:
        return []
    routed = (
        model
        for model in catalog.models
        if routes_openrouter_model(definition, model.harbor_model_name)
    )
    return list(routed if include_models else islice(routed, 1))


async def _harness_versions(
    session: AsyncSession, harness: str
) -> HarnessVersionsRead | None:
    """The picker's live releases, or None when the harness cannot be pinned."""
    if harness_release(harness) is None:
        return None
    versions = await live_release_versions(session, harness)
    return HarnessVersionsRead(
        versions=versions,
        newest_version=versions[0] if versions else None,
        synced_at=await last_synced_at(session, harness),
    )


def _launch_options(
    definition: NativeAgentDefinition, *, plugin_picks: bool = False
) -> list[LaunchOptionRead]:
    """A degraded definition skips discovery and a loader failure yields none:
    the roster degrades, it never turns into a 500 (Codex, PR 387)."""
    if definition.error is not None or definition.discovery_fallback:
        return []
    try:
        options = (
            plugin_launch_options(definition.name)
            if plugin_picks
            else user_facing_launch_options(definition.name)
        )
    except (LaunchOptionRefused, ImportError, ValueError):
        return []
    return [
        LaunchOptionRead(
            name=option.name,
            kind=option.kind,
            choices=list(option.choices),
            default=option.default,
            source=option.source,
            catalog_field=option.catalog_field,
            required=option.required,
            gateway_providers=list(option.gateway_providers),
        )
        for option in options
    ]


def _accepts_model_effort(catalogs: ModelCatalogService, harness: str) -> bool:
    """The provider row, not the harness name, says whether an effort kwarg exists."""
    row = catalogs.provider_for_harness(harness)
    return row is not None and row.effort_agent_kwarg is not None


def _unread_catalogs(
    catalogs: ModelCatalogService, *, only: str | None, include_models: bool
) -> frozenset[str]:
    """Run-surface catalogs this read never needs: a deferred read keeps the OpenRouter
    list, one agent skips other CLIs, and stored lists are read per choice."""
    return frozenset(
        provider.id
        for provider in catalogs.providers_for(ModelSurface.RUN)
        if (not include_models and provider.id != _OPENROUTER)
        or (only is not None and provider.harness not in (None, only))
        or provider.catalog_source is CatalogSource.USER_LISTED
    )


def _offered_credentials(
    runnable: Sequence[UserCredential], preferred: UserCredential | None
) -> list[UserCredential]:
    """Every runnable credential: preferred, then most recently used, then newest."""
    # Review 1780 (raised twice): no cap here; the owner removed the cap of eight on
    # 2026-11-12. A read derives only the lists asked for (#1784), not every key's.
    floor = datetime.min.replace(tzinfo=UTC)
    return sorted(
        runnable,
        key=lambda c: (
            c is not preferred,
            -(c.last_used_at or floor).timestamp(),
            -c.created_at.timestamp(),
        ),
    )


def _credential_choice(
    credential: UserCredential,
    catalog: AgentModelCatalogRead,
    *,
    preferred: bool,
) -> AgentCredentialChoiceRead:
    """One key or sign-in a launch can pick, with the models it lists."""
    return AgentCredentialChoiceRead(
        credential_id=credential.credential_id,
        provider=credential.provider,
        kind=credential.kind,
        source=credential_source_for(credential.kind),
        label=credential.label,
        preferred=preferred,
        model_catalog=catalog,
        default_max_concurrency=(
            subscription_max_concurrency_default(credential.provider, credential.kind)
            if credential.kind is CredentialKind.OAUTH_SUBSCRIPTION
            else None
        ),
    )


def _openrouter_key_choices(
    definition: NativeAgentDefinition,
    keys: Sequence[UserCredential],
    catalog: ModelCatalog | None,
    *,
    preferred: UserCredential | None,
    listed: frozenset[UUID],
) -> list[AgentCredentialChoiceRead]:
    """OpenRouter keys as choices; only the `listed` ids carry the routed models."""
    routed = _openrouter_compatible(definition, catalog) if listed else []
    return [
        _credential_choice(
            key,
            _live_catalog(catalog, routed)
            if catalog is not None and key.credential_id in listed
            else _deferred_catalog(definition),
            preferred=key is preferred,
        )
        for key in _offered_credentials(keys, None)
    ]


def _proxy_list(definition: Any, proxy: UserCredential) -> AgentModelCatalogRead:
    """The models a saved CLI *proxy* serves that this harness runs."""
    snapshot = proxy_catalog(proxy)
    return _live_catalog(
        snapshot,
        [
            model
            for model in snapshot.models
            if harness_admits_model(definition.name, model.provider_model_id)
        ],
    )


async def _native_catalog_for(
    selected: UserCredential,
    *,
    session: AsyncSession,
    definition: Any,
    catalogs: ModelCatalogService,
    served: Mapping[str, ModelCatalog],
    provider_by_credential_path: Mapping[tuple[Any, Any], Any],
    catalog_by_credential_path: Mapping[tuple[Any, Any], CredentialModelCatalog],
    harness_version: str | None = None,
) -> AgentModelCatalogRead:
    """The catalog one credential path derives (live row over the settings list,
    unavailability shown); a `USER_LISTED` row reads its list at `harness_version`."""
    if selected.kind is CredentialKind.API_PROXY:
        return _proxy_list(definition, selected)
    row = catalogs.provider_for_harness(definition.name)
    if (
        row is not None
        and row.catalog_source is CatalogSource.USER_LISTED
        and selected.provider is row.credential_provider
    ):
        listed = await user_listed_catalog(
            session, row, selected, version=harness_version
        )
        return _live_catalog(listed, list(listed.models)).model_copy(
            update={"user_listed": True}
            | (
                {"listed_release": listed.listed_release}
                if listed.listed_release is not None
                else {}
            )
        )
    served_row = served.get(row.id) if row is not None else None
    if served_row is None:
        cred_row = provider_by_credential_path.get((selected.provider, selected.kind))
        if cred_row is not None:
            row, served_row = cred_row, served.get(cred_row.id)
    if row is not None and (
        (served_row is not None and borrowed_catalog(row, served_row, selected))
        or (
            selected.kind in row.catalog_credential_kinds
            and (
                served_row is None or served_row.credential_id != selected.credential_id
            )
        )
        or (
            served_row is not None
            and selected.kind in row.credential_kinds
            and rejected_elsewhere(served_row, selected)
        )
    ):
        # Account-scoped catalog (PR 379 review): enumerate with this credential,
        # not with the one `credential_scope` picked for the whole path; a sibling
        # key the provider rejected never hides this choice's list (Codex, 391 r3).
        served_row = await selected_account_catalog(session, catalogs, row, selected)
    if served_row is not None:
        return _live_catalog(served_row, list(served_row.models))
    static = catalog_by_credential_path.get((selected.provider, selected.kind))
    if static is not None:
        return AgentModelCatalogRead(
            state=ModelCatalogState.CREDENTIAL_DERIVED, choices=list(static.choices)
        )
    return AgentModelCatalogRead(state=definition.model_catalog_state, choices=[])


def _compaction_facts(harness: str) -> dict[str, Any]:
    """The roster's compaction fields for a harness: whether its row states a
    setting, and the context lengths that setting lands on."""
    setting = compaction_setting_for(harness)
    if setting is None:
        return {"compaction": False}
    return {
        "compaction": True,
        "compaction_least_context": setting.least_context,
        "compaction_most_context": setting.most_context,
    }


def _own_key_route(
    credential: UserCredential, catalog: ModelCatalog | None, *, models: bool = False
) -> AgentModelRouteRead:
    """The gateway route one of the caller's API keys funds, with that key's models, or
    none when this read did not list them (#1784); `models` keeps a whole fresh list."""
    if catalog is None:
        listed = AgentModelCatalogRead(
            state=ModelCatalogState.GATEWAY_PROVEN, choices=[]
        )
    else:
        fresh = (
            list(catalog.models) if catalog.freshness is CatalogFreshness.FRESH else []
        )
        # This account catalog repeats for every proven harness in the legacy list
        # envelope, so only a stored card's picked keys keep their objects (STA-872).
        listed = _live_catalog(
            catalog, fresh, state=ModelCatalogState.GATEWAY_PROVEN, include_models=False
        )
        # A live list's deadline would pass on a card nothing rebuilds; a stored one has
        # none and changes only when re-listed, which rebuilds the card (STA-872).
        if models and fresh and catalog.fresh_until is None and not listed.truncated:
            listed = listed.model_copy(
                update={"models": [_catalog_model(model) for model in fresh]}
            )
        listed = _own_key_choices(listed)
    return AgentModelRouteRead(
        funding_route="byo_api_key",
        provider=credential.provider,
        credential_id=credential.credential_id,
        credential_label=credential.label,
        gateway="litellm",
        catalog=listed,
    )


def _plugin_keys(
    name: str, credentials: Sequence[UserCredential], native: CredentialProvider | None
) -> list[UserCredential]:
    """The caller's runnable API keys a plugin run of harness *name* admits through the
    gateway; a key *name* takes natively is offered by its own credential path."""
    return [
        credential
        for credential in credentials
        if credential.kind in GATEWAY_KINDS
        and credential.provider is not native
        and credential_health(credential) in RUNNABLE_HEALTH
        and all(own_key_gateway_pair(name, credential))
    ]


@dataclass(frozen=True)
class ViewerRosterReads:
    """Deployment reads shared by REST and the stored roster builder."""

    catalogs: ModelCatalogService
    registry: HarnessRegistryView
    settings: Settings
    model_catalogs: Sequence[CredentialModelCatalog]
    gateway_available: bool
    gateway_id: str | None = None


async def viewer_roster(
    session: AsyncSession,
    reads: ViewerRosterReads,
    principal: Principal,
    *,
    only: str | None = None,
    include_models: bool = True,
    plugin_picks: bool = False,
    credential_ids: frozenset[UUID] = frozenset(),
    harness_version: str | None = None,
    credentials: Sequence[UserCredential] | None = None,
    self_hosted_catalog: ModelCatalog | None = None,
    gateway_id: str | None = None,
    for_pick_card: bool = False,
) -> list[AgentRosterRead]:
    """Build a viewer's roster, reusing the vault snapshot when supplied; only a stored
    card's build sets `for_pick_card`, which keeps named keys' whole lists (STA-872)."""
    owner_keys_routes = may_spend_owner_keys(principal, reads.settings)
    platform_gateway_models: list[CatalogModel] = []
    # Only the owner's full trial read lists the platform gateway's stored models.
    if (
        include_models
        and owner_keys_routes
        and not plugin_picks
        and reads.gateway_available
        and gateway_id is not None
    ):
        for provider_id in gateway_providers():
            stored = await stored_gateway_models(
                session, provider_id, gateway_id=gateway_id
            )
            platform_gateway_models.extend(stored or ())
    # A plugin pick lists no self-hosted model, so it reads no endpoint.
    if self_hosted_catalog is None and not plugin_picks:
        self_hosted_catalog = await endpoint_catalog(session, user_id=principal.user_id)
    return await list_agent_roster(
        session,
        user_id=principal.user_id,
        catalogs=reads.catalogs,
        model_catalogs=reads.model_catalogs,
        harness_registry=reads.registry,
        platform_gateway_available=reads.gateway_available,
        platform_gateway_models=tuple(platform_gateway_models),
        self_hosted_catalog=self_hosted_catalog,
        cheaperinference_byok_enabled=reads.settings.cheaperinference_byok_enabled,
        harness_versions_enabled=reads.settings.harness_versions_enabled,
        owner_keys_routes=owner_keys_routes,
        only=only,
        include_models=include_models,
        harness_version=harness_version,
        plugin_picks=plugin_picks,
        credential_ids=credential_ids,
        credentials=credentials,
        for_pick_card=for_pick_card,
    )


async def list_agent_roster(
    session: AsyncSession,
    *,
    user_id: str,
    catalogs: ModelCatalogService,
    model_catalogs: Sequence[CredentialModelCatalog] = (),
    harness_registry: HarnessRegistryView | None = None,
    platform_gateway_available: bool = False,
    platform_gateway_models: Sequence[CatalogModel] = (),
    self_hosted_catalog: ModelCatalog | None = None,
    cheaperinference_byok_enabled: bool = False,
    harness_versions_enabled: bool = False,
    owner_keys_routes: bool = True,
    only: str | None = None,
    include_models: bool = True,
    harness_version: str | None = None,
    plugin_picks: bool = False,
    # A keyword like the rest (#1784 review): every argument is keyword-only with
    # a default and callers pass names, so a sixteenth risks no misordered call;
    # an options object would change every caller's shape and no behaviour.
    credential_ids: frozenset[UUID] = frozenset(),
    credentials: Sequence[UserCredential] | None = None,
    for_pick_card: bool = False,
) -> list[AgentRosterRead]:
    """`only` is one agent at `harness_version`; `plugin_picks` adds plugin picks;
    models load for the preferred and `credential_ids`; `credentials` is pre-read."""
    harness_registry = harness_registry or HarnessRegistryView.unavailable(
        "retained harness registry not supplied"
    )
    if plugin_picks:
        # A plugin runs on the caller's own sign-in or API key: a platform-funded or
        # self-hosted route has no credential, and a pick without one is never saved.
        owner_keys_routes, self_hosted_catalog = False, None
    if credentials is None:
        credentials = await list_credentials(session, user_id=user_id)
    catalog_by_credential_path = {
        (catalog.provider, catalog.kind): catalog for catalog in model_catalogs
    }
    # A harness-less live provider (191: `openai`, `google`) serves agents by
    # credential path (`qwen-coder`, `gemini-cli`) instead of a pinned harness.
    provider_by_credential_path = {
        (provider.credential_provider, kind): provider
        for provider in catalogs.providers.values()
        if provider.harness is None
        for kind in provider.credential_kinds
    }
    gateway_only = gateway_only_credential_providers()
    catalog_credentials = (
        credentials
        if cheaperinference_byok_enabled
        else [
            credential
            for credential in credentials
            if credential.provider not in gateway_only
        ]
    )
    scope = credential_scope(catalogs.providers, catalog_credentials)
    served, revoked = await surface_catalogs(
        session,
        catalogs,
        ModelSurface.RUN,
        scope=scope,
        exclude=_unread_catalogs(catalogs, only=only, include_models=include_models),
    )
    openrouter_candidates = [
        credential
        for credential in credentials
        if credential.provider is CredentialProvider.OPENROUTER
        and credential.kind is CredentialKind.API_KEY
    ]
    openrouter_runnable = [
        credential
        for credential in openrouter_candidates
        if credential_health(credential) in RUNNABLE_HEALTH
    ]
    openrouter_selected = preferred_credential(openrouter_runnable)
    # A catalog only exists once exactly one runnable credential names it; the
    # branches below distinguish that from "fetched and unavailable".
    openrouter_catalog: ModelCatalog | None = (
        served.get(_OPENROUTER) if _OPENROUTER in scope.refs else None
    )
    openrouter_catalog_revoked = _OPENROUTER in revoked
    # The platform's own public OpenRouter catalog (193): served regardless of
    # whether this caller holds a BYO credential, unlike `openrouter_catalog`.
    platform_openrouter_catalog: ModelCatalog | None = served.get(_OPENROUTER)
    # None marks a key this read offers without listing its models.
    byok_catalogs: list[tuple[UserCredential, ModelCatalog | None]] = (
        await own_key_catalogs(session, catalogs, credentials, credential_ids)
        if cheaperinference_byok_enabled and include_models
        else []
    )

    trial_keys = (
        routable_keys(catalogs.providers, credentials)
        if cheaperinference_byok_enabled
        else []
    )

    rows: list[AgentRosterRead] = []
    registry_rows = harness_registry.by_name()
    evidence_error = harness_registry.error
    for definition in native_agent_definitions():
        if only is not None and definition.name != only:
            continue
        registry_row = registry_rows.get(definition.name) or harness_registry.row_for(
            definition.name
        )
        provider = definition.credential_provider
        candidates = [
            credential
            for credential in credentials
            if provider is not None
            and credential.provider is provider
            and credential.kind in definition.credential_kinds
        ]
        runnable = [
            credential
            for credential in candidates
            if credential_health(credential) in RUNNABLE_HEALTH
        ]
        runnable_selected = preferred_credential(runnable)
        # 2026-12-24: the maker's own sign-in, key or proxy leads saved OpenRouter keys,
        # marked or not; several unmarked ask. Only grok-build takes both.
        own_credential = bool(runnable) and (
            provider is not CredentialProvider.OPENROUTER
        )
        # Other providers are available by explicit choice only.
        if definition.error is None and (
            plugin_gateway_channel(definition.name, proxy=True)
            if plugin_picks
            else supports_proxy(definition.name)
        ):
            runnable.extend(
                c
                for c in credentials
                if c.kind is CredentialKind.API_PROXY
                and c.provider is not provider
                and offers_proxy(definition.name, c.provider)
                and credential_health(c) in RUNNABLE_HEALTH
            )
        offered = _offered_credentials(runnable, runnable_selected)
        named_proxies = [
            _credential_choice(
                key,
                # As for the logins above, only one the read names brings its models.
                _proxy_list(definition, key)
                if key.credential_id in credential_ids
                else _deferred_catalog(definition),
                preferred=False,
            )
            for key in credentials
            # Only a row read by itself has them: a page of every harness repeats them.
            if only is not None
            and include_models
            and not plugin_picks
            and definition.error is None
            and key.kind is CredentialKind.API_PROXY
            and key not in offered
            and launch_proxy_supported(definition.name, key.provider)
            and credential_health(key) in RUNNABLE_HEALTH
        ]
        probe = "openrouter/__ge_catalog_probe__"
        # A plugin run takes no OpenRouter key directly: a CLI with a gateway route
        # lists it in `model_routes`, and the rest sign in (STA-1471).
        cli = pinned_cli(definition.name) if plugin_picks else None
        openrouter_path = routes_openrouter_model(definition, probe) and not (
            cli and cli.run
        )
        # The public OpenRouter list every key enumerates (193); a choice's
        # catalog is that list filtered through the pinned Harbor route.
        public_openrouter = openrouter_catalog or platform_openrouter_catalog
        listed_row = catalogs.provider_for_harness(definition.name)
        if (
            not harness_versions_enabled
            and include_models
            and harness_version is not None
            and listed_row is not None
            and listed_row.catalog_source is CatalogSource.USER_LISTED
            and any(key.provider is listed_row.credential_provider for key in offered)
        ):
            # With the picker off, a stored list still validates its release
            # even when several sign-ins leave no list selected (#1784).
            await listing_key(session, listed_row, harness_version)

        # Sequential on purpose: each call may refresh() a row on the shared
        # AsyncSession, which forbids concurrent operations (Devin, PR 379 r3).
        choice_catalogs: list[AgentModelCatalogRead] = []
        native_catalogs: dict[UUID, AgentModelCatalogRead] = {}
        for credential in offered:
            # Every key is offered; only preferred and named keys cost a read (#1784):
            # the web, the only reader of these lists, names each card's key.
            if not include_models or (
                credential is not runnable_selected
                and credential.credential_id not in credential_ids
            ):
                # Review finding shown invalid: as on main, a choice is offered from its
                # pre-await check, and a revocation during the read only blanks its list
                # (selected_account_catalog); a deferred choice has no list to blank.
                choice_catalogs.append(_deferred_catalog(definition))
                continue
            if (
                openrouter_path
                and credential.provider is CredentialProvider.OPENROUTER
                and public_openrouter is not None
            ):
                choice_catalogs.append(
                    _live_catalog(
                        public_openrouter,
                        _openrouter_compatible(definition, public_openrouter),
                    )
                )
                continue
            native_catalogs[credential.credential_id] = await _native_catalog_for(
                credential,
                session=session,
                definition=definition,
                catalogs=catalogs,
                served=served,
                provider_by_credential_path=provider_by_credential_path,
                catalog_by_credential_path=catalog_by_credential_path,
                harness_version=harness_version,
            )
            choice_catalogs.append(native_catalogs[credential.credential_id])
        credential_choices = [
            _credential_choice(
                credential, choice_catalog, preferred=credential is runnable_selected
            )
            for credential, choice_catalog in zip(offered, choice_catalogs, strict=True)
        ]
        credential_choice_required = False

        state = AgentAvailability.UNAVAILABLE
        reason: str | None
        satisfying_id: UUID | None = None
        satisfying_source = None
        model_catalog_state = definition.model_catalog_state
        model_choices: list[str] = []
        model_catalog = AgentModelCatalogRead(
            state=model_catalog_state,
            choices=model_choices,
        )

        accepts_openrouter = harness_accepts_provider(
            definition.name, CredentialProvider.OPENROUTER.value
        )
        # Pinned Harbor plumbs the connection but refuses the provider in
        # `run()`: the exact shape that made this roster over-permissive.
        openrouter_declared_but_refused = not accepts_openrouter and (
            resolves_openrouter_model(definition, probe)
        )
        # And the mirror image: the provider is accepted, but the agent reads
        # its key from the host process environment, where our credential
        # deliberately never appears.
        openrouter_key_path_unreachable = (
            accepts_openrouter
            and not definition.discovery_fallback
            and not harness_key_path_is_reachable(definition.name)
        )
        compatible_models: list[CatalogModel] = []
        if openrouter_path and openrouter_catalog is not None:
            compatible_models = _openrouter_compatible(
                definition, openrouter_catalog, include_models=include_models
            )

        gateway_model = (
            None
            if definition.discovery_fallback
            or (listed_row and listed_row.native_models_only)
            else harness_registry.retained_platform_litellm_model(definition.name)
        )
        native_credential_path = provider is not None and bool(
            definition.credential_kinds
        )
        retained_gateway_proof = (
            not native_credential_path and gateway_model is not None
        )
        alternate_gateway_proof = native_credential_path and gateway_model is not None
        gateway_proven = (
            platform_gateway_available and retained_gateway_proof and owner_keys_routes
        )
        gateway_models: AgentModelCatalogRead | None = None
        model_routes: list[AgentModelRouteRead] = []
        gateway_routes = (
            definition.error is None
            and platform_gateway_available
            and gateway_model is not None
        )
        # Live OpenRouter discovery and operator-funded DB registrations
        # share the same proven LiteLLM transport; only the owner sees them.
        if gateway_routes and owner_keys_routes:
            assert gateway_model is not None
            gateway_models = _platform_gateway_catalog(
                platform_openrouter_catalog, platform_gateway_models
            ) or AgentModelCatalogRead(
                state=ModelCatalogState.GATEWAY_PROVEN,
                choices=[gateway_selection_id(gateway_model)],
            )
            model_routes.append(
                AgentModelRouteRead(
                    funding_route="platform",
                    gateway="litellm",
                    catalog=gateway_models,
                )
            )
        # A plugin runs a pinned CLI on any API key the gateway can call, whatever a
        # trial of that harness takes; its launch needs the gateway too.
        plugin_keys = (
            _plugin_keys(definition.name, credentials, native_key_provider(definition))
            if plugin_picks
            and definition.error is None
            and cheaperinference_byok_enabled
            and platform_gateway_available
            else []
        )
        for cheaper_credential, cheaper in byok_catalogs:
            if (
                cheaper is not None
                and cheaper.freshness is CatalogFreshness.FRESH
                and not cheaper.models
            ):
                continue
            if (
                cheaper_credential.kind is CredentialKind.API_KEY
                and cheaper_credential.provider is native_key_provider(definition)
            ):
                continue  # this harness takes that provider's key natively
            # A plugin pick lists only the keys a save admits, never a trial's proof.
            if cheaper_credential in plugin_keys if plugin_picks else gateway_routes:
                model_routes.append(
                    _own_key_route(
                        cheaper_credential,
                        cheaper,
                        # Only a stored card keeps it: `GET /agents` names keys freely.
                        models=for_pick_card
                        and plugin_picks
                        and cheaper_credential.credential_id in credential_ids,
                    )
                )
        if definition.error is not None:
            reason = f"Pinned Harbor cannot load this agent ({definition.error})."
        elif gateway_proven:
            assert gateway_model is not None
            state = AgentAvailability.AVAILABLE
            reason = None
            assert gateway_models is not None
            model_catalog = gateway_models
        elif retained_gateway_proof and not owner_keys_routes:
            reason = "This harness runs only on the owner's own key."
        elif retained_gateway_proof:
            reason = (
                "A retained gateway smoke proves this harness, but the platform "
                "LiteLLM gateway is not configured."
            )
        elif harness_is_credentialless(definition.name):
            state = AgentAvailability.AVAILABLE
            reason = None
        elif compatible_models and not own_credential:
            assert openrouter_catalog is not None
            provider = CredentialProvider.OPENROUTER
            model_catalog = _live_catalog(openrouter_catalog, compatible_models)
            if openrouter_catalog_revoked:
                # 193: revocation clears launch identity; the public list stays visible.
                reason = (
                    "OpenRouter credential revoked during discovery; register a "
                    "usable key to launch."
                )
            elif openrouter_catalog.freshness is CatalogFreshness.FRESH:
                assert openrouter_selected is not None
                selected = openrouter_selected
                state = AgentAvailability.AVAILABLE
                reason = None
                satisfying_id = selected.credential_id
                satisfying_source = credential_source_for(selected.kind)
            else:
                reason = (
                    "OpenRouter model metadata is stale and remains visible only; "
                    "refresh it before selection."
                )
        elif openrouter_path and openrouter_candidates and not own_credential:
            provider = CredentialProvider.OPENROUTER
            if openrouter_catalog is not None:
                model_catalog = _live_catalog(openrouter_catalog, [])
                if openrouter_catalog.freshness is CatalogFreshness.FRESH:
                    reason = (
                        "No model in the served OpenRouter snapshot routes through "
                        "this pinned Harbor declaration."
                    )
                else:
                    reason_value = (
                        openrouter_catalog.reason.value
                        if openrouter_catalog.reason is not None
                        else openrouter_catalog.freshness.value
                    )
                    reason = f"OpenRouter catalog unavailable ({reason_value})."
            elif openrouter_runnable and _openrouter_compatible(
                definition, platform_openrouter_catalog, include_models=False
            ):
                # Several usable keys, no default: the caller picks one; the
                # choices carry the public catalog (Devin, PR 379 r5).
                state = AgentAvailability.AVAILABLE
                reason = None
                credential_choice_required = True
                # A harness that signs in elsewhere has no choice for these yet.
                credential_choices += _openrouter_key_choices(
                    definition,
                    [key for key in openrouter_runnable if key not in offered],
                    platform_openrouter_catalog,
                    preferred=None,
                    listed=credential_ids if include_models else frozenset(),
                )
            elif openrouter_runnable:
                reason = (
                    "More than one usable openrouter credential and no default; "
                    "mark one default in Settings or pick one at launch once the "
                    "OpenRouter catalog is served."
                )
            elif len(openrouter_candidates) == 1:
                selected = openrouter_candidates[0]
                reason = unusable_reason(selected, credential_health(selected))
            else:
                reason = "Add a usable openrouter api_key credential to run this agent."
        elif (
            not native_credential_path
            and registry_row.gateway_protocol is not GatewayProtocol.UNPROVEN
        ):
            protocol = (
                "OpenAI-compatible"
                if registry_row.gateway_protocol is GatewayProtocol.OPENAI_COMPATIBLE
                else "Anthropic-compatible"
            )
            reason = (
                f"Pinned Harbor {HARBOR_PINNED_VERSION} {definition.name} has a "
                f"source-proven {protocol} LiteLLM handoff; this exact "
                "harness/model route is awaiting a retained smoke run."
            )
        elif provider is None or not definition.credential_kinds:
            reason = _unproven_credential_path_reason(
                definition.name,
                declared_but_refused=openrouter_declared_but_refused,
                key_path_unreachable=openrouter_key_path_unreachable,
            )
        elif runnable_selected is not None:
            selected = runnable_selected
            state = AgentAvailability.AVAILABLE
            reason = None
            satisfying_id = selected.credential_id
            satisfying_source = credential_source_for(selected.kind)
            # The preferred credential is always offered, so its choice catalog
            # is this one; deferred rows fetch none.
            model_catalog = (
                _deferred_catalog(definition)
                if not include_models
                else native_catalogs.get(selected.credential_id)
            ) or await _native_catalog_for(
                selected,
                session=session,
                definition=definition,
                catalogs=catalogs,
                served=served,
                provider_by_credential_path=provider_by_credential_path,
                catalog_by_credential_path=catalog_by_credential_path,
                harness_version=harness_version,
            )
            model_choices = list(model_catalog.choices)
        elif runnable:
            # Several usable credentials and no default: the agent is runnable,
            # the caller picks the credential; nothing is selected for them.
            state = AgentAvailability.AVAILABLE
            reason = None
            credential_choice_required = True
        elif len(candidates) == 1:
            credential = candidates[0]
            reason = unusable_reason(credential, credential_health(credential))
        else:
            kinds = " or ".join(kind.value for kind in definition.credential_kinds)
            reason = (
                f"Add a usable {provider.value} {kinds} credential to run this agent."
            )

        if definition.error is None and own_credential and openrouter_path:
            # The keys stay choices; the default or only one is marked, as the maker's
            # own is. `preferred` is per provider; readers filter by provider.
            listed = credential_ids | {
                key.credential_id for key in (openrouter_selected,) if key
            }
            credential_choices += _openrouter_key_choices(
                definition,
                openrouter_runnable,
                public_openrouter,
                preferred=openrouter_selected,
                listed=listed if include_models else frozenset(),
            )

        # The platform's key is the owner's: anyone else reaches the gateway only on a
        # key of their own, and a full row only with a route for one (2026-12-24).
        own_route = any(route.credential_id for route in model_routes)
        caller_keys = (
            plugin_keys
            if plugin_picks
            else [
                key
                for key, _row in trial_keys
                if key.provider is not native_key_provider(definition)
            ]
        )
        if (
            definition.error is None
            and alternate_gateway_proof
            and platform_gateway_available
            and (owner_keys_routes or (own_route if include_models else caller_keys))
        ):
            state = AgentAvailability.AVAILABLE
            reason = None

        # The verdict list and a key this read left unlisted count by the key alone;
        # a listed key counts only when it lists models (#1784).
        key_routed = any(
            route.credential_id is not None
            and route.catalog.freshness in (None, CatalogFreshness.FRESH)
            for route in model_routes
        )
        if state is AgentAvailability.UNAVAILABLE and any(
            choice.kind is CredentialKind.API_PROXY for choice in credential_choices
        ):
            state = AgentAvailability.AVAILABLE
            reason = None
            credential_choice_required = True
        if plugin_keys and state is AgentAvailability.UNAVAILABLE:
            if key_routed or not include_models:
                state = AgentAvailability.AVAILABLE
                reason = None
            else:
                reason = (
                    "None of your API keys lists its models right now, so "
                    f"{definition.name} has nothing to pick; check them in "
                    "Settings › Credentials."
                )
        elif (
            plugin_picks
            and state is AgentAvailability.UNAVAILABLE
            and definition.error is None
            and not native_credential_path
            and cheaperinference_byok_enabled
            and platform_gateway_available
            and plugin_gateway_channel(definition.name) is not None
        ):
            reason = (
                f"{definition.name} runs plugins on an API key the gateway can call; "
                "add one in Settings › Credentials."
            )

        self_hosted_models: AgentModelCatalogRead | None = None
        if (
            definition.error is None
            and platform_gateway_available
            and registry_row.self_hosted_smoke_proven
            and not (listed_row and listed_row.native_models_only)
            and self_hosted_catalog is not None
            and self_hosted_catalog.models
        ):
            self_hosted_models = AgentModelCatalogRead(
                state=ModelCatalogState.GATEWAY_PROVEN,
                choices=[m.provider_model_id for m in self_hosted_catalog.models],
                freshness=self_hosted_catalog.freshness,
                models=[_catalog_model(m) for m in self_hosted_catalog.models],
                observed_at=self_hosted_catalog.observed_at,
                fresh_until=self_hosted_catalog.fresh_until,
                stale_until=self_hosted_catalog.stale_until,
                provider_total=self_hosted_catalog.provider_total,
            )
            if state is AgentAvailability.UNAVAILABLE:
                state = AgentAvailability.AVAILABLE
                reason = None

        if not include_models:
            # The verdict above is final; the lists behind it load on pick.
            model_catalog = _deferred_catalog(definition)
            gateway_models, self_hosted_models, model_routes = None, None, []
        rows.append(
            AgentRosterRead(
                gateway_models=gateway_models,
                model_routes=model_routes,
                self_hosted_models=self_hosted_models,
                name=definition.name,
                state=state,
                credential_provider=provider,
                credential_kinds=(
                    [CredentialKind.API_KEY]
                    if provider is CredentialProvider.OPENROUTER
                    else list(definition.credential_kinds)
                ),
                satisfying_credential_id=satisfying_id,
                satisfying_credential_source=satisfying_source,
                credential_choices=credential_choices,
                credential_choice_required=credential_choice_required,
                launch_options=_launch_options(definition, plugin_picks=plugin_picks),
                harness_versions=(
                    await _harness_versions(session, definition.name)
                    if harness_versions_enabled and include_models
                    else None
                ),
                accepts_model_effort=_accepts_model_effort(catalogs, definition.name),
                **_compaction_facts(definition.name),
                reason=reason,
                model_catalog=model_catalog,
                routing=_routing_facts(
                    registry_row,
                    registry=harness_registry,
                    evidence_error=evidence_error,
                ),
            )
        )
        # Set only when there is one, as the roster's reply leaves out unset fields.
        if named_proxies:
            rows[-1].named_proxies = named_proxies
    return rows
