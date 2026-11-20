"""Durable API keys: issue, authenticate, revoke, expire (SPEC 402)."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from ge_api.db.tables.identity import ApiKey, Identity, IdentityDeletion, User
from ge_api.services import api_keys as api_keys_module
from ge_api.services.api_keys import ApiKeyRefused, ApiKeyRepository, revoke_own_key
from ge_api.services.identity import DatabasePrincipalRepository
from ge_core.adapters.api_key_identity import ApiKeyIdentity
from ge_core.ports.identity import Principal, Role


async def _seed_user(sessions, user_id: str) -> None:
    async with sessions() as session, session.begin():
        session.add(User(user_id=user_id, role=Role.CONTRIBUTOR, is_active=True))


async def test_issued_key_authenticates_and_plaintext_is_never_stored(isolated_engine):
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    await _seed_user(sessions, "alice")
    repo = ApiKeyRepository(sessions)

    key = await repo.issue("alice", label="laptop")
    assert key.startswith("ge-sk-")

    principal = await repo.authenticate(key)
    assert principal is not None
    assert principal.user_id == "alice"

    async with sessions() as session:
        rows = (await session.scalars(sa.select(ApiKey))).all()
    assert len(rows) == 1
    row = rows[0]
    # The plaintext key, and the bare secret half of it, never appear stored.
    secret = key.split(".", 1)[1]
    assert key not in row.key_hash
    assert secret not in row.key_hash
    assert secret != row.key_hash
    assert row.last_used_at is not None


async def test_authenticate_can_be_used_more_than_once(isolated_engine):
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    await _seed_user(sessions, "alice")
    repo = ApiKeyRepository(sessions)
    key = await repo.issue("alice")

    first = await repo.authenticate(key)
    second = await repo.authenticate(key)
    assert first is not None
    assert second is not None
    assert first.user_id == second.user_id == "alice"


@pytest.mark.parametrize("change", ["inactive", "tombstoned"])
async def test_issued_key_rejects_an_ineligible_owner(isolated_engine, change):
    """Recheck owner eligibility after an issued key has authenticated."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    await _seed_user(sessions, "alice")
    provider, subject = "oidc:https://workos.example", "user_alice"
    async with sessions() as session, session.begin():
        session.add(Identity(provider=provider, subject=subject, user_id="alice"))

    repo = ApiKeyRepository(sessions)
    key = await repo.issue("alice")
    principal = await repo.authenticate(key)
    assert principal is not None
    assert principal.user_id == "alice"

    async with sessions() as session, session.begin():
        if change == "inactive":
            user = await session.get(User, "alice")
            assert user is not None
            user.is_active = False
        else:
            session.add(
                IdentityDeletion(
                    provider=provider,
                    subject=subject,
                    event_id="event_deleted",
                    deleted_at=datetime.now(UTC),
                )
            )

    assert await repo.authenticate(key) is None


async def test_two_back_to_back_authentications_produce_one_last_used_write(
    isolated_engine, monkeypatch
):
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    await _seed_user(sessions, "alice")
    repo = ApiKeyRepository(sessions)
    key = await repo.issue("alice")

    rowcounts: list[int] = []
    original = repo._touch_last_used

    async def spy(session, prefix, now):
        """Record whether authentication attempted a usage write."""
        count = await original(session, prefix, now)
        rowcounts.append(count)
        return count

    monkeypatch.setattr(repo, "_touch_last_used", spy)

    await repo.authenticate(key)
    await repo.authenticate(key)

    # The in-memory precheck (PR 276) skips the second call outright since the
    # first just set last_used_at; only one call, and it writes the one row.
    assert len(rowcounts) == 1
    assert sum(rowcounts) == 1


async def test_concurrent_authentications_produce_exactly_one_last_used_write(
    isolated_engine, monkeypatch
):
    """The atomic write lives in the UPDATE's WHERE, not a bare read-then-write,
    so several concurrent callers who all see a stale key still write once."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    await _seed_user(sessions, "alice")
    repo = ApiKeyRepository(sessions)
    key = await repo.issue("alice")
    prefix = key[len("ge-sk-") :].split(".", 1)[0]
    stale = datetime.now(UTC) - timedelta(minutes=10)
    async with sessions() as session, session.begin():
        row = await session.get(ApiKey, prefix)
        row.last_used_at = stale

    rowcounts: list[int] = []
    original = repo._touch_last_used

    async def spy(session, prefix_arg, now):
        """Count actual writes from concurrent authentication requests."""
        count = await original(session, prefix_arg, now)
        rowcounts.append(count)
        return count

    monkeypatch.setattr(repo, "_touch_last_used", spy)

    results = await asyncio.gather(*(repo.authenticate(key) for _ in range(8)))

    assert all(principal is not None for principal in results)
    assert sum(rowcounts) == 1


async def test_a_warm_key_skips_the_last_used_update_entirely(
    isolated_engine, monkeypatch
):
    """Codex (PR 276): a key touched seconds ago must not open a second
    transaction per request -- the in-memory precheck should short-circuit."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    await _seed_user(sessions, "alice")
    repo = ApiKeyRepository(sessions)
    key = await repo.issue("alice")
    await repo.authenticate(key)

    calls: list[str] = []
    original = repo._touch_last_used

    async def spy(session, prefix, now):
        """Record whether authentication attempted a usage write."""
        calls.append(prefix)
        return await original(session, prefix, now)

    monkeypatch.setattr(repo, "_touch_last_used", spy)

    principal = await repo.authenticate(key)

    assert principal is not None
    assert calls == []


