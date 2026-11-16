"""Identity mapping preserves ownership through concurrent login and suspension."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables.identity import (
    Contributor,
    Identity,
    IdentityDeletion,
    User,
    UserCapability,
)
from ge_api.services.identity import DatabasePrincipalRepository
from ge_core.models.user import ContributorStatus
from ge_core.ports.identity import Capability, Role


async def test_concurrent_first_login_is_one_minimum_privilege_account(isolated_engine):
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    repository = DatabasePrincipalRepository(sessions)
    principals = await asyncio.gather(
        *(repository.resolve("workos-test", "alice") for _ in range(8))
    )
    assert len({principal.user_id for principal in principals}) == 1
    assert all(
        principal.role is Role.CONTRIBUTOR and not principal.capabilities
        for principal in principals
    )
    async with sessions() as session:
        assert await session.scalar(sa.select(sa.func.count()).select_from(User)) == 1
        assert (
            await session.scalar(sa.select(sa.func.count()).select_from(Identity)) == 1
        )

        assert (
            await session.scalar(sa.select(sa.func.count()).select_from(Contributor))
            == 1
        )
        profile = await session.get(Contributor, principals[0].user_id)
        assert profile.status is ContributorStatus.QUALIFYING
        assert str(UUID(profile.handle)) == principals[0].user_id
        assert profile.accepted_task_count == 0
        assert profile.rejected_task_count == 0
        assert profile.benchmark_inclusion_count == 0
        assert profile.calibration_score is None


@pytest.mark.parametrize(
    "standing", [None, ContributorStatus.ACTIVE, ContributorStatus.SUSPENDED]
)
async def test_existing_identity_does_not_create_or_reset_contributor_standing(
    isolated_engine, standing
):
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    repository = DatabasePrincipalRepository(sessions)
    async with sessions() as session, session.begin():
        session.add(User(user_id="existing", role=Role.CONTRIBUTOR, is_active=True))
        await session.flush()
        session.add(
            Identity(provider="workos-test", subject="existing", user_id="existing")
        )
        if standing is not None:
            session.add(
                Contributor(
                    user_id="existing",
                    handle="existing-handle",
                    status=standing,
                    accepted_task_count=3,
                )
            )
    assert (await repository.resolve("workos-test", "existing")).user_id == "existing"
    async with sessions() as session:
        profile = await session.get(Contributor, "existing")
        if standing is None:
            assert profile is None
        else:
            assert profile.status is standing
            assert profile.handle == "existing-handle"
            assert profile.accepted_task_count == 3


def _signed_identity(sessions, subject, email=None, workos_users=None):
    """The real OIDC adapter over `sessions` and `workos_users`, and headers with a
    token for `subject` that carries `email` as its signed claim when given."""
    # Review finding shown invalid: these local imports match
    # test_signed_users_cannot_read_each_others_credentials in this file, and the
    # ge-core token builder lives in that package's tests, which API tests never import.
    import json
    import time

    import httpx
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    from ge_core.adapters.oidc_identity import OidcIdentity
    from ge_core.config import IdentitySettings

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk["kid"] = "test-key"
    identity = OidcIdentity(
        IdentitySettings(
            workos_client_id="client_test", oidc_issuer="https://api.workos.com/"
        ),
        DatabasePrincipalRepository(sessions, workos_users=workos_users),
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"keys": [jwk]})
        ),
    )
    now = int(time.time())
    claims = {
        "iss": "https://api.workos.com/",
        "sub": subject,
        "sid": "test-session",
        "iat": now,
        "exp": now + 300,
    }
    if email is not None:
        claims["email"] = email
    token = jwt.encode(claims, key, algorithm="RS256", headers={"kid": "test-key"})
    return identity, {"Authorization": f"Bearer {token}"}


async def _account_rows(sessions) -> tuple[int, int, int]:
    """How many users, identities and contributors are stored."""
    async with sessions() as session:
        users, identities, contributors = [
            await session.scalar(sa.select(sa.func.count()).select_from(table))
            for table in (User, Identity, Contributor)
        ]
    return users, identities, contributors


async def test_a_stream_recheck_of_a_deleted_identity_is_refused_and_writes_nothing(
    isolated_engine,
):
    """A live stream's re-check refuses an identity whose row is gone and creates
    no account; an ordinary request still signs it in as a new account."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    identity, headers = _signed_identity(sessions, "alice")
    assert await identity.authenticate(headers) is not None
    async with sessions() as session, session.begin():
        await session.execute(sa.delete(Identity))
    assert await _account_rows(sessions) == (1, 0, 1)

    assert await identity.authenticate_for_stream(headers) is None
    assert await _account_rows(sessions) == (1, 0, 1)

    assert await identity.authenticate(headers) is not None
    assert await _account_rows(sessions) == (2, 1, 2)


