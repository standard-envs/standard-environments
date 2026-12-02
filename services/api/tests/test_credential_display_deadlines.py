"""Credential health transitions driven by stored deadlines."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.evaluator import _EvaluatorCompiler

from ge_api.db.tables import User, UserCredential
from ge_api.services import credential_display_deadlines as displays
from ge_api.services.worker_wakes import WorkerWakes
from ge_core.credentials import oauth_refresh
from ge_core.models.credential import (
    CredentialHealth,
    CredentialKind,
    CredentialProvider,
)
from ge_core.ports.identity import Role

EXPIRY = datetime(2026, 12, 4, tzinfo=UTC)
WARNING = EXPIRY - timedelta(days=1)


def dated_key() -> UserCredential:
    """Build a detached row with a persisted warning deadline."""
    return UserCredential(
        credential_id=uuid4(),
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        label="dated key",
        expires_at=EXPIRY,
        display_health=CredentialHealth.VALID,
        display_next_at=WARNING,
        display_generation=uuid4(),
    )


@pytest.mark.anyio
async def test_dated_key_warns_then_expires_without_a_read() -> None:
    """Persist warning and expiry transitions without a credential read request."""
    credential = dated_key()
    session = AsyncMock()
    session.scalars.return_value = [credential.credential_id]
    session.scalar.return_value = credential

    await displays.advance_credential_displays(session, now=WARNING)
    assert credential.display_health == "expiring_soon"
    assert credential.display_unusable_reason is None
    assert credential.display_next_at == EXPIRY
    assert session.commit.await_count == 1

    await displays.advance_credential_displays(session, now=EXPIRY)
    assert credential.display_health == "expired"
    assert "'dated key' expired at 2026-12-04T00:00:00+00:00" in (
        credential.display_unusable_reason or ""
    )
    assert credential.display_next_at is None
    assert session.commit.await_count == 2


@pytest.mark.anyio
async def test_deadline_pass_persists_transitions_in_postgresql(
    session: AsyncSession,
) -> None:
    """Run the locked ORM query and reload both writes from the migrated schema."""
    credential = dated_key()
    credential_id = credential.credential_id
    user_id = f"deadline-{credential_id}"
    session.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
    await session.flush()
    credential.user_id = user_id
    credential.secret_ref = f"synthetic:{credential_id}"
    credential.fingerprint = str(credential_id)
    credential.hint = "test"
    session.add(credential)
    await session.commit()
    session.expunge_all()

    await displays.advance_credential_displays(session, now=WARNING)
    session.expunge_all()
    warning = await session.get(UserCredential, credential_id)
    assert warning is not None
    assert warning.display_health is CredentialHealth.EXPIRING_SOON
    assert warning.display_unusable_reason is None
    assert warning.display_next_at == EXPIRY

    await displays.advance_credential_displays(session, now=EXPIRY)
    session.expunge_all()
    expired = await session.get(UserCredential, credential_id)
    assert expired is not None
    assert expired.display_health is CredentialHealth.EXPIRED
    assert (expired.display_unusable_reason or "").startswith(
        "credential 'dated key' expired at 2026-12-04T00:00:00+00:00; re-register it"
    )
    assert expired.display_next_at is None


@pytest.mark.parametrize(
    ("provider", "kind", "expected_health"),
    [
        (CredentialProvider.OPENAI, CredentialKind.API_KEY, "expired"),
        (CredentialProvider.OPENAI, CredentialKind.OAUTH_SUBSCRIPTION, "expiring_soon"),
        (CredentialProvider.GOOGLE, CredentialKind.OAUTH_SUBSCRIPTION, "expired"),
    ],
)
@pytest.mark.anyio
async def test_recovery_uses_current_health_after_both_deadlines(
    provider: CredentialProvider, kind: CredentialKind, expected_health: str
) -> None:
    """Recover missed boundaries using the current refresh support registry."""
    credential = dated_key()
    credential.provider, credential.kind = provider, kind
    # A migration or an older writer queues a row with no stored display.
    credential.display_health = None
    session = AsyncMock()
    session.scalars.return_value = [credential.credential_id]
    session.scalar.return_value = credential

    await displays.advance_credential_displays(
        session, now=EXPIRY + timedelta(seconds=1)
    )

    assert credential.display_health == expected_health
    assert credential.display_next_at is None
    assert (credential.display_unusable_reason is not None) == (
        expected_health == "expired"
    )
    session.commit.assert_awaited_once()


@pytest.mark.anyio
async def test_revoked_key_repairs_its_reason_without_scheduling_expiry() -> None:
    """Keep revocation authoritative and clear any later expiry deadline."""
    credential = dated_key()
    credential.revoked_at = WARNING
    session = AsyncMock()
    session.scalars.return_value = [credential.credential_id]
    session.scalar.return_value = credential

    await displays.advance_credential_displays(session, now=WARNING)

    assert credential.display_health == "revoked"
    assert credential.display_unusable_reason == (
        "credential 'dated key' was revoked at 2026-12-03T00:00:00+00:00"
    )
    assert credential.display_next_at is None
    session.commit.assert_awaited_once()


@pytest.mark.anyio
async def test_moved_deadline_is_rechecked_under_the_row_lock() -> None:
    """Skip a row whose deadline changed before its lock was acquired."""
    session = AsyncMock()
    session.scalars.return_value = [uuid4()]
    # The replacement moved the deadline after the first query found the ID.
    session.scalar.return_value = None

    await displays.advance_credential_displays(session, now=WARNING)

    statement = session.scalar.await_args.args[0]
    assert "user_credentials.display_next_at <=" in str(statement)
    assert "FOR UPDATE" in str(statement)
    session.commit.assert_not_awaited()


@pytest.mark.anyio
async def test_worker_reopens_storage_on_notice_and_waits_without_idle_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Open storage only after a reconnect, committed notice or actual deadline."""
    credential = dated_key()
    session = AsyncMock()
    # Each new pass uses the next committed snapshot. Only the second pass
    # sees a due row and reads it again under the lock.
    session.execute.side_effect = [
        Mock(scalar_one=Mock(return_value=moment))
        for moment in (WARNING - timedelta(seconds=60), WARNING, WARNING)
    ]
    session.scalars.side_effect = [[], [credential.credential_id], []]
    session.scalar.side_effect = [60, credential, 86400, None]
    session.__aenter__.return_value = session
    stop = asyncio.Event()
    wakes = WorkerWakes()
    scheduled: list[float | None] = []

    async def wait(changed: asyncio.Event, _stop: asyncio.Event, delay: float | None):
        """Drive reconnect and notice events without sleeping or idle reads."""
        scheduled.append(delay)
        if len(scheduled) == 1:
            # Start with a disconnected listener. Wait for a real resubscription.
            assert session.scalar.await_count == 0
            wakes.resync()
            assert changed.is_set()
        elif len(scheduled) == 2:
            assert delay == 60
        elif len(scheduled) == 3:
            # A credential edit changes the persisted earliest deadline.
            assert credential.display_health == "expiring_soon"
            wakes.receive(None, 0, "ge_live_changes", "queue:credential-display")
            assert changed.is_set()
        else:
            assert delay is None
            stop.set()

    monkeypatch.setattr(displays, "worker_wakes", wakes)
    monkeypatch.setattr(displays, "wait_for_change", wait)

    await displays.credential_display_deadlines(Mock(return_value=session), stop)

    assert scheduled == [None, 60.0, 86400.0, None]
    statement = session.scalar.await_args.args[0]
    assert "clock_timestamp()" in str(statement)
    assert "ORDER BY user_credentials.display_next_at" in str(statement)
    assert session.__aenter__.await_count == 3