async def test_last_used_at_is_rewritten_after_the_throttle_window(isolated_engine):
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    await _seed_user(sessions, "alice")
    repo = ApiKeyRepository(sessions)
    key = await repo.issue("alice")
    prefix = key[len("ge-sk-") :].split(".", 1)[0]

    await repo.authenticate(key)
    stale = datetime.now(UTC) - timedelta(minutes=10)
    async with sessions() as session, session.begin():
        row = await session.get(ApiKey, prefix)
        row.last_used_at = stale

    await repo.authenticate(key)

    async with sessions() as session:
        row = await session.get(ApiKey, prefix)
        assert row.last_used_at > stale


async def test_a_failed_last_used_write_does_not_fail_authentication(isolated_engine):
    """A database error in the usage write leaves a verified request usable."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    await _seed_user(sessions, "alice")
    repo = ApiKeyRepository(sessions)
    key = await repo.issue("alice")

    async with sessions.begin() as session:
        await session.execute(
            sa.text("ALTER TABLE api_keys ADD CHECK (last_used_at IS NULL)")
        )

    principal = await repo.authenticate(key)

    assert principal is not None
    assert principal.user_id == "alice"
    async with sessions() as session:
        assert await session.scalar(sa.select(ApiKey.last_used_at)) is None


async def test_cold_authentication_finishes_while_revoke_holds_the_key(isolated_engine):
    """A cold request can skip a stamp while a concurrent revoke holds its row."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    await _seed_user(sessions, "alice")
    repo = ApiKeyRepository(sessions)
    key = await repo.issue("alice")
    prefix = key.removeprefix("ge-sk-").split(".", 1)[0]

    async with sessions.begin() as revoker:
        assert await revoke_own_key(revoker, "alice", prefix)
        async with asyncio.timeout(5):
            principal = await repo.authenticate(key)
        assert principal is not None and principal.user_id == "alice"

    assert await repo.authenticate(key) is None
    async with sessions() as session:
        row = await session.get(ApiKey, prefix)
        assert (
            row is not None and row.revoked_at is not None and row.last_used_at is None
        )


@pytest.mark.parametrize("invalidated", ["revoked_at", "expires_at"])
async def test_cold_key_is_not_stamped_if_invalidated_after_validation(
    isolated_engine, monkeypatch, invalidated
):
    """The optional write checks key liveness again after a committed change."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    await _seed_user(sessions, "alice")
    repo = ApiKeyRepository(sessions)
    key = await repo.issue("alice")
    prefix = key.removeprefix("ge-sk-").split(".", 1)[0]
    locked_principal = DatabasePrincipalRepository.locked_principal

    async def invalidate_before_read(session, user_id):
        """Commit the key change after credential validation."""
        if invalidated == "revoked_at":
            assert await repo.revoke(prefix)
        else:
            async with sessions.begin() as writer:
                row = await writer.get(ApiKey, prefix)
                assert row is not None
                row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        return await locked_principal(session, user_id)

    monkeypatch.setattr(
        DatabasePrincipalRepository,
        "locked_principal",
        staticmethod(invalidate_before_read),
    )
    principal = await repo.authenticate(key)
    assert principal is not None and principal.user_id == "alice"
    assert await repo.authenticate(key) is None
    async with sessions() as session:
        row = await session.get(ApiKey, prefix)
        assert row is not None and row.last_used_at is None


async def test_revoked_key_no_longer_authenticates(isolated_engine):
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    await _seed_user(sessions, "alice")
    repo = ApiKeyRepository(sessions)
    key = await repo.issue("alice")
    prefix = key[len("ge-sk-") :].split(".", 1)[0]

    assert await repo.authenticate(key) is not None
    assert await repo.revoke(prefix) is True
    assert await repo.authenticate(key) is None
    # Revoking twice is reported, not an error.
    assert await repo.revoke(prefix) is False


async def test_expired_key_no_longer_authenticates(isolated_engine):
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    await _seed_user(sessions, "alice")
    repo = ApiKeyRepository(sessions)
    key = await repo.issue("alice", expires_in_days=1)
    prefix = key[len("ge-sk-") :].split(".", 1)[0]

    async with sessions() as session, session.begin():
        row = await session.get(ApiKey, prefix)
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)

    assert await repo.authenticate(key) is None


async def test_old_prefix_plus_user_id_derivation_no_longer_authenticates(
    isolated_engine,
):
    """The guessable `dev_identity.py` scheme this ticket replaces (SPEC 402)."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    await _seed_user(sessions, "dev-contributor")
    repo = ApiKeyRepository(sessions)
    await repo.issue("dev-contributor")

    guessed = "ge-sk-dev-contributor"
    assert await repo.authenticate(guessed) is None


