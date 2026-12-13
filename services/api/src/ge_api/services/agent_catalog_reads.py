"""How the agent roster serialises a model catalog: the page it embeds, a gateway list
merged with registrations, and the empty list a deferred read carries."""

from __future__ import annotations

from collections.abc import Sequence

from ge_api.schemas import AgentCatalogModelRead, AgentModelCatalogRead
from ge_cli_core.models.model_shapes import gateway_selection_id
from ge_core.models.agent_roster import ModelCatalogState, NativeAgentDefinition
from ge_core.models.credential import CredentialProvider
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    CatalogUnavailableReason,
    ModelCatalog,
)

# The roster embeds a bounded page only for a provider with a search route (ticket
# 169 review); search and admission read the adapter's full retained catalog.
_ROSTER_CATALOG_PAGE_SIZE = 200
#: Providers with a search route past that page; every other list is embedded whole.
_SEARCHABLE_CATALOG_PROVIDERS = frozenset({CredentialProvider.OPENROUTER})


def _catalog_model(model: CatalogModel) -> AgentCatalogModelRead:
    return AgentCatalogModelRead.model_validate(model, from_attributes=True)


def _live_catalog(
    catalog: ModelCatalog,
    models: list[CatalogModel],
    *,
    state: ModelCatalogState = ModelCatalogState.CREDENTIAL_DERIVED,
    include_models: bool = True,
) -> AgentModelCatalogRead:
    """Bounds the embedded page only where live search reaches the rest;
    ``models`` is expected pre-sorted by id so that page is deterministic."""
    total = len(models)
    page = (
        models[:_ROSTER_CATALOG_PAGE_SIZE]
        if catalog.provider in _SEARCHABLE_CATALOG_PROVIDERS
        else models
    )
    result = AgentModelCatalogRead(
        state=state,
        choices=[model.harbor_model_name for model in page],
        freshness=catalog.freshness,
        reason=catalog.reason,
        observed_at=catalog.observed_at,
        fresh_until=catalog.fresh_until,
        stale_until=catalog.stale_until,
        provider_total=total,
        truncated=catalog.truncated or total > len(page),
    )
    if not include_models:
        return result
    return result.model_copy(
        update={"models": [_catalog_model(model) for model in page]}
    )


def _platform_gateway_catalog(
    openrouter: ModelCatalog | None,
    registered: Sequence[CatalogModel],
) -> AgentModelCatalogRead | None:
    """Merge dynamic DB registrations with the fresh OpenRouter snapshot."""
    openrouter_models = (
        list(openrouter.models)
        if openrouter is not None
        and openrouter.freshness is CatalogFreshness.FRESH
        and openrouter.models
        else []
    )
    if not registered and openrouter is not None and openrouter_models:
        return _live_catalog(
            openrouter,
            openrouter_models,
            state=ModelCatalogState.GATEWAY_PROVEN,
        )
    registered_models = sorted(registered, key=lambda model: model.provider_model_id)
    registered_fresh = any(model.available for model in registered_models)
    registered_ids = {model.provider_model_id for model in registered_models}
    models = registered_models + [
        model
        for model in openrouter_models
        if model.provider_model_id not in registered_ids
    ]
    if not models:
        return None
    # Registered rows have no search route, so all sit ahead of OpenRouter's own page.
    page = models[: len(registered_models) + _ROSTER_CATALOG_PAGE_SIZE]
    observed = [
        model.price.observed_at for model in registered if model.price is not None
    ]
    if (
        openrouter_models
        and openrouter is not None
        and openrouter.observed_at is not None
    ):
        observed.append(openrouter.observed_at)
    return AgentModelCatalogRead(
        state=ModelCatalogState.GATEWAY_PROVEN,
        choices=[model.harbor_model_name for model in page],
        freshness=(
            CatalogFreshness.FRESH
            if openrouter_models or registered_fresh
            else CatalogFreshness.UNAVAILABLE
        ),
        reason=(
            None
            if openrouter_models or registered_fresh
            else CatalogUnavailableReason.CACHE_EXPIRED
        ),
        models=[_catalog_model(model) for model in page],
        observed_at=min(observed) if observed else None,
        fresh_until=(
            openrouter.fresh_until
            if openrouter_models and openrouter is not None
            else None
        ),
        stale_until=(
            openrouter.stale_until
            if openrouter_models and openrouter is not None
            else None
        ),
        provider_total=len(models),
        truncated=len(models) > len(page),
    )


def _own_key_choices(catalog: AgentModelCatalogRead) -> AgentModelCatalogRead:
    """An own-key route names its models by gateway selection id, so OpenRouter's
    stay bare as on its other routes and the launch ids it offers are admissible."""
    update: dict[str, object] = {
        "choices": [gateway_selection_id(c) for c in catalog.choices]
    }
    if "models" in catalog.model_fields_set:
        # Review (a stored id differs from the listing read's bare id), shown invalid:
        # every page check matches a listed model by this id or its Harbor name, which
        # this id is built from, so stored and read lists judge a pick alike (STA-872).
        update["models"] = [
            model.model_copy(
                update={
                    "provider_model_id": gateway_selection_id(model.harbor_model_name)
                }
            )
            for model in catalog.models
        ]
    return catalog.model_copy(update=update)


def _deferred_catalog(definition: NativeAgentDefinition) -> AgentModelCatalogRead:
    """An empty list this read did not load; a read that asks for it fills it."""
    return AgentModelCatalogRead(state=definition.model_catalog_state, choices=[])