async def test_a_stream_recheck_writes_neither_the_email_nor_a_profile_lookup(
    isolated_engine,
):
    """A stream re-check leaves the stored email and the profile-lookup claim as they
    are and never calls WorkOS; the next ordinary sign-in still stores the email."""
    from unittest.mock import AsyncMock

    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    lookup = AsyncMock()
    lookup.get.return_value = None
    identity, headers = _signed_identity(
        sessions, "alice", email="new@example.com", workos_users=lookup
    )
    assert await identity.authenticate(headers) is not None
    lookup.get.assert_awaited_once()
    async with sessions() as session, session.begin():
        await session.execute(sa.update(User).values(email="old@example.com"))
        await session.execute(sa.update(Identity).values(profile_lookup_at=None))
    lookup.reset_mock()

    assert await identity.authenticate_for_stream(headers) is not None
    lookup.get.assert_not_awaited()
    async with sessions() as session:
        stored = await session.execute(
            sa.select(User.email, Identity.profile_lookup_at).join(Identity)
        )
        assert stored.one() == ("old@example.com", None)

    assert await identity.authenticate(headers) is not None
    async with sessions() as session:
        assert await session.scalar(sa.select(User.email)) == "new@example.com"


async def test_a_stream_recheck_maps_only_an_identity_under_the_configured_provider(
    isolated_engine,
):
    """A re-check ignores another provider's identity with the same subject: refused
    before this provider's first sign-in, then mapped to its own account."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    other = await DatabasePrincipalRepository(sessions).resolve(
        "oidc:https://login.example.com/:client_other", "alice"
    )
    assert other is not None
    identity, headers = _signed_identity(sessions, "alice")

    assert await identity.authenticate_for_stream(headers) is None
    assert await _account_rows(sessions) == (1, 1, 1)

    own = await identity.authenticate(headers)
    assert own is not None and own.user_id != other.user_id
    rechecked = await identity.authenticate_for_stream(headers)
    assert rechecked is not None and rechecked.user_id == own.user_id


@pytest.mark.parametrize("state", ["inactive", "tombstoned"])
async def test_a_stream_recheck_refuses_a_linked_identity_whose_account_is_closed(
    isolated_engine, state
):
    """A re-check refuses a still-linked identity once its account is deactivated or a
    provider deletion tombstones the identity, and writes no row."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    identity, headers = _signed_identity(sessions, "alice")
    assert await identity.authenticate(headers) is not None
    assert await identity.authenticate_for_stream(headers) is not None
    async with sessions() as session, session.begin():
        if state == "inactive":
            await session.execute(sa.update(User).values(is_active=False))
        else:
            session.add(
                IdentityDeletion(
                    provider="oidc:https://api.workos.com/:client_test",
                    subject="alice",
                    event_id="event_test",
                    deleted_at=datetime.now(UTC),
                )
            )

    assert await identity.authenticate_for_stream(headers) is None
    assert await _account_rows(sessions) == (1, 1, 1)