@pytest.mark.anyio
async def test_worker_retries_due_credential_after_database_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed query backs off, then a fresh session commits the due warning."""
    credential = dated_key()
    failed_session = AsyncMock()
    recovered_session = AsyncMock()
    for session in (failed_session, recovered_session):
        session.__aenter__.return_value = session
        session.execute.return_value = Mock(scalar_one=Mock(return_value=WARNING))
    failed_session.scalars.side_effect = OSError("database disconnected")
    recovered_session.scalars.return_value = [credential.credential_id]
    recovered_session.scalar.side_effect = [credential, 86400.0]
    factory = Mock(side_effect=[failed_session, recovered_session])

    stop = asyncio.Event()
    wakes = WorkerWakes()
    wakes.resync()
    backoff = AsyncMock(side_effect=[None])
    wait = AsyncMock(side_effect=lambda *_: stop.set())
    monkeypatch.setattr(displays, "worker_wakes", wakes)
    monkeypatch.setattr(displays, "rest", backoff)
    monkeypatch.setattr(displays, "wait_for_change", wait)

    await displays.credential_display_deadlines(factory, stop)

    backoff.assert_awaited_once_with(stop, displays.FIRST_BACKOFF_SECONDS)
    failed_session.commit.assert_not_awaited()
    recovered_session.commit.assert_awaited_once()
    assert credential.display_health is CredentialHealth.EXPIRING_SOON
    assert credential.display_next_at == EXPIRY
    assert wait.await_count == 1
    assert wait.await_args.args[2] == 86400.0


@pytest.mark.parametrize(
    ("provider", "kind", "previous", "expected"),
    [
        (
            CredentialProvider.OPENAI,
            CredentialKind.API_KEY,
            CredentialHealth.UNSUPPORTED,
            CredentialHealth.UNKNOWN,
        ),
        (
            CredentialProvider.GOOGLE,
            CredentialKind.OAUTH_SUBSCRIPTION,
            CredentialHealth.UNKNOWN,
            CredentialHealth.UNSUPPORTED,
        ),
    ],
)
@pytest.mark.anyio
async def test_worker_start_repairs_health_after_support_registry_changes(
    monkeypatch: pytest.MonkeyPatch,
    provider: CredentialProvider,
    kind: CredentialKind,
    previous: CredentialHealth,
    expected: CredentialHealth,
) -> None:
    """Repair support changes once at startup before returning to due rows."""
    credential = dated_key()
    credential.provider, credential.kind = provider, kind
    credential.expires_at = None
    credential.display_health = previous
    credential.display_unusable_reason = (
        "missing verified mapping" if previous == "unsupported" else None
    )
    credential.display_next_at = None

    async def matching_ids(statement):
        """Evaluate which stored answers the real startup query selects."""
        matches = _EvaluatorCompiler(UserCredential).process(statement.whereclause)
        return [credential.credential_id] if matches(credential) else []

    async def row_or_deadline(statement):
        """Recheck the predicate when the worker locks the row."""
        if "FOR UPDATE" not in str(statement):
            return None
        matches = _EvaluatorCompiler(UserCredential).process(statement.whereclause)
        return credential if matches(credential) else None

    session = AsyncMock()
    session.__aenter__.return_value = session
    session.execute.return_value = Mock(scalar_one=Mock(return_value=WARNING))
    session.scalars.side_effect = matching_ids
    session.scalar.side_effect = row_or_deadline
    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(displays, "worker_wakes", wakes)
    stop = asyncio.Event()
    waits = 0

    async def wait(changed: asyncio.Event, _stop: asyncio.Event, delay: float | None):
        """Send one committed notice and then stop the deadline-free worker."""
        nonlocal waits
        assert delay is None
        waits += 1
        if waits == 1:
            wakes.receive(None, 0, "ge_live_changes", "queue:credential-display")
            assert changed.is_set()
        else:
            stop.set()

    monkeypatch.setattr(displays, "wait_for_change", wait)

    await displays.credential_display_deadlines(Mock(return_value=session), stop)

    assert credential.display_health == expected
    assert (credential.display_unusable_reason is not None) == (
        expected == "unsupported"
    )
    assert credential.display_next_at is None
    session.commit.assert_awaited_once()


@pytest.mark.parametrize("refresh_before", [False, True])
@pytest.mark.parametrize("refresh_after", [False, True])
@pytest.mark.parametrize("expired", [False, True])
@pytest.mark.anyio
async def test_start_reconciles_refresh_registry_health_and_deadlines(
    monkeypatch: pytest.MonkeyPatch,
    refresh_before: bool,
    refresh_after: bool,
    expired: bool,
) -> None:
    """Repair refresh changes once, including future expiry scheduling."""
    pair = (CredentialProvider.OPENAI, CredentialKind.OAUTH_SUBSCRIPTION)
    refresh_row = oauth_refresh.SUBSCRIPTION_REFRESH[pair]
    monkeypatch.setattr(
        oauth_refresh,
        "SUBSCRIPTION_REFRESH",
        {pair: refresh_row} if refresh_before else {},
    )
    credential = dated_key()
    credential.kind = pair[1]
    now = EXPIRY + timedelta(seconds=1) if expired else WARNING
    displays.store_credential_display(credential, now=now)
    monkeypatch.setattr(
        oauth_refresh,
        "SUBSCRIPTION_REFRESH",
        {pair: refresh_row} if refresh_after else {},
    )
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.execute.return_value = Mock(scalar_one=Mock(return_value=now))

    async def matching_ids(statement):
        """Evaluate the real selection predicate against the detached row."""
        matches = _EvaluatorCompiler(UserCredential).process(statement.whereclause)
        return [credential.credential_id] if matches(credential) else []

    async def row_or_deadline(statement):
        """Recheck the real lock predicate or return the stored deadline wait."""
        if "FOR UPDATE" in str(statement):
            matches = _EvaluatorCompiler(UserCredential).process(statement.whereclause)
            return credential if matches(credential) else None
        deadline = credential.display_next_at
        return None if deadline is None else (deadline - now).total_seconds()

    session.scalars.side_effect = matching_ids
    session.scalar.side_effect = row_or_deadline
    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(displays, "worker_wakes", wakes)
    stop = asyncio.Event()
    scheduled = []

    async def wait(changed: asyncio.Event, _stop: asyncio.Event, delay: float | None):
        """Wake once without changing state, then end the worker."""
        scheduled.append(delay)
        if len(scheduled) == 1:
            wakes.receive(None, 0, "ge_live_changes", "queue:credential-display")
        else:
            stop.set()

    monkeypatch.setattr(displays, "wait_for_change", wait)

    await displays.credential_display_deadlines(Mock(return_value=session), stop)

    assert credential.display_health == (
        "expired" if expired and not refresh_after else "expiring_soon"
    )
    assert (credential.display_unusable_reason is not None) == (
        expired and not refresh_after
    )
    expected_deadline = None if expired or refresh_after else EXPIRY
    assert credential.display_next_at == expected_deadline
    expected_delay = None if expected_deadline is None else 86400.0
    assert scheduled == [expected_delay, expected_delay]
    assert session.commit.await_count == int(refresh_before != refresh_after)
    assert session.__aenter__.await_count == 2
