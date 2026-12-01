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


async def test_zero_disabled_by_default(client, users):
    """An unconfigured deployment exposes no replica credential."""
    response = await client.post("/sync/token", headers=as_user("dev-contributor"))
    assert response.status_code == 503


async def test_the_token_route_refuses_an_api_key_principal(client, api_app):
    """The route takes `SessionUser`, so an API-key principal cannot mint."""
    from ge_api.deps import get_current_user
    from ge_core.ports.identity import Principal, Role

    principal = Principal(
        user_id="dev-contributor",
        role=Role.CONTRIBUTOR,
        capabilities=frozenset(),
        display_name="Dev Contributor",
        profile_complete=True,
    )

    def principal_for_route():
        """The verified principal an API key would resolve to."""
        return principal

    api_app.dependency_overrides[get_current_user] = principal_for_route
    try:
        response = await client.post(
            "/sync/token", headers={"authorization": "Bearer ge-sk-valid"}
        )
    finally:
        api_app.dependency_overrides.pop(get_current_user, None)
    assert response.status_code == 403, response.text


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


async def test_token_has_only_scoped_identity(client, users, sync_enabled):
    """No original token, role snapshot, or provider credentials enter Zero."""
    token = await _token(client)
    claims = jwt.decode(
        token, KEY, algorithms=["HS256"], audience=TOKEN_AUDIENCE, issuer=TOKEN_ISSUER
    )
    assert set(claims) == {"sub", "aud", "iss", "iat", "exp", "jti"}
    assert claims["exp"] - claims["iat"] == 300
    rejected = await client.get("/tasks", headers={"authorization": f"Bearer {token}"})
    assert rejected.status_code == 401


async def test_the_token_reply_names_the_list_generation_it_was_minted_under(
    client, session, users, sync_enabled
):
    """A benchmark the account comes to own raises the generation the next mint names,
    so a tab can tell a list newer than its token's."""
    stored = sa.select(User.permissions_generation).where(User.user_id == CB_OWNER)
    before = (await session.execute(stored)).scalar_one()
    first = await client.post("/sync/token", headers=as_user(CB_OWNER))

    await _custom_benchmark(session, 1)
    second = await client.post("/sync/token", headers=as_user(CB_OWNER))

    assert first.json()["permissions_generation"] == before
    assert first.json()["api_key_prefix"] == "ge-sk-"
    assert second.json()["permissions_generation"] == before + 1


async def test_a_second_kind_is_one_registry_row(session, users):
    """A kind registered with a loader is decided and returned with no other edit."""
    wanted = uuid4()

    async def load(_session, _principal, ids):
        """Allow every id asked."""
        return {"trial": set(ids)}

    row = ReadKind("trial", ("trial",), load)
    principal = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
    allowed = await readable_resources(
        session, principal, [SyncResource(kind="trial", id=wanted)], (row,)
    )
    assert [(r.kind, r.id) for r in allowed] == [("trial", wanted)]
    # Every kind a live subject may name has its rule row, and no row is unreachable.
    assert {row.asked for row in READ_KINDS} == set(get_args(ResourceKind))