async def test_a_stream_recheck_reads_the_account_in_one_session(isolated_engine):
    """The re-check looks up the identity and its account in one transaction, so each
    re-check of a held stream costs one connection checkout."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    opened = 0

    def counted():
        """Open a session from `sessions`, counting it."""
        nonlocal opened
        opened += 1
        return sessions()

    identity, headers = _signed_identity(counted, "alice")
    assert await identity.authenticate(headers) is not None
    opened = 0
    assert await identity.authenticate_for_stream(headers) is not None
    assert opened == 1


async def test_sign_in_stores_the_token_email_on_the_account(isolated_engine):
    """The email a token carries is stored, kept current, and never cleared."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    repository = DatabasePrincipalRepository(sessions)
    first = await repository.resolve("workos-test", "alice", email="a@one.test")
    await repository.resolve("workos-test", "alice", email="a@two.test")
    await repository.resolve("workos-test", "alice")
    async with sessions() as session:
        user = await session.get(User, first.user_id)
        assert user.email == "a@two.test"


async def test_an_existing_account_gets_its_email_on_its_next_request(isolated_engine):
    """An account made before the claim existed fills on its next signed request."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    repository = DatabasePrincipalRepository(sessions)
    async with sessions() as session, session.begin():
        session.add(User(user_id="existing", role=Role.ADMIN, is_active=True))
        await session.flush()
        session.add(
            Identity(provider="workos-test", subject="existing", user_id="existing")
        )
    principal = await repository.resolve(
        "workos-test", "existing", email="owner@example.com"
    )
    assert principal.role is Role.ADMIN
    async with sessions() as session:
        assert (await session.get(User, "existing")).email == "owner@example.com"


async def test_identities_do_not_share_users_and_suspension_is_durable(isolated_engine):
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    repository = DatabasePrincipalRepository(sessions)
    alice = await repository.resolve("workos-test", "alice")
    bob = await repository.resolve("workos-test", "bob")
    other_environment = await repository.resolve("workos-other", "alice")
    assert len({alice.user_id, bob.user_id, other_environment.user_id}) == 3
    async with sessions() as session, session.begin():
        user = await session.get(User, alice.user_id)
        user.is_active = False
    assert await repository.resolve("workos-test", "alice") is None
    assert await repository.principal_for(alice.user_id) is None
    assert await repository.principal_for("missing-user") is None
    assert (await repository.principal_for(bob.user_id)).user_id == bob.user_id


async def test_permissions_come_from_current_database_grants(isolated_engine):
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    repository = DatabasePrincipalRepository(sessions)
    alice = await repository.resolve("workos-test", "alice")
    async with sessions() as session, session.begin():
        session.add(
            UserCapability(user_id=alice.user_id, capability=Capability.CAN_REVIEW)
        )
    assert (await repository.principal_for(alice.user_id)).capabilities == {
        Capability.CAN_REVIEW
    }
    async with sessions() as session, session.begin():
        await session.execute(
            sa.delete(UserCapability).where(UserCapability.user_id == alice.user_id)
        )
    assert not (await repository.principal_for(alice.user_id)).capabilities


async def test_current_identity_does_not_expose_provider_secrets(client, api_app):
    response = await client.get(
        "/identity/current", headers={"X-Dev-User": "dev-contributor"}
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert set(response.json()) == {
        "user_id",
        "role",
        "capabilities",
        "display_name",
        "profile_complete",
    }


async def test_current_identity_rejects_unauthenticated_requests(client, api_app):
    from unittest.mock import AsyncMock

    identity = AsyncMock()
    identity.authenticate.return_value = None
    api_app.state.services = replace(api_app.state.services, identity=identity)
    response = await client.get("/identity/current")
    assert response.status_code == 401


async def test_signed_users_cannot_read_each_others_credentials(
    client, api_app, session, users
):
    import json
    import time
    from uuid import uuid4

    import httpx
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    from ge_api.db.tables.credentials import UserCredential
    from ge_core.adapters.oidc_identity import OidcIdentity
    from ge_core.config import IdentitySettings
    from ge_core.models.credential import CredentialKind, CredentialProvider

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk["kid"] = "test-key"
    provider = "oidc:https://api.workos.com/:client_test"
    session.add_all(
        [
            Identity(provider=provider, subject="alice", user_id=users["contributor"]),
            Identity(provider=provider, subject="bob", user_id=users["admin"]),
        ]
    )
    credential = UserCredential(
        user_id=users["contributor"],
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        label="alice_private_key",
        secret_ref=f"test:{uuid4()}",
        fingerprint="synthetic",
        hint="test",
    )
    session.add(credential)
    await session.flush()
    sessions = async_sessionmaker(
        bind=await session.connection(),
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    identity = OidcIdentity(
        IdentitySettings(
            workos_client_id="client_test", oidc_issuer="https://api.workos.com/"
        ),
        DatabasePrincipalRepository(sessions),
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"keys": [jwk]})
        ),
    )
    api_app.state.services = replace(api_app.state.services, identity=identity)
    path = f"/settings/credentials/{credential.credential_id}"
    for subject, expected in [("alice", 200), ("bob", 403)]:
        encoded = jwt.encode(
            {
                "iss": "https://api.workos.com/",
                "sub": subject,
                "sid": "test-session",
                "iat": int(time.time()),
                "exp": int(time.time()) + 300,
            },
            key,
            algorithm="RS256",
            headers={"kid": "test-key"},
        )
        response = await client.get(
            path,
            headers={
                "Authorization": f"Bearer {encoded}",
                "X-Dev-User": users["contributor"],
            },
        )
        assert response.status_code == expected
        assert "secret_ref" not in response.json()
    assert (
        await client.get(path, headers={"X-Dev-User": users["contributor"]})
    ).status_code == 401


async def test_workos_recovers_missing_claim_and_names_without_replacing_edits(
    isolated_engine,
):
    """A verified WorkOS profile fills missing data and preserves user-entered names."""
    from unittest.mock import AsyncMock

    from ge_api.services.workos_users import WorkOSUser

    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    lookup = AsyncMock()
    lookup.get.return_value = WorkOSUser(
        id="user_alice",
        email="alice@example.com",
        first_name="Alice",
        last_name="Smith",
    )
    repository = DatabasePrincipalRepository(sessions, workos_users=lookup)
    first = await repository.resolve("workos-test", "user_alice")
    assert first.display_name == "Alice Smith"
    # The names WorkOS supplies complete the profile; LinkedIn is optional.
    assert first.profile_complete is True
    async with sessions() as session, session.begin():
        row = await session.get(User, first.user_id)
        assert row.email == "alice@example.com"
        assert (row.first_name, row.last_name) == ("Alice", "Smith")
        row.first_name, row.last_name, row.display_name = (
            "Alicia",
            "Jones",
            "Alicia Jones",
        )
        row.linkedin_url = "https://www.linkedin.com/in/alicia"
    updated = await repository.resolve(
        "workos-test", "user_alice", email="new@example.com"
    )
    assert updated.profile_complete is True
    async with sessions() as session:
        row = await session.get(User, first.user_id)
        assert (row.first_name, row.last_name, row.display_name) == (
            "Alicia",
            "Jones",
            "Alicia Jones",
        )
        assert row.email == "new@example.com"

    lookup.get.assert_awaited_once()
    await repository.resolve("workos-test", "user_alice")
    lookup.get.assert_awaited_once()


@pytest.mark.parametrize("missing_profile", [False, True])
async def test_workos_missing_fields_do_not_repeat_lookup_per_request(
    isolated_engine, missing_profile
):
    """Empty names and upstream failures retain a durable lookup cooldown."""
    from unittest.mock import AsyncMock

    from ge_api.services.workos_users import WorkOSUser

    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    lookup = AsyncMock()
    lookup.get.return_value = (
        None
        if missing_profile
        else WorkOSUser(id="user_alice", email="alice@example.com")
    )
    first = await DatabasePrincipalRepository(sessions, workos_users=lookup).resolve(
        "workos-test", "user_alice"
    )
    second = await DatabasePrincipalRepository(sessions, workos_users=lookup).resolve(
        "workos-test", "user_alice"
    )
    assert second.user_id == first.user_id
    lookup.get.assert_awaited_once()


async def test_workos_retries_missing_names_after_cooldown(isolated_engine):
    """An existing account can recover upstream names after an empty lookup."""
    from datetime import UTC, datetime, timedelta
    from unittest.mock import AsyncMock

    from ge_api.services.workos_users import WorkOSUser

    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    lookup = AsyncMock()
    lookup.get.return_value = WorkOSUser(id="user_alice", email="alice@example.com")
    repository = DatabasePrincipalRepository(sessions, workos_users=lookup)
    principal = await repository.resolve("workos-test", "user_alice")
    async with sessions() as session, session.begin():
        identity = await session.get(Identity, ("workos-test", "user_alice"))
        assert identity.profile_lookup_at is not None
        identity.profile_lookup_at = datetime.now(UTC) - timedelta(minutes=6)
    lookup.get.return_value = WorkOSUser(
        id="user_alice",
        email="alice@example.com",
        first_name="Alice",
        last_name="Smith",
    )
    recovered = await repository.resolve("workos-test", "user_alice")
    assert recovered.user_id == principal.user_id
    assert recovered.display_name == "Alice Smith"
    assert lookup.get.await_count == 2


async def test_workos_concurrent_recovery_claims_one_lookup(isolated_engine):
    """A pending lookup does not serialize or repeat across repository instances."""
    import asyncio
    from unittest.mock import AsyncMock

    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    started, release = asyncio.Event(), asyncio.Event()

    async def lookup_profile(provider, subject):
        """Hold one upstream request until another authentication completes."""
        started.set()
        await release.wait()
        return None

    lookup = AsyncMock()
    lookup.get.side_effect = lookup_profile
    async with asyncio.timeout(30):
        first = asyncio.create_task(
            DatabasePrincipalRepository(sessions, workos_users=lookup).resolve(
                "workos-test", "user_alice"
            )
        )
        try:
            await started.wait()
            second = await DatabasePrincipalRepository(
                sessions, workos_users=lookup
            ).resolve("workos-test", "user_alice")
        finally:
            release.set()
        assert (await first).user_id == second.user_id
    lookup.get.assert_awaited_once()


async def test_complete_account_avoids_recovery_transaction(isolated_engine):
    """Ordinary authentication uses only resolution and principal-read transactions."""
    from unittest.mock import AsyncMock

    from sqlalchemy import event

    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    repository = DatabasePrincipalRepository(sessions)
    principal = await repository.resolve("workos-test", "user_alice")
    async with sessions() as session, session.begin():
        row = await session.get(User, principal.user_id)
        row.first_name, row.last_name, row.email = "Alice", "Smith", "old@example.com"
    starts = []

    def record_transaction(connection):
        """Count database transactions used by one authentication request."""
        starts.append(connection)

    event.listen(isolated_engine.sync_engine, "begin", record_transaction)
    lookup = AsyncMock()
    try:
        await DatabasePrincipalRepository(sessions, workos_users=lookup).resolve(
            "workos-test", "user_alice", email="new@example.com"
        )
    finally:
        event.remove(isolated_engine.sync_engine, "begin", record_transaction)
    assert len(starts) == 2
    lookup.get.assert_not_awaited()
    async with sessions() as session:
        assert (await session.get(User, principal.user_id)).email == "new@example.com"


@pytest.mark.parametrize("saved_field", ["first_name", "last_name"])
async def test_workos_recovers_only_missing_half_of_saved_name(
    isolated_engine, saved_field
):
    """Partial profiles keep the saved name while recovering the missing half."""
    from unittest.mock import AsyncMock

    from ge_api.services.workos_users import WorkOSUser

    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    first = await DatabasePrincipalRepository(sessions).resolve(
        "workos-test", "user_alice"
    )
    async with sessions() as session, session.begin():
        row = await session.get(User, first.user_id)
        setattr(row, saved_field, "Saved")
    lookup = AsyncMock()
    lookup.get.return_value = WorkOSUser(
        id="user_alice",
        email="alice@example.com",
        first_name="Alice",
        last_name="Smith",
    )
    await DatabasePrincipalRepository(sessions, workos_users=lookup).resolve(
        "workos-test", "user_alice"
    )
    async with sessions() as session:
        row = await session.get(User, first.user_id)
        assert row.first_name == ("Saved" if saved_field == "first_name" else "Alice")
        assert row.last_name == ("Saved" if saved_field == "last_name" else "Smith")
    lookup.get.assert_awaited_once()


@pytest.mark.parametrize("stored_email", [None, "original@example.com"])
async def test_workos_fallback_preserves_concurrent_signed_email(
    isolated_engine, stored_email
):
    """A delayed WorkOS response cannot replace a newer signed-token email."""
    import asyncio
    from unittest.mock import AsyncMock

    from ge_api.services.workos_users import WorkOSUser

    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    principal = await DatabasePrincipalRepository(sessions).resolve(
        "workos-test", "user_alice", email=stored_email
    )
    started, release = asyncio.Event(), asyncio.Event()

    async def lookup_profile(provider, subject):
        """Return the older upstream email only after the signed update commits."""
        started.set()
        await release.wait()
        return WorkOSUser(id=subject, email="stale@example.com")

    lookup = AsyncMock()
    lookup.get.side_effect = lookup_profile
    repository = DatabasePrincipalRepository(sessions, workos_users=lookup)
    async with asyncio.timeout(30):
        pending = asyncio.create_task(repository.resolve("workos-test", "user_alice"))
        try:
            await started.wait()
            await repository.resolve(
                "workos-test", "user_alice", email="new@example.com"
            )
        finally:
            release.set()
        await pending
    async with sessions() as session:
        assert (await session.get(User, principal.user_id)).email == "new@example.com"


def _workos_user_body(subject, email, first_name, last_name):
    """A user as WorkOS returns it from GET /user_management/users/{id}."""
    return {
        "object": "user",
        "id": subject,
        "email": email,
        "email_verified": True,
        "first_name": first_name,
        "last_name": last_name,
        "profile_picture_url": None,
        "last_sign_in_at": "2026-10-02T16:35:11.067Z",
        "locale": "en-US",
        "external_id": None,
        "metadata": {},
        "created_at": "2026-10-02T16:34:19.223Z",
        "updated_at": "2026-10-02T16:35:11.067Z",
    }


async def _quiet_account(sessions, subject, **fields):
    """An account mapped to a WorkOS subject that has sent no request since."""
    async with sessions() as session, session.begin():
        session.add(
            User(user_id=f"acct-{subject}", role=Role.DEV, is_active=True, **fields)
        )
        await session.flush()
        session.add(
            Identity(provider="workos-test", subject=subject, user_id=f"acct-{subject}")
        )


def _workos_lookup(bodies, calls):
    """WorkOSUsers over a transport that answers from `bodies` and records each GET."""
    import httpx

    from ge_api.services.workos_users import WorkOSUsers

    def reply(request):
        """Answer one user lookup the way WorkOS does."""
        subject = request.url.path.rsplit("/", 1)[-1]
        calls.append(subject)
        if subject not in bodies:
            return httpx.Response(404, json={"code": "entity_not_found"})
        return httpx.Response(200, json=bodies[subject])

    return WorkOSUsers("secret", "workos-test", transport=httpx.MockTransport(reply))


async def test_sync_fills_an_account_that_sends_no_requests(isolated_engine):
    """The identity sync fills email and names without the account signing in again."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    await _quiet_account(sessions, "user_ash")
    calls = []
    lookup = _workos_lookup(
        {
            "user_ash": _workos_user_body(
                "user_ash", "ash@elegancelabs.com", "Ashish", "Singal"
            )
        },
        calls,
    )
    repository = DatabasePrincipalRepository(sessions, workos_users=lookup)
    assert await repository.recover_missing_profiles() == 1
    async with sessions() as session:
        row = await session.get(User, "acct-user_ash")
        assert row.email == "ash@elegancelabs.com"
        assert (row.first_name, row.last_name, row.display_name) == (
            "Ashish",
            "Singal",
            "Ashish Singal",
        )
        identity = await session.get(Identity, ("workos-test", "user_ash"))
        assert identity.profile_lookup_at is not None
    assert calls == ["user_ash"]


