"""Resolve Harbor's native roster against one caller's credential metadata."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.adapters.harbor_roster import (
    native_agent_definitions,
    resolves_openrouter_model,
    routes_openrouter_model,
)
from ge_api.schemas import (
    AgentCatalogModelRead,
    AgentModelCatalogRead,
    AgentRosterRead,
    HarnessRoutingRead,
)
from ge_api.services.credentials import (
    credential_health,
    list_credentials,
    preferred_credential,
    unusable_reason,
)
from ge_api.services.model_catalogs import credential_scope, surface_catalogs
from ge_api.settings import CredentialModelCatalog
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.harbor.provider_support import (
    HARBOR_PINNED_VERSION,
    OPENROUTER_API_KEY_ENV,
    harness_accepts_provider,
    harness_key_path_is_reachable,
)
from ge_core.models.agent_roster import (
    CREDENTIALLESS_NATIVE_AGENTS,
    AgentAvailability,
    HarnessRoutingClass,
    ModelCatalogState,
    NativeAgentDefinition,
)
from ge_core.models.credential import (
    RUNNABLE_HEALTH,
    CredentialKind,
    CredentialProvider,
    credential_source_for,
)
from ge_core.models.model_providers import ModelSurface
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    ModelCatalog,
)

__all__ = ["list_agent_roster"]

_OPENROUTER = CredentialProvider.OPENROUTER.value
_REACHABLE_CHANNELS = frozenset({"model_connection", "harbor_env"})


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


def _catalog_model(model: CatalogModel) -> AgentCatalogModelRead:
    return AgentCatalogModelRead.model_validate(model, from_attributes=True)


def _live_catalog(
    catalog: ModelCatalog, models: list[CatalogModel]
) -> AgentModelCatalogRead:
    return AgentModelCatalogRead(
        state=ModelCatalogState.CREDENTIAL_DERIVED,
        choices=[model.harbor_model_name for model in models],
        freshness=catalog.freshness,
        reason=catalog.reason,
        models=[_catalog_model(model) for model in models],
        observed_at=catalog.observed_at,
        fresh_until=catalog.fresh_until,
        stale_until=catalog.stale_until,
        provider_total=catalog.provider_total,
        truncated=catalog.truncated,
    )


def _routing_facts(
    definition: NativeAgentDefinition,
    row: Mapping[str, Any] | None,
    *,
    evidence_freshness: Literal["fresh", "stale", "unavailable"],
    evidence_error: str | None,
) -> HarnessRoutingRead:
    accepted = (
        sorted(
            value
            for value in row.get("accepted_providers", [])
            if isinstance(value, str)
        )
        if row is not None and isinstance(row.get("accepted_providers"), list)
        else []
    )
    separator_value = row.get("model_name_separator") if row is not None else None
    separator = separator_value if isinstance(separator_value, str) else None
    channel_value = row.get("credential_channel") if row is not None else None
    channel = channel_value if isinstance(channel_value, str) else "undetermined"
    source_value = row.get("source_sha256") if row is not None else None
    source = source_value if isinstance(source_value, str) else None

    if definition.name in CREDENTIALLESS_NATIVE_AGENTS:
        classification = HarnessRoutingClass.CREDENTIALLESS
    elif CredentialKind.OAUTH_SUBSCRIPTION in definition.credential_kinds:
        classification = HarnessRoutingClass.SUBSCRIPTION_CLI
    elif separator != "/" or channel not in _REACHABLE_CHANNELS or not accepted:
        classification = HarnessRoutingClass.UNPROVEN
    elif channel == "model_connection":
        classification = HarnessRoutingClass.SHARED_ROUTING
    else:
        classification = HarnessRoutingClass.ADAPTER_ROUTING
    return HarnessRoutingRead(
        classification=classification,
        accepted_providers=accepted,
        model_name_separator=separator,
        credential_channel=channel,
        source_sha256=source,
        evidence_freshness=evidence_freshness,
        evidence_error=evidence_error,
    )


async def list_agent_roster(
    session: AsyncSession,
    *,
    user_id: str,
    catalogs: ModelCatalogService,
    model_catalogs: Sequence[CredentialModelCatalog] = (),
    harness_registry: Mapping[str, Any] | None = None,
) -> list[AgentRosterRead]:
    credentials = await list_credentials(session, user_id=user_id)
    catalog_by_credential_path = {
        (catalog.provider, catalog.kind): catalog for catalog in model_catalogs
    }
    scope = credential_scope(catalogs.providers, credentials)
    served, revoked = await surface_catalogs(
        session, catalogs, ModelSurface.RUN, scope=scope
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

    rows: list[AgentRosterRead] = []
    registry_rows = {
        row["name"]: row
        for row in (
            harness_registry.get("harnesses", [])
            if harness_registry is not None
            else []
        )
        if isinstance(row, dict) and isinstance(row.get("name"), str)
    }
    freshness_value = (
        harness_registry.get("freshness") if harness_registry is not None else None
    )
    evidence_freshness: Literal["fresh", "stale", "unavailable"]
    if freshness_value == "fresh":
        evidence_freshness = "fresh"
    elif freshness_value == "stale":
        evidence_freshness = "stale"
    else:
        evidence_freshness = "unavailable"
    error_value = (
        harness_registry.get("refresh_error") if harness_registry is not None else None
    )
    evidence_error = error_value if isinstance(error_value, str) else None
    for definition in native_agent_definitions():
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

        probe = "openrouter/__ge_catalog_probe__"
        openrouter_path = routes_openrouter_model(definition, probe)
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
            compatible_models = [
                model
                for model in openrouter_catalog.models
                if routes_openrouter_model(definition, model.harbor_model_name)
            ]

        if definition.error is not None:
            reason = f"Pinned Harbor cannot load this agent ({definition.error})."
        elif definition.name in CREDENTIALLESS_NATIVE_AGENTS:
            state = AgentAvailability.AVAILABLE
            reason = None
        elif compatible_models and not openrouter_catalog_revoked:
            assert openrouter_catalog is not None
            provider = CredentialProvider.OPENROUTER
            assert openrouter_selected is not None
            selected = openrouter_selected
            model_catalog = _live_catalog(openrouter_catalog, compatible_models)
            if openrouter_catalog.freshness is CatalogFreshness.FRESH:
                state = AgentAvailability.AVAILABLE
                reason = None
                satisfying_id = selected.credential_id
                satisfying_source = credential_source_for(selected.kind)
            else:
                reason = (
                    "OpenRouter model metadata is stale and remains visible only; "
                    "refresh it before selection."
                )
        elif openrouter_path and openrouter_candidates:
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
            elif openrouter_runnable:
                reason = (
                    "More than one usable openrouter credential can fetch this "
                    "catalog; revoke extras before discovery."
                )
            elif len(openrouter_candidates) == 1:
                selected = openrouter_candidates[0]
                reason = unusable_reason(selected, credential_health(selected))
            else:
                reason = "Add a usable openrouter api_key credential to run this agent."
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
            row = catalogs.provider_for_harness(definition.name)
            served_row = served.get(row.id) if row is not None else None
            catalog = catalog_by_credential_path.get((selected.provider, selected.kind))
            if served_row is not None:
                # The provider's own catalog outranks the credential-path
                # settings list; unavailability is shown, never a stale list.
                model_catalog = _live_catalog(served_row, list(served_row.models))
                model_choices = list(model_catalog.choices)
            elif catalog is not None:
                model_catalog_state = ModelCatalogState.CREDENTIAL_DERIVED
                model_choices = list(catalog.choices)
                model_catalog = AgentModelCatalogRead(
                    state=model_catalog_state,
                    choices=model_choices,
                )
        elif runnable:
            reason = (
                f"More than one usable {provider.value} credential can run this "
                "agent; choose one explicitly when submitting."
            )
        elif len(candidates) == 1:
            credential = candidates[0]
            reason = unusable_reason(credential, credential_health(credential))
        else:
            kinds = " or ".join(kind.value for kind in definition.credential_kinds)
            reason = (
                f"Add a usable {provider.value} {kinds} credential to run this agent."
            )

        rows.append(
            AgentRosterRead(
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
                reason=reason,
                model_catalog=model_catalog,
                routing=_routing_facts(
                    definition,
                    registry_rows.get(definition.name),
                    evidence_freshness=evidence_freshness,
                    evidence_error=evidence_error,
                ),
            )
        )
    return rows
