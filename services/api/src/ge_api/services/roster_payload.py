"""Send each distinct catalog model list once per roster page (ticket 236);
clients opt in with `compact_models` and hydrate `models_ref` from the table."""

from __future__ import annotations

import hashlib
import json
from collections import Counter

from ge_api.schemas import (
    AgentCatalogModelRead,
    AgentModelCatalogRead,
    AgentRosterRead,
)


def _list_key(models: list[AgentCatalogModelRead]) -> str:
    payload = json.dumps(
        [model.model_dump(mode="json") for model in models],
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def _catalogs(entry: AgentRosterRead) -> list[AgentModelCatalogRead]:
    found = [entry.model_catalog]
    if entry.gateway_models is not None:
        found.append(entry.gateway_models)
    if entry.self_hosted_models is not None:
        found.append(entry.self_hosted_models)
    found.extend(route.catalog for route in entry.model_routes)
    found.extend(choice.model_catalog for choice in entry.credential_choices)
    found.extend(choice.model_catalog for choice in entry.named_proxies)
    return found


def dedupe_roster_models(
    items: list[AgentRosterRead],
) -> tuple[list[AgentRosterRead], dict[str, list[AgentCatalogModelRead]]]:
    """Replace every model list that appears more than once with a reference."""
    keys: dict[int, str] = {}
    counts: Counter[str] = Counter()
    for entry in items:
        for catalog in _catalogs(entry):
            if not catalog.models:
                continue
            key = _list_key(catalog.models)
            keys[id(catalog)] = key
            counts[key] += 1
    shared: dict[str, list[AgentCatalogModelRead]] = {}

    def hoist(catalog: AgentModelCatalogRead) -> AgentModelCatalogRead:
        key = keys.get(id(catalog))
        if key is None or counts[key] < 2:
            return catalog
        shared.setdefault(key, list(catalog.models))
        return catalog.model_copy(update={"models": [], "models_ref": key})

    rewritten: list[AgentRosterRead] = []
    for entry in items:
        update: dict[str, object] = {"model_catalog": hoist(entry.model_catalog)}
        if entry.gateway_models is not None:
            update["gateway_models"] = hoist(entry.gateway_models)
        if entry.self_hosted_models is not None:
            update["self_hosted_models"] = hoist(entry.self_hosted_models)
        if entry.model_routes:
            update["model_routes"] = [
                route.model_copy(update={"catalog": hoist(route.catalog)})
                for route in entry.model_routes
            ]
        for field in ("credential_choices", "named_proxies"):
            if choices := getattr(entry, field):
                update[field] = [
                    choice.model_copy(
                        update={"model_catalog": hoist(choice.model_catalog)}
                    )
                    for choice in choices
                ]
        rewritten.append(entry.model_copy(update=update))
    return rewritten, shared


__all__ = ["dedupe_roster_models"]