@pytest.mark.parametrize("state", ["complete", "inactive", "tombstoned"])
async def test_sync_looks_up_only_accounts_that_can_sign_in_and_miss_fields(
    isolated_engine, state
):
    """Complete, deactivated and WorkOS-deleted accounts cost no WorkOS call."""
    from datetime import UTC, datetime

    from ge_api.db.tables.identity import IdentityDeletion

    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    fields = {
        "complete": {"email": "a@example.com", "first_name": "A", "last_name": "B"},
        "inactive": {},
        "tombstoned": {},
    }[state]
    await _quiet_account(sessions, "user_alice", **fields)
    async with sessions() as session, session.begin():
        if state == "inactive":
            (await session.get(User, "acct-user_alice")).is_active = False
        if state == "tombstoned":
            session.add(
                IdentityDeletion(
                    provider="workos-test",
                    subject="user_alice",
                    event_id="event_deleted",
                    deleted_at=datetime.now(UTC),
                )
            )
    calls = []
    body = _workos_user_body("user_alice", "alice@example.com", "Alice", "Smith")
    lookup = _workos_lookup({"user_alice": body}, calls)
    repository = DatabasePrincipalRepository(sessions, workos_users=lookup)
    assert await repository.recover_missing_profiles() == 0
    assert calls == []


