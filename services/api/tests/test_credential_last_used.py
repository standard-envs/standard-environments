"""A credential's last-used time is written once per window, in SQL, so launches that
share the credential do not queue on its row, yet a revoke in flight holds them."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_credentials import (
    FAKE_ANTHROPIC_KEY,
    FAKE_ANTHROPIC_KEY_2,
    FAKE_HF_TOKEN,
    SALT,
)

from ge_api.db.tables import User, UserCredential
from ge_api.services.credentials import (
    CredentialUnusable,
    claim_credential_use,
    record_credential_use,
    register_credential,
    replace_credential_secret,
    resolve_for_run,
    resolve_gateway_api_key,
    resolve_task_secrets,
    revoke_credential,
)
from ge_api.services.last_used import LAST_USED_WINDOW
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.user import Role

OWNER = "user-last-used"
ANTHROPIC = (CredentialProvider.ANTHROPIC, FAKE_ANTHROPIC_KEY)
HUGGINGFACE = (CredentialProvider.HUGGINGFACE, FAKE_HF_TOKEN)

Use = Callable[[AsyncSession, LocalFileSecretStore, UUID], Awaitable[object]]


async def _record(session, store, credential_id) -> None:  # noqa: ANN001
    """Stamp through the worker's launch path."""
    await claim_credential_use(session, credential_id)


async def _launch(session, store, credential_id) -> object:  # noqa: ANN001
    """Stamp through a run's credential resolution."""
    return await resolve_for_run(
        session, store, credential_id=credential_id, user_id=OWNER
    )


async def _gateway(session, store, credential_id) -> object:  # noqa: ANN001
    """Stamp through a gateway key's resolution."""
    return await resolve_gateway_api_key(
        session, store, credential_id=credential_id, user_id=OWNER
    )


async def _task_secrets(session, store, credential_id) -> object:  # noqa: ANN001
    """Stamp through a task's saved-secret resolution."""
    return await resolve_task_secrets(session, store, user_id=OWNER, names=["HF_TOKEN"])


SITES: dict[str, tuple[tuple[CredentialProvider, str], Use]] = {
    "worker-launch": (ANTHROPIC, _record),
    "run-launch": (ANTHROPIC, _launch),
    "gateway-key": (ANTHROPIC, _gateway),
    "task-secrets": (HUGGINGFACE, _task_secrets),
}


@pytest.fixture
def store(tmp_path) -> LocalFileSecretStore:
    """A secret store in the test's temp directory."""
    return LocalFileSecretStore(tmp_path / "secrets")


async def _credential(session, store, provider_and_secret) -> UUID:  # noqa: ANN001
    """An API-key credential of OWNER's, its last-used time unset."""
    provider, secret = provider_and_secret
    if await session.get(User, OWNER) is None:
        session.add(User(user_id=OWNER, role=Role.CONTRIBUTOR, display_name="Owner"))
        await session.flush()
    row = await register_credential(
        session,
        store,
        user_id=OWNER,
        provider=provider,
        kind=CredentialKind.API_KEY,
        label="key",
        secret=secret,
        salt=SALT,
    )
    return row.credential_id


async def _set_last_used(session, credential_id, at) -> None:  # noqa: ANN001
    """Write the stored last-used time directly, as an earlier launch left it."""
    await session.execute(
        sa.update(UserCredential)
        .where(UserCredential.credential_id == credential_id)
        .values(last_used_at=at)
    )
    await session.flush()
    row = await session.get(UserCredential, credential_id)
    assert row is not None
    await session.refresh(row)


@pytest.mark.parametrize("stored", ["missing", "past the window", "within it"])
@pytest.mark.parametrize("site", SITES)
async def test_a_use_stamps_only_when_the_stored_time_is_missing_or_past_the_window(
    session, store, site, stored
) -> None:
    """Every launch path advances a missing or old last-used time, and leaves a recent
    one alone, so the write happens once per window."""
    provider_and_secret, use = SITES[site]
    credential_id = await _credential(session, store, provider_and_secret)
    before = {
        "missing": None,
        "past the window": datetime.now(UTC) - LAST_USED_WINDOW - timedelta(minutes=1),
        "within it": datetime.now(UTC) - LAST_USED_WINDOW / 2,
    }[stored]
    await _set_last_used(session, credential_id, before)

    await use(session, store, credential_id)

    row = await session.get(UserCredential, credential_id)
    assert row is not None
    await session.refresh(row)
    if stored == "within it":
        assert row.last_used_at == before
    else:
        assert row.last_used_at is not None
        assert before is None or row.last_used_at > before
        assert datetime.now(UTC) - row.last_used_at < timedelta(minutes=1)


