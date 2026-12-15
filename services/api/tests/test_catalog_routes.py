"""The component registry survives retirement of the draft app catalog."""

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from ge_api.deps import get_current_user
from ge_api.routers import catalog


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("GET", "/catalog/apps", 404),
        ("POST", "/catalog/apps", 404),
        ("POST", "/catalog/apps/46c69318-80bd-4acf-9d7a-5595bc583621/review", 404),
        ("GET", "/catalog/components", 401),
        ("POST", "/catalog/components", 401),
    ],
)
def test_only_component_routes_reach_authentication(
    method: str, path: str, expected: int
) -> None:
    """A retired app route returns 404 before authentication can run."""

    def unauthenticated() -> None:
        """Reject the anonymous caller before opening a database session."""
        raise HTTPException(status_code=401)

    app = FastAPI()
    app.include_router(catalog.router)
    app.dependency_overrides[get_current_user] = unauthenticated
    with TestClient(app) as client:
        assert client.request(method, path).status_code == expected
