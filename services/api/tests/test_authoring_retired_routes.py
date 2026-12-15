"""The draft app selection API is retired while the draft routes beside it stay."""

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from ge_api.deps import get_current_user
from ge_api.routers import authoring

DRAFT = "46c69318-80bd-4acf-9d7a-5595bc583621"


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("GET", "/app-catalog/base-images", 404),
        ("PUT", f"/drafts/{DRAFT}/apps", 404),
        ("GET", f"/drafts/{DRAFT}/workspace", 401),
        ("PUT", f"/drafts/{DRAFT}/files/task.toml", 401),
    ],
)
def test_only_surviving_draft_routes_reach_authentication(
    method: str, path: str, expected: int
) -> None:
    """A retired selection route returns 404 before authentication can run."""

    def unauthenticated() -> None:
        """Reject the anonymous caller before opening a database session."""
        raise HTTPException(status_code=401)

    app = FastAPI()
    app.include_router(authoring.router)
    app.dependency_overrides[get_current_user] = unauthenticated
    with TestClient(app) as client:
        assert client.request(method, path).status_code == expected
