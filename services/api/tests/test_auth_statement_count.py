"""The SQL statements and pool checkouts one authenticated request costs."""

import json
import re
import time
from dataclasses import replace
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import httpx
import jwt
import pytest
import sqlalchemy as sa
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables.identity import Identity, User
from ge_api.services.api_keys import ApiKeyRepository
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.testing import statement_log
from ge_core.adapters.api_key_identity import ApiKeyIdentity
from ge_core.adapters.oidc_identity import OidcIdentity, workos_provider
from ge_core.config import IdentitySettings
from ge_core.ports.identity import Role

EMAIL = "alice@example.com"
SETTINGS = IdentitySettings(
    workos_client_id="client_test", oidc_issuer="https://api.workos.com/"
)
PROVIDER = workos_provider(SETTINGS)


def _label(statement: str) -> str:
    """A statement's verb and first table, naming the lock or function it calls."""
    text = " ".join(statement.split())
    if "score_refresh_queue" in text and "txid_current_if_assigned" in text:
        return "SELECT score_refresh_queue (txid_current_if_assigned)"
    for marker in ("pg_advisory_xact_lock_shared", "txid_current_if_assigned"):
        if marker in text:
            return marker
    if "JOIN user_capabilities" in text and "identity_deletions" in text:
        return "SELECT principal, tombstone and capabilities"
    if "identities" in text and "identity_deletions" in text:
        return "SELECT identity and tombstone"
    table = re.search(r'(?:FROM|UPDATE|INTO)\s+"?(\w+)"?', text)
    verb = "SELECT EXISTS" if text.startswith("SELECT EXISTS") else text.split()[0]
    label = f"{verb} {table.group(1) if table else '?'}"
    return label + (" FOR KEY SHARE" if "FOR KEY SHARE" in text else "")


@pytest.fixture
async def alice(isolated_engine):
    """A complete-profile account with one identity, as its sessionmaker."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with sessions() as session, session.begin():
        session.add(
            User(
                user_id="alice-user",
                role=Role.CONTRIBUTOR,
                is_active=True,
                email=EMAIL,
                first_name="Alice",
                last_name="Smith",
            )
        )
        await session.flush()
        session.add(Identity(provider=PROVIDER, subject="alice", user_id="alice-user"))
    return sessions


async def _add_identities(sessions, count: int) -> None:
    """Give the account `count` more identities."""
    async with sessions() as session, session.begin():
        session.add_all(
            Identity(provider=PROVIDER, subject=f"alice-{n}", user_id="alice-user")
            for n in range(count)
        )


def _oidc(sessions):
    """The real OIDC adapter, a signed token for `alice`, and the WorkOS lookup stub."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk["kid"] = "test-key"
    lookup = AsyncMock()
    identity = OidcIdentity(
        SETTINGS,
        DatabasePrincipalRepository(sessions, workos_users=lookup),
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"keys": [jwk]})
        ),
    )
    now = int(time.time())
    claims = {
        "iss": "https://api.workos.com/",
        "sub": "alice",
        "sid": "test-session",
        "iat": now,
        "exp": now + 300,
        "email": EMAIL,
    }
    token = jwt.encode(claims, key, algorithm="RS256", headers={"kid": "test-key"})
    return identity, {"Authorization": f"Bearer {token}"}, lookup


@pytest.fixture
def connection_events(isolated_engine):
    """The pool checkouts and transaction starts made while a test runs."""
    seen: list[str] = []

    def checkout(*_args) -> None:
        """Count one checkout."""
        seen.append("checkout")

    def begin(_connection) -> None:
        """Count one transaction."""
        seen.append("begin")

    sa.event.listen(isolated_engine.sync_engine, "checkout", checkout)
    sa.event.listen(isolated_engine.sync_engine, "begin", begin)
    yield seen
    sa.event.remove(isolated_engine.sync_engine, "checkout", checkout)
    sa.event.remove(isolated_engine.sync_engine, "begin", begin)


