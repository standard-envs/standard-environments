"""The replica token the browser is minted, and the read rule a live subject names."""

from dataclasses import replace
from typing import get_args
from uuid import uuid4

import jwt
import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import OWNER as CB_OWNER
from custom_benchmark_rounds_api_support import _benchmark as _custom_benchmark
from pydantic import SecretStr

from ge_api.db.tables import User
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.sync_reads import (
    READ_KINDS,
    TOKEN_AUDIENCE,
    TOKEN_ISSUER,
    ReadKind,
    ResourceKind,
    SyncResource,
    readable_resources,
)
from ge_api.settings import ApiSettings
from ge_api.testing import (
    as_user,
)
from ge_core.ports.identity import Principal, Role

KEY = "sync-read-test-key-that-is-at-least-32-bytes"


@pytest.fixture
async def sync_enabled(api_app, session):
    """Enable dedicated replica tokens with live database identity resolution."""
    api_app.state.api_settings = ApiSettings(
        zero_enabled=True, zero_signing_secret=SecretStr(KEY)
    )
    original = api_app.state.services.identity

    class LiveIdentity:
        """Use fixture authentication but re-resolve background callers from SQL."""

        async def authenticate(self, headers):
            """Preserve ordinary test request identities."""
            return await original.authenticate(headers)

        async def principal_for(self, user_id):
            """Read changed roles and account tombstones in the current transaction."""
            return await DatabasePrincipalRepository.read_principal(session, user_id)

    api_app.state.services = replace(api_app.state.services, identity=LiveIdentity())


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






