"""The replica token the browser is minted, and the read rule a live subject names."""

import pytest

from ge_api.testing import (
    as_user,
)

KEY = "sync-read-test-key-that-is-at-least-32-bytes"


async def _token(client, user_id="dev-contributor"):
    """Mint the same dedicated token the browser receives."""
    response = await client.post("/sync/token", headers=as_user(user_id))
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()["token"]


def _minted(principal, generation):
    """Mint through the route, its session, settings and services mocked."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from pydantic import SecretStr

    from ge_api.deps import get_api_config, get_services, get_session, require_session
    from ge_api.routers import sync_reads

    stored = SimpleNamespace(scalar_one_or_none=lambda: generation)
    app = FastAPI()
    app.include_router(sync_reads.router)
    app.dependency_overrides[require_session] = lambda: principal
    app.dependency_overrides[get_api_config] = lambda: SimpleNamespace(
        zero_enabled=True, zero_signing_secret=SecretStr(KEY)
    )
    app.dependency_overrides[get_session] = lambda: SimpleNamespace(
        execute=AsyncMock(return_value=stored)
    )
    app.dependency_overrides[get_services] = lambda: SimpleNamespace(
        settings=SimpleNamespace(identity=SimpleNamespace(api_key_prefix="ge-sk-"))
    )
    with TestClient(app) as client:
        return client.post("/sync/token")


def test_an_admin_without_a_grant_mints_its_exact_scope():
    """The page compares the stored grant, not admin's implicit rights."""
    import jwt

    from ge_core.ports.identity import Principal, Role

    response = _minted(Principal(user_id="internal-admin-7", role=Role.ADMIN), None)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["user_id"] == "internal-admin-7"
    assert body["role"] == "admin"
    assert body["can_review"] is False
    assert body["permissions_generation"] == 0
    assert body["api_key_prefix"] == "ge-sk-"
    assert type(body["expires_at"]) is int
    claims = jwt.decode(body["token"], KEY, algorithms=["HS256"], audience="ge-zero")
    assert set(claims) == {"sub", "aud", "iss", "iat", "exp", "jti"}
    assert claims["sub"] == "internal-admin-7"


def test_a_granted_contributor_mints_can_review_true():
    """An explicit review grant is JSON true, sent with its list generation."""
    from ge_core.ports.identity import Capability, Principal, Role

    granted = Principal(
        user_id="contributor-3",
        role=Role.CONTRIBUTOR,
        capabilities=frozenset({Capability.CAN_REVIEW}),
    )
    body = _minted(granted, 7).json()
    assert (body["user_id"], body["role"], body["can_review"]) == (
        "contributor-3",
        "contributor",
        True,
    )
    assert body["permissions_generation"] == 7


def test_an_api_key_is_refused_a_session_only_replica_token(monkeypatch):
    """The replica credential takes a browser session; a key cannot mint one."""
    from types import SimpleNamespace

    from fastapi import HTTPException
    from starlette.requests import Request

    from ge_api.deps import require_session

    services = SimpleNamespace(
        settings=SimpleNamespace(identity=SimpleNamespace(api_key_prefix="ge-sk-"))
    )
    monkeypatch.setattr("ge_api.deps.get_services", lambda request: services)
    request = Request(
        {
            "type": "http",
            "headers": [(b"authorization", b"Bearer ge-sk-not-a-session")],
        }
    )
    with pytest.raises(HTTPException) as refused:
        require_session(request, object())
    assert refused.value.status_code == 403