@pytest.fixture
def log(isolated_engine):
    """`statement_log` on the test's engine; the helper reads `session.bind.engine`."""
    holder = SimpleNamespace(bind=SimpleNamespace(engine=isolated_engine))

    def logged():
        """Record every statement the engine's connections run in the block."""
        return statement_log(cast(AsyncSession, holder))

    return logged


AT_COMMIT = ["SELECT score_refresh_queue (txid_current_if_assigned)"]


@pytest.mark.parametrize("extra_identities", [0, 2])
async def test_one_authenticated_request_runs_the_listed_statements(
    alice, api_app, client, connection_events, log, extra_identities
):
    """A complete profile with an unchanged email takes one transaction and checkout."""
    await _add_identities(alice, extra_identities)
    identity, headers, lookup = _oidc(alice)
    api_app.state.services = replace(api_app.state.services, identity=identity)
    connection_events.clear()
    with log() as statements:
        response = await client.get("/identity/current", headers=headers)
    assert response.status_code == 200
    assert response.json() == {
        "user_id": "alice-user",
        "role": Role.CONTRIBUTOR.value,
        "capabilities": [],
        "display_name": None,
        "profile_complete": True,
    }
    labels = [_label(statement) for statement in statements]
    lookup.get.assert_not_awaited()
    assert labels == [
        "SELECT identity and tombstone",
        "SELECT users FOR KEY SHARE",
        "pg_advisory_xact_lock_shared",
        "SELECT principal, tombstone and capabilities",
        *AT_COMMIT,
    ]
    assert (
        'ORDER BY identities.provider COLLATE "C", identities.subject COLLATE "C"'
        in statements[2]
    )
    assert connection_events == ["checkout", "begin"]


@pytest.mark.parametrize("warm", [False, True])
async def test_api_key_authentication_uses_one_checkout(
    alice, api_app, client, connection_events, log, warm
):
    """Both key paths run in one transaction, with a savepoint for a cold key."""
    repository = ApiKeyRepository(alice)
    key = await repository.issue("alice-user")
    services = api_app.state.services
    identity = ApiKeyIdentity(services.identity, repository, "ge-sk-")
    api_app.state.services = replace(services, identity=identity)
    headers = {"Authorization": f"Bearer {key}"}
    if warm:
        assert (
            await client.get("/identity/current", headers=headers)
        ).status_code == 200
    connection_events.clear()
    with log() as statements:
        response = await client.get("/identity/current", headers=headers)
    assert response.status_code == 200
    assert response.json() == {
        "user_id": "alice-user",
        "role": Role.CONTRIBUTOR.value,
        "capabilities": [],
        "display_name": None,
        "profile_complete": True,
    }
    assert connection_events == ["checkout", "begin"]
    assert len(statements) == (7 if warm else 10)


async def _commit_statements(sessions, log, lock: str | None, end: str) -> list[str]:
    """The statements one transaction that wrote nothing runs, after `lock` if given."""
    async with sessions() as session:
        with log() as statements:
            await session.execute(sa.text("SELECT 1"))
            if lock == "key share":
                await session.execute(
                    sa.select(User.user_id)
                    .where(User.user_id == "alice-user")
                    .with_for_update(read=True, key_share=True)
                )
            if lock == "advisory":
                await session.execute(
                    sa.select(sa.func.pg_advisory_xact_lock_shared(1))
                )
            await getattr(session, end)()
    return [_label(statement) for statement in statements]


@pytest.mark.parametrize(
    ("lock", "end", "expected"),
    [
        (None, "commit", ["SELECT ?", *AT_COMMIT]),
        (
            "key share",
            "commit",
            ["SELECT ?", "SELECT users FOR KEY SHARE", *AT_COMMIT],
        ),
        (
            "advisory",
            "commit",
            ["SELECT ?", "pg_advisory_xact_lock_shared", *AT_COMMIT],
        ),
        ("key share", "rollback", ["SELECT ?", "SELECT users FOR KEY SHARE"]),
    ],
)
async def test_the_commit_hook_on_a_transaction_that_wrote_nothing(
    alice, log, lock, end, expected
):
    """A commit runs one score-projection queue select whether or not the transaction
    holds an id; a rollback runs none."""
    assert await _commit_statements(alice, log, lock, end) == expected
