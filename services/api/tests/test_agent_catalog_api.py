from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from ge_api.deps import get_current_user
from ge_api.routers import agents
from ge_api.services.agent_catalog import list_agent_catalog
from ge_core.agent_catalog import load_agent_catalog


def test_catalog_combines_native_discovery_and_maintained_sources():
    catalog = list_agent_catalog()
    ids = {item.id for item in catalog.items}
    assert {item.id for item in load_agent_catalog().items} < ids
    assert {"nop", "oracle", "codex"} <= ids
    assert all(
        item.origin == "benchmark_native"
        for item in catalog.items
        if item.id.startswith("archipelago-")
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