@pytest.mark.parametrize("site", ["run-launch", "gateway-key", "task-secrets"])
async def test_a_launch_that_stamps_leaves_the_loaded_row_current(
    session, store, site
) -> None:
    """The row a launch loaded shows the new time without a refresh, and is not left
    pending a second write."""
    provider_and_secret, use = SITES[site]
    credential_id = await _credential(session, store, provider_and_secret)
    row = await session.get(UserCredential, credential_id)
    assert row is not None and row.last_used_at is None

    await use(session, store, credential_id)

    assert row.last_used_at is not None
    assert datetime.now(UTC) - row.last_used_at < timedelta(minutes=1)
    assert not session.dirty


async def test_the_window_check_is_one_conditional_statement(session, store) -> None:
    """A stamp is a single UPDATE with the window in its WHERE, never a read first, so
    concurrent stamps cannot both pass a check and both write."""
    credential_id = await _credential(session, store, ANTHROPIC)
    await _set_last_used(session, credential_id, datetime.now(UTC))
    statements: list[str] = []

    def record(conn, cursor, statement, *rest) -> None:  # noqa: ANN001
        """Collect each statement sent to the database."""
        statements.append(statement)

    bind = session.sync_session.get_bind()
    event.listen(bind, "before_cursor_execute", record)
    try:
        await record_credential_use(session, credential_id)
    finally:
        event.remove(bind, "before_cursor_execute", record)

    assert len(statements) == 1
    assert statements[0].startswith("UPDATE user_credentials")
    assert "last_used_at IS NULL OR" in statements[0]
    assert "last_used_at <" in statements[0]


async def _committed_credential(factory, store, last_used_at) -> UUID:  # noqa: ANN001
    """A committed credential whose last-used time is *last_used_at*."""
    async with factory() as seed, seed.begin():
        credential_id = await _credential(seed, store, ANTHROPIC)
        await _set_last_used(seed, credential_id, last_used_at)
    return credential_id


@pytest.mark.parametrize("stamp", [record_credential_use, claim_credential_use])
async def test_a_recent_stamp_does_not_wait_on_the_credentials_row_lock(
    isolated_engine, store, stamp
) -> None:
    """A launch holding the credential's row does not queue another launch whose stamp
    is not due: the write is skipped in SQL, so it never asks for the lock."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    recent = datetime.now(UTC) - LAST_USED_WINDOW / 2
    credential_id = await _committed_credential(factory, store, recent)

    async with factory() as holder, holder.begin():
        await holder.execute(
            sa.select(UserCredential)
            .where(UserCredential.credential_id == credential_id)
            .with_for_update()
        )
        async with factory() as other, other.begin():
            await other.execute(sa.text("SET LOCAL lock_timeout = '300ms'"))
            await stamp(other, credential_id)

    async with factory() as check:
        stored = await check.scalar(
            sa.select(UserCredential.last_used_at).where(
                UserCredential.credential_id == credential_id
            )
        )
    assert stored == recent


async def test_a_launch_waits_for_a_revoke_in_flight_then_is_refused(
    isolated_engine, store
) -> None:
    """A launch that reads the vault after its stamp waits for a revoke to commit even
    when its stamp is not due, then refuses, so it never reads a key mid-revoke."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    recent = datetime.now(UTC) - LAST_USED_WINDOW / 2
    credential_id = await _committed_credential(factory, store, recent)

    async def launch() -> None:
        """Claim the credential's use from a second session."""
        async with factory() as other, other.begin():
            await claim_credential_use(other, credential_id)

    async with factory() as revoker, revoker.begin():
        await revoke_credential(
            revoker, store, credential_id=credential_id, user_id=OWNER
        )
        launching = asyncio.create_task(launch())
        finished, _ = await asyncio.wait({launching}, timeout=0.3)
        assert not finished

    with pytest.raises(CredentialUnusable):
        await launching