async def test_malformed_and_unknown_keys_fail_closed(isolated_engine):
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    repo = ApiKeyRepository(sessions)

    assert await repo.authenticate("not-a-key") is None
    assert await repo.authenticate("ge-sk-") is None
    assert await repo.authenticate("ge-sk-noSecretHere") is None
    assert await repo.authenticate("ge-sk-unknownprefix.somesecret") is None


async def test_issue_retries_past_a_colliding_prefix(isolated_engine, monkeypatch):
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    await _seed_user(sessions, "alice")
    repo = ApiKeyRepository(sessions)
    taken = await repo.issue("alice")
    taken_prefix = taken[len("ge-sk-") :].split(".", 1)[0]

    calls = iter([taken_prefix, "freshprefix12"])
    monkeypatch.setattr(api_keys_module, "_generate_prefix", lambda: next(calls))

    second = await repo.issue("alice")

    assert second.startswith("ge-sk-freshprefix12.")


async def test_issue_does_not_swallow_an_unknown_user_error(isolated_engine):
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    repo = ApiKeyRepository(sessions)

    with pytest.raises(ApiKeyRefused):
        await repo.issue("no-such-user")


async def test_issue_completes_on_a_single_connection_pool(isolated_engine) -> None:
    """Codex (PR 276): issue() re-checked the owner via principal_for()'s own
    session while its insert transaction was open; a pool of one starves that."""
    single = create_async_engine(
        isolated_engine.url, pool_size=1, max_overflow=0, pool_timeout=3
    )
    try:
        sessions = async_sessionmaker(single, expire_on_commit=False)
        await _seed_user(sessions, "alice")
        repo = ApiKeyRepository(sessions)

        key = await asyncio.wait_for(repo.issue("alice"), timeout=8)

        assert key.startswith("ge-sk-")
    finally:
        await single.dispose()


class _StubDelegate:
    def __init__(self) -> None:
        self.authenticate_calls: list[dict[str, str]] = []

    async def authenticate(self, headers):
        self.authenticate_calls.append(dict(headers))
        return None

    async def principal_for(self, user_id: str):
        return Principal(user_id=user_id, role=Role.CONTRIBUTOR)


class _StubKeys:
    def __init__(self, principal: Principal | None) -> None:
        self._principal = principal
        self.authenticate_calls: list[str] = []

    async def authenticate(self, key: str):
        self.authenticate_calls.append(key)
        return self._principal


async def test_api_key_identity_routes_prefixed_bearer_to_keys_not_delegate():
    principal = Principal(user_id="alice", role=Role.CONTRIBUTOR)
    keys = _StubKeys(principal)
    delegate = _StubDelegate()
    identity = ApiKeyIdentity(delegate, keys, "ge-sk-")

    result = await identity.authenticate({"Authorization": "Bearer ge-sk-abc.def"})

    assert result is principal
    assert keys.authenticate_calls == ["ge-sk-abc.def"]
    assert delegate.authenticate_calls == []


async def test_api_key_identity_wrong_key_fails_closed_no_fallthrough():
    keys = _StubKeys(None)
    delegate = _StubDelegate()
    identity = ApiKeyIdentity(delegate, keys, "ge-sk-")

    result = await identity.authenticate({"Authorization": "Bearer ge-sk-wrong.key"})

    assert result is None
    assert delegate.authenticate_calls == []


async def test_api_key_identity_delegates_non_key_bearer():
    keys = _StubKeys(None)
    delegate = _StubDelegate()
    identity = ApiKeyIdentity(delegate, keys, "ge-sk-")

    await identity.authenticate({"Authorization": "Bearer some.jwt.token"})

    assert keys.authenticate_calls == []
    assert delegate.authenticate_calls == [{"Authorization": "Bearer some.jwt.token"}]


