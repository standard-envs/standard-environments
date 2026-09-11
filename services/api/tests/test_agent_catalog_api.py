from dataclasses import replace

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from ge_api.deps import get_current_user
from ge_api.routers import agents
from ge_api.services import agent_catalog as catalog_service
from ge_api.services.agent_catalog import list_agent_catalog
from ge_core.agent_catalog import load_agent_catalog
from ge_core.models.agent_roster import ModelCatalogState, NativeAgentDefinition


def test_catalog_combines_native_discovery_and_maintained_sources():
    catalog = list_agent_catalog()
    ids = {item.id for item in catalog.items}
    assert {item.id for item in load_agent_catalog().items} <= ids
    assert {"nop", "oracle", "codex"} <= ids
    assert all(
        item.origin == "benchmark_native"
        for item in catalog.items
        if item.id.startswith("archipelago-")
    )


def test_catalog_preserves_a_direct_agent_import_failure(monkeypatch):
    definitions = list(catalog_service.native_agent_definitions())
    failed_name = "archipelago-loop"
    definitions = [item for item in definitions if item.name != failed_name]
    definitions.append(
        NativeAgentDefinition(
            name=failed_name,
            credential_provider=None,
            credential_kinds=(),
            model_catalog_state=ModelCatalogState.UNKNOWN,
            error="ValueError while loading the pinned Harbor agent class",
        )
    )
    monkeypatch.setattr(
        catalog_service, "native_agent_definitions", lambda: tuple(definitions)
    )

    item = next(item for item in list_agent_catalog().items if item.id == failed_name)

    assert item.status == "blocked"
    assert item.blockers[0] == (
        "ValueError while loading the pinned Harbor agent class"
    )


def test_catalog_blocks_native_and_direct_fallback_discovery(monkeypatch):
    definitions = list(catalog_service.native_agent_definitions())
    fallback_names = {"nop", "archipelago-loop"}
    definitions = [
        replace(item, discovery_fallback=True) if item.name in fallback_names else item
        for item in definitions
    ]
    monkeypatch.setattr(
        catalog_service, "native_agent_definitions", lambda: tuple(definitions)
    )

    by_id = {item.id: item for item in list_agent_catalog().items}

    for name in fallback_names:
        assert by_id[name].status == "blocked"
        assert by_id[name].blockers[0] == (
            "Harbor agent discovery used the pinned fallback"
        )


def test_catalog_route_has_documented_response_and_requires_identity():
    app = FastAPI()
    app.include_router(agents.router)

    def unauthenticated():
        raise HTTPException(status_code=401)

    app.dependency_overrides[get_current_user] = unauthenticated
    client = TestClient(app)
    assert client.get("/agents/catalog").status_code == 401
    app.dependency_overrides[get_current_user] = lambda: object()
    response = client.get("/agents/catalog")
    assert response.status_code == 200
    assert response.json()["schema_version"] == 1
    response_schema = app.openapi()["paths"]["/agents/catalog"]["get"]["responses"][
        "200"
    ]["content"]["application/json"]["schema"]
    assert response_schema == {"$ref": "#/components/schemas/AgentCatalog"}
