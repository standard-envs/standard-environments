"""The availability read reports app configuration without contacting the service."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ge_api.deps import get_api_config, get_current_user
from ge_api.routers.refinement import app_owned_router


@pytest.mark.parametrize(
    ("address", "configured"), [("", False), ("https://example.test", True)]
)
def test_refinement_status(address: str, configured: bool) -> None:
    """The status route stays available whether or not refinement is configured."""
    app = FastAPI()
    app.include_router(app_owned_router)
    app.dependency_overrides[get_api_config] = lambda: SimpleNamespace(
        refinement_service_url=address
    )
    app.dependency_overrides[get_current_user] = lambda: None
    with TestClient(app) as client:
        response = client.get("/refinement/status")
    assert response.status_code == 200
    assert response.json() == {"configured": configured}


def test_refinement_status_requires_an_identity() -> None:
    """An unauthenticated caller cannot read the service configuration."""
    app = FastAPI()
    app.include_router(app_owned_router)
    app.dependency_overrides[get_api_config] = lambda: SimpleNamespace(
        refinement_service_url=""
    )
    services = SimpleNamespace(
        identity=SimpleNamespace(authenticate=AsyncMock(return_value=None))
    )
    with (
        patch("ge_api.deps.get_services", return_value=services),
        TestClient(app) as client,
    ):
        response = client.get("/refinement/status")
    assert response.status_code == 401
