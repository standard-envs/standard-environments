"""The SQL statements and pool checkouts one authenticated request costs."""

import json
import re
import time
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
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.testing import statement_log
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
    for marker in ("pg_advisory_xact_lock_shared", "txid_current_if_assigned"):
        if marker in text:
            return marker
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
def checkouts(isolated_engine):
    """The pool checkouts made while a test runs."""
    seen: list[int] = []

    def record(*_args) -> None:
        """Count one checkout."""
        seen.append(1)

    sa.event.listen(isolated_engine.sync_engine, "checkout", record)
    yield seen
    sa.event.remove(isolated_engine.sync_engine, "checkout", record)


@pytest.fixture
def log(isolated_engine):
    """`statement_log` on the test's engine; the helper reads `session.bind.engine`."""
    holder = SimpleNamespace(bind=SimpleNamespace(engine=isolated_engine))

    def logged():
        """Record every statement the engine's connections run in the block."""
        return statement_log(cast(AsyncSession, holder))

    return logged


# Transaction one reads the deletion, identity and user and runs the email UPDATE;
# transaction two takes the key-share lock and a lock per identity, then reads.
FIRST_TRANSACTION = [
    "SELECT identity_deletions",
    "SELECT identities",
    "UPDATE users",
    "SELECT users",
]
SECOND_TRANSACTION = ["SELECT users FOR KEY SHARE", "SELECT identities"]
LAST_READS = ["SELECT users", "SELECT EXISTS identities", "SELECT user_capabilities"]
AT_COMMIT_NO_ID = ["txid_current_if_assigned"]
AT_COMMIT_WITH_ID = ["txid_current_if_assigned", "SELECT score_refresh_queue"]


@pytest.mark.parametrize("extra_identities", [0, 2])
async def test_one_authenticated_request_runs_the_listed_statements(
    alice, checkouts, log, extra_identities
):
    """An existing identity with a complete profile and an unchanged email runs two
    transactions on two checkouts, with an advisory lock per identity."""
    await _add_identities(alice, extra_identities)
    identity, headers, lookup = _oidc(alice)
    checkouts.clear()
    with log() as statements:
        assert await identity.authenticate(headers) is not None
    labels = [_label(statement) for statement in statements]
    lookup.get.assert_not_awaited()
    expected = (
        FIRST_TRANSACTION
        + AT_COMMIT_NO_ID
        + SECOND_TRANSACTION
        + ["pg_advisory_xact_lock_shared"] * (extra_identities + 1)
        + LAST_READS
        + AT_COMMIT_WITH_ID
    )
    assert labels == expected
    assert len(checkouts) == 2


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
        (None, "commit", ["SELECT ?", *AT_COMMIT_NO_ID]),
        (
            "key share",
            "commit",
            ["SELECT ?", "SELECT users FOR KEY SHARE", *AT_COMMIT_WITH_ID],
        ),
        (
            "advisory",
            "commit",
            ["SELECT ?", "pg_advisory_xact_lock_shared", *AT_COMMIT_NO_ID],
        ),
        ("key share", "rollback", ["SELECT ?", "SELECT users FOR KEY SHARE"]),
    ],
)
async def test_the_commit_hook_on_a_transaction_that_wrote_nothing(
    alice, log, lock, end, expected
):
    """A commit runs the score projection's id select, and its queue select when the
    transaction holds an id; a rollback runs neither."""
    assert await _commit_statements(alice, log, lock, end) == expected