async def test_api_key_identity_with_empty_prefix_always_delegates():
    """402: an empty key_prefix must not turn every bearer into a key lookup."""
    keys = _StubKeys(None)
    delegate = _StubDelegate()
    identity = ApiKeyIdentity(delegate, keys, "")

    await identity.authenticate({"Authorization": "Bearer anything-at-all"})

    assert keys.authenticate_calls == []
    assert delegate.authenticate_calls == [{"Authorization": "Bearer anything-at-all"}]


def test_generated_prefixes_are_hex_so_the_cli_can_always_name_them() -> None:
    """Gate flake root cause (PR 276): a url-safe prefix starting with '-' made
    `users api-key revoke <prefix>` an argparse error; hex never can."""
    from ge_api.services.api_keys import _generate_prefix

    samples = {_generate_prefix() for _ in range(2000)}
    assert all(re.fullmatch(r"[0-9a-f]{12}", p) for p in samples), sorted(samples)[:3]
    assert len(samples) > 1990


async def test_operator_issue_and_revoke_are_audited(isolated_engine):
    """The operator CLI's create and revoke each leave an `operator` audit row."""
    from ge_api.db.tables.identity import ApiKeyEvent

    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    await _seed_user(sessions, "alice")
    repo = ApiKeyRepository(sessions)
    prefix = (await repo.issue("alice"))[len("ge-sk-") :].split(".", 1)[0]
    assert await repo.revoke(prefix) is True
    async with sessions() as session:
        rows = (
            await session.execute(
                sa.select(ApiKeyEvent.action, ApiKeyEvent.actor, ApiKeyEvent.user_id)
                .where(ApiKeyEvent.prefix == prefix)
                .order_by(ApiKeyEvent.event_id)
            )
        ).all()
    assert [tuple(r) for r in rows] == [
        ("created", "operator", "alice"),
        ("revoked", "operator", "alice"),
    ]


async def _until_a_backend_waits_on_a_lock(engine, timeout: float = 10.0) -> None:
    """Return once some backend in this database is blocked on a lock, as Postgres
    reports it; a fresh connection per poll, since a transaction caches the view."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        async with engine.connect() as conn:
            waiting = await conn.scalar(
                sa.text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            )
        if waiting:
            return
        assert loop.time() < deadline, "no backend reached a lock wait"
        await asyncio.sleep(0.01)


async def test_operator_revoke_waits_for_a_concurrent_revoke(isolated_engine):
    """Two revokes of one key give one revocation and one audit row."""
    from ge_api.db.tables.identity import ApiKeyEvent

    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    await _seed_user(sessions, "alice")
    repo = ApiKeyRepository(sessions)
    prefix = (await repo.issue("alice"))[len("ge-sk-") :].split(".", 1)[0]
    async with sessions() as holder, holder.begin():
        row = await holder.scalar(
            sa.select(ApiKey).where(ApiKey.prefix == prefix).with_for_update()
        )
        racing = asyncio.create_task(repo.revoke(prefix))
        await _until_a_backend_waits_on_a_lock(isolated_engine)
        row.revoked_at = datetime.now(UTC)
    assert await racing is False
    async with sessions() as session:
        revoked = await session.scalar(
            sa.select(sa.func.count()).where(
                ApiKeyEvent.prefix == prefix, ApiKeyEvent.action == "revoked"
            )
        )
    assert revoked == 0


async def test_concurrent_creates_never_pass_the_hourly_limit(isolated_engine):
    """Five creates racing one short of the hourly limit: the lock lets one through."""
    from ge_api.services.api_keys import (
        MAX_KEYS_PER_HOUR,
        ApiKeyLimited,
        issue_own_key,
    )

    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    await _seed_user(sessions, "alice")
    recent = datetime.now(UTC) - timedelta(minutes=5)
    async with sessions() as session, session.begin():
        for n in range(MAX_KEYS_PER_HOUR - 1):
            session.add(
                ApiKey(
                    prefix=f"{n:012x}",
                    user_id="alice",
                    salt="s",
                    key_hash="h",
                    created_at=recent,
                )
            )

    async def create() -> bool:
        """One Settings create in its own transaction; False when it is refused."""
        async with sessions() as session, session.begin():
            try:
                await issue_own_key(
                    session, "alice", key_prefix="ge-sk-", label="x", expires_in_days=90
                )
            except ApiKeyLimited:
                return False
            await asyncio.sleep(0.2)  # hold the transaction so the others overlap it
            return True

    assert sum(await asyncio.gather(*(create() for _ in range(5)))) == 1
    async with sessions() as session:
        live = await session.scalar(
            sa.select(sa.func.count()).where(
                ApiKey.user_id == "alice", ApiKey.revoked_at.is_(None)
            )
        )
    assert live == MAX_KEYS_PER_HOUR