async def test_sync_respects_the_lookup_cooldown(isolated_engine):
    """A subject WorkOS has no names for is asked at most once per cooldown."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    await _quiet_account(sessions, "user_alice")
    calls = []
    body = _workos_user_body("user_alice", "alice@example.com", None, None)
    lookup = _workos_lookup({"user_alice": body}, calls)
    repository = DatabasePrincipalRepository(sessions, workos_users=lookup)
    assert await repository.recover_missing_profiles() == 1
    assert await repository.recover_missing_profiles() == 0
    assert calls == ["user_alice"]
    async with sessions() as session:
        row = await session.get(User, "acct-user_alice")
        assert (row.email, row.first_name) == ("alice@example.com", None)


async def test_sync_counts_only_accounts_it_changed(isolated_engine):
    """A lookup that brings nothing new is not reported as a filled profile."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    await _quiet_account(sessions, "user_alice", email="alice@example.com")
    calls = []
    body = _workos_user_body("user_alice", "alice@example.com", None, None)
    lookup = _workos_lookup({"user_alice": body}, calls)
    repository = DatabasePrincipalRepository(sessions, workos_users=lookup)
    assert await repository.recover_missing_profiles() == 0
    assert calls == ["user_alice"]


async def test_sign_in_and_sync_share_one_missing_profile_rule(isolated_engine):
    """The sync's SQL selection and sign-in's check agree on every field combination."""
    from itertools import product

    from ge_api.services.identity import missing_profile_fields, profile_missing

    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    states = list(product([None, "", "value"], repeat=3))
    async with sessions() as session, session.begin():
        for index, (email, first, last) in enumerate(states):
            session.add(
                User(
                    user_id=f"state-{index}",
                    role=Role.DEV,
                    is_active=True,
                    email=email,
                    first_name=first,
                    last_name=last,
                )
            )
    async with sessions() as session:
        selected = set(
            await session.scalars(
                sa.select(User.user_id).where(
                    User.user_id.like("state-%"), missing_profile_fields()
                )
            )
        )
        for index in range(len(states)):
            user = await session.get(User, f"state-{index}")
            assert profile_missing(user) == (f"state-{index}" in selected), states[
                index
            ]
            assert not profile_missing(user, signed_email="a@example.com") or not (
                user.first_name and user.last_name
            )