async def test_a_claim_returns_the_ref_an_edit_replaced_while_it_waited(
    isolated_engine, store
) -> None:
    """A claim that waited for an edit in flight returns the edit's ref, not the one it
    would have read before waiting, so the launch reads the blob that still exists."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    credential_id = await _committed_credential(
        factory, store, datetime.now(UTC) - LAST_USED_WINDOW / 2
    )
    async with factory() as before:
        old_ref = await before.scalar(
            sa.select(UserCredential.secret_ref).where(
                UserCredential.credential_id == credential_id
            )
        )

    async def claim() -> str:
        """Claim the credential's use from a second session."""
        async with factory() as other, other.begin():
            return await claim_credential_use(other, credential_id)

    async with factory() as editor, editor.begin():
        await replace_credential_secret(
            editor,
            store,
            credential_id=credential_id,
            user_id=OWNER,
            secret=FAKE_ANTHROPIC_KEY_2,
            salt=SALT,
        )
        claiming = asyncio.create_task(claim())
        await asyncio.wait({claiming}, timeout=0.3)
    returned = await claiming

    async with factory() as check:
        current = await check.scalar(
            sa.select(UserCredential.secret_ref).where(
                UserCredential.credential_id == credential_id
            )
        )
    assert returned == current and returned != old_ref


@pytest.mark.parametrize("state", ["revoked", "expired", "gone"])
async def test_a_claim_refuses_a_credential_the_launch_could_not_use_and_stamps_nothing(
    isolated_engine, store, state
) -> None:
    """The claim applies the launch's own health gate after any wait, so an expired or
    vanished credential is refused as a revoked one is, and its use is not stamped."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    before = datetime.now(UTC) - LAST_USED_WINDOW - timedelta(minutes=1)
    credential_id = await _committed_credential(factory, store, before)
    async with factory() as session, session.begin():
        if state == "expired":
            await session.execute(
                sa.update(UserCredential)
                .where(UserCredential.credential_id == credential_id)
                .values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
            )
        elif state == "revoked":
            await revoke_credential(
                session, store, credential_id=credential_id, user_id=OWNER
            )
        else:
            await session.execute(
                sa.delete(UserCredential).where(
                    UserCredential.credential_id == credential_id
                )
            )

    async with factory() as other, other.begin():
        with pytest.raises(CredentialUnusable):
            await claim_credential_use(other, credential_id)

    async with factory() as check:
        stored = await check.scalar(
            sa.select(UserCredential.last_used_at).where(
                UserCredential.credential_id == credential_id
            )
        )
    assert stored == (None if state == "gone" else before)


async def test_two_launches_do_not_wait_for_each_other(isolated_engine, store) -> None:
    """Launches share the credential's admission scope, so one in flight never queues
    another; only a revoke, an edit or a submission does."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    credential_id = await _committed_credential(
        factory, store, datetime.now(UTC) - LAST_USED_WINDOW / 2
    )

    async with factory() as first, first.begin():
        await claim_credential_use(first, credential_id)
        async with factory() as second, second.begin():
            await second.execute(sa.text("SET LOCAL lock_timeout = '300ms'"))
            await claim_credential_use(second, credential_id)


async def test_a_stamp_that_waited_for_the_lock_does_not_write_over_the_holders(
    isolated_engine, store
) -> None:
    """A due stamp queued behind a launch that stamps first rechecks after the wait and
    writes nothing, so one launch per window writes."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    old = datetime.now(UTC) - LAST_USED_WINDOW - timedelta(minutes=1)
    credential_id = await _committed_credential(factory, store, old)
    holders = datetime.now(UTC) - timedelta(seconds=30)

    async def queued() -> None:
        """Stamp the credential's use from a second session."""
        async with factory() as other, other.begin():
            await record_credential_use(other, credential_id)

    async with factory() as holder, holder.begin():
        await holder.execute(
            sa.update(UserCredential)
            .where(UserCredential.credential_id == credential_id)
            .values(last_used_at=holders)
        )
        waiting = asyncio.create_task(queued())
        # Time for the stamp to queue on the row; the assertion below holds either way.
        await asyncio.sleep(0.3)
    await waiting

    async with factory() as check:
        stored = await check.scalar(
            sa.select(UserCredential.last_used_at).where(
                UserCredential.credential_id == credential_id
            )
        )
    assert stored == holders
