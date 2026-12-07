"""Private edge routes must not be stored by shared caches."""

import pytest
from starlette.requests import Request
from starlette.responses import Response

from ge_api.main import _apply_private_cache_boundary


@pytest.mark.parametrize(
    "method", ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
)
@pytest.mark.parametrize(
    "path",
    [
        "/admin",
        "/admin/users",
        "/settings",
        "/settings/profile",
        "/identity",
        "/identity/me",
        "/organizations",
        "/organizations/1/members",
        "/health/whoami",
    ],
)
def test_principal_edge_paths_are_private(method: str, path: str) -> None:
    """Protect both reads and writes on each principal-scoped boundary."""
    request = Request(
        {
            "type": "http",
            "method": method,
            "path": path,
            "headers": [],
            "query_string": b"",
            "server": ("test", 80),
            "scheme": "http",
        }
    )
    response = _apply_private_cache_boundary(
        request, Response(headers={"Vary": "Accept"})
    )
    assert response.headers["cache-control"] == "private, no-store"
    assert set(response.headers["vary"].split(", ")) == {"Accept", "X-Dev-User"}


@pytest.mark.parametrize(
    "path",
    [
        "/administrator",
        "/settings-extra",
        "/identity-other",
        "/organizations-x",
        "/health/whoami-extra",
    ],
)
def test_nearby_public_paths_are_unchanged(path: str) -> None:
    """Do not apply private cache headers to unrelated prefixes."""
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": path,
            "headers": [],
            "query_string": b"",
            "server": ("test", 80),
            "scheme": "http",
        }
    )
    assert (
        "cache-control"
        not in _apply_private_cache_boundary(request, Response()).headers
    )
