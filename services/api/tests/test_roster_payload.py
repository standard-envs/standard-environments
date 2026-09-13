"""Repeated catalog model lists ride the roster page once (PR 236)."""

from __future__ import annotations

import json

from ge_api.schemas import (
    AgentCatalogModelRead,
    AgentModelCatalogRead,
    AgentModelRouteRead,
    AgentRosterPage,
    AgentRosterRead,
    HarnessRoutingRead,
)
from ge_api.services.roster_payload import dedupe_roster_models


def _models(prefix: str, count: int) -> list[AgentCatalogModelRead]:
    return [
        AgentCatalogModelRead(
            provider_model_id=f"{prefix}/model-{index}",
            harbor_model_name=f"openrouter/{prefix}/model-{index}",
            display_name=f"{prefix} {index}",
            is_free=False,
            available=True,
        )
        for index in range(count)
    ]


def _catalog(models: list[AgentCatalogModelRead]) -> AgentModelCatalogRead:
    return AgentModelCatalogRead(
        state="gateway_proven",
        choices=[model.harbor_model_name for model in models],
        models=models,
        provider_total=len(models),
    )


def _entry(name: str, shared: list[AgentCatalogModelRead]) -> AgentRosterRead:
    gateway = _catalog(shared)
    return AgentRosterRead(
        name=name,
        state="available",
        credential_provider=None,
        credential_kinds=[],
        satisfying_credential_id=None,
        satisfying_credential_source=None,
        reason=None,
        model_catalog=_catalog(shared),
        routing=HarnessRoutingRead(
            classification="shared-routing",
            routing_mechanism="resolved_model_connection",
            accepted_providers=["openrouter"],
            model_name_separator="/",
            credential_channel="model_connection",
            source_sha256="proof",
            gateway_blocker=None,
            gateway_smoke_proven=True,
            gateway_smoke_model="openrouter/acme/platform",
            evidence_freshness="fresh",
            evidence_error=None,
        ),
        gateway_models=gateway,
        model_routes=[
            AgentModelRouteRead(
                funding_route="platform", gateway="litellm", catalog=gateway
            )
        ],
    )


def test_repeated_model_lists_are_sent_once_and_referenced_everywhere() -> None:
    """Two agents, each embedding the same 200-model list three times: one copy."""
    shared = _models("acme", 200)
    items = [_entry("goose", shared), _entry("aider", shared)]
    before = len(
        AgentRosterPage(items=items, total=2, limit=50, offset=0).model_dump_json()
    )

    rewritten, shared_models = dedupe_roster_models(items)
    page = AgentRosterPage(
        items=rewritten, total=2, limit=50, offset=0, shared_models=shared_models
    )

    assert len(shared_models) == 1
    (key,) = shared_models
    catalogs = [
        catalog
        for entry in rewritten
        for catalog in (
            entry.model_catalog,
            entry.gateway_models,
            *(route.catalog for route in entry.model_routes),
        )
        if catalog is not None
    ]
    assert len(catalogs) == 6
    assert all(
        catalog.models == [] and catalog.models_ref == key for catalog in catalogs
    )
    # Selection survives without the heavy rows: choices stay inline.
    assert all(len(catalog.choices) == 200 for catalog in catalogs)
    assert shared_models[key] == shared
    after = len(page.model_dump_json())
    # Choices stay inline six times over, so this fixture shrinks about 4x;
    # real rows carry prices and modalities and shrink far more (19 MB -> <1 MB).
    assert after < before / 3, (before, after)
    # The inputs are untouched: the service-level roster keeps its full lists.
    assert (
        items[0].gateway_models is not None
        and len(items[0].gateway_models.models) == 200
    )


def test_a_list_that_appears_once_stays_inline() -> None:
    entry = _entry("goose", _models("acme", 3))
    entry = entry.model_copy(
        update={"model_catalog": _catalog(_models("solo", 2)), "model_routes": []}
    )
    rewritten, shared_models = dedupe_roster_models([entry])

    # gateway_models alone is a single occurrence now: no reference, no table row.
    assert shared_models == {}
    assert rewritten[0].model_catalog.models_ref is None
    assert len(rewritten[0].model_catalog.models) == 2
    assert rewritten[0].gateway_models is not None
    assert len(rewritten[0].gateway_models.models) == 3


def test_catalogs_without_models_are_left_alone() -> None:
    entry = _entry("goose", []).model_copy(update={"model_routes": []})
    rewritten, shared_models = dedupe_roster_models([entry])
    assert shared_models == {}
    assert rewritten[0].model_catalog.models_ref is None
    assert json.loads(rewritten[0].model_dump_json())["model_catalog"]["models"] == []


async def test_the_page_is_compact_only_when_the_client_asks(
    client, users, monkeypatch
) -> None:
    """Devin (PR 354): an older web build never sees an empty `models`."""
    from ge_api.routers import agents as router

    shared = _models("acme", 3)
    roster = [_entry("goose", shared), _entry("aider", shared)]

    async def fixed_roster(*_args, **_kwargs):
        return roster

    monkeypatch.setattr(router, "list_agent_roster", fixed_roster)
    headers = {"X-Dev-User": users["contributor"]}

    plain = (await client.get("/agents", headers=headers)).json()
    assert "shared_models" not in plain
    assert len(plain["items"][0]["gateway_models"]["models"]) == 3

    compact = (await client.get("/agents?compact_models=true", headers=headers)).json()
    assert len(compact["shared_models"]) == 1
    assert compact["items"][0]["gateway_models"]["models"] == []
    assert (
        compact["items"][0]["gateway_models"]["models_ref"] in compact["shared_models"]
    )
