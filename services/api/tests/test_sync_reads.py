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
