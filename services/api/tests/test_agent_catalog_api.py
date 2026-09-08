from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from ge_api.deps import get_current_user
from ge_api.routers import agents
from ge_api.services.agent_catalog import list_agent_catalog
from ge_core.agent_catalog import load_agent_catalog
from ge_core.harbor.custom_agents import CUSTOM_AGENT_BINDINGS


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
    assert client.get("/agents/catalog").json()["schema_version"] == 1
    assert "get" in app.openapi()["paths"]["/agents/catalog"]


def test_custom_credential_admission_does_not_treat_unproven_as_credentialless():
    import pytest

    from ge_api.adapters.harbor_roster import (
        AgentCredentialMappingUnavailable,
        credential_requirement_for_agent,
    )

    for binding in CUSTOM_AGENT_BINDINGS:
        with pytest.raises(AgentCredentialMappingUnavailable, match="validation"):
            credential_requirement_for_agent(binding.name, definitions={})


async def test_unproven_submission_refused_before_database_or_spend(tmp_path):
    import pytest

    from ge_api.services.jobs import JobSubmissionRefused, submit_task_job

    with pytest.raises(JobSubmissionRefused, match="validation"):
        await submit_task_job(
            None,
            None,
            meter=None,
            bundle_root=tmp_path,
            model_catalogs=[],
            agents=["archipelago-loop"],
        )
