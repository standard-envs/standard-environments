"""A write that leaves gateway work to clean asks for one cleanup pass once its
outermost transaction commits, and a lost ask is asked again by the process's start."""

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_credentials import FAKE_ANTHROPIC_KEY, _codex_auth_json, _codex_credential

from ge_api.db import background
from ge_api.db.tables import User, UserCredential
from ge_api.services import gateway_cleanup
from ge_api.services.credentials import (
    publish_rotated_sign_in,
    register_credential,
    replace_credential_secret,
    revoke_credential,
)
from ge_api.services.gateway_cleanup import (
    request_gateway_cleanup,
    set_gateway_cleanup_starter,
)
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.user import Role


@pytest.fixture
async def asks():
    """Count cleanup starts; naming a starter is what lets a commit ask at all."""
    started: list[int] = []

    async def start() -> None:
        """Record one start."""
        started.append(1)

    set_gateway_cleanup_starter(start)
    yield started
    set_gateway_cleanup_starter(None)


def _starter_down_for(tried: list[int], failures: int):
    """A cleanup starter that fails its first *failures* calls, recording every call."""

    async def start() -> None:
        """Record the call; fail while Temporal is still down."""
        tried.append(len(tried) + 1)
        if len(tried) <= failures:
            raise ConnectionError("temporal restarting")

    return start


async def test_a_commit_asks_once_however_many_writes_asked(isolated_engine, asks):
    """Two writes in one transaction ask once, and only after the commit."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as session:
        request_gateway_cleanup(session)
        request_gateway_cleanup(session)
        await asyncio.sleep(0)
        assert asks == []
        await session.commit()
    await background.drain_beside()
    assert asks == [1]


async def test_a_rolled_back_write_asks_for_nothing(isolated_engine, asks):
    """A transaction that rolls back left nothing to clean, so it asks for nothing."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as session:
        await session.execute(sa.text("SELECT 1"))
        request_gateway_cleanup(session)
        await session.rollback()
        await session.commit()
    await background.drain_beside()
    assert asks == []


async def test_a_released_savepoint_waits_for_the_outer_commit(isolated_engine, asks):
    """A savepoint's release is not a commit: the ask goes out with the outer one."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as session:
        async with session.begin_nested():
            request_gateway_cleanup(session)
        await background.drain_beside()
        assert asks == []
        await session.commit()
    await background.drain_beside()
    assert asks == [1]


@pytest.mark.parametrize("kind", ["gateway_cleanup", "score_drain", "analyze_rebuild"])
async def test_a_rolled_back_savepoint_keeps_the_outer_ask_standing(
    isolated_engine, kind: str
) -> None:
    """Rolling back a savepoint keeps an outer ask standing for the outer commit."""
    from ge_api.services.analyze_rebuild import request_rebuilds, set_rebuild_starter
    from ge_api.services.score_drain import request_score_drain, set_score_drain_starter

    started: list[object] = []

    async def start(*args: object) -> None:
        """Record one post-commit start."""
        started.append(args or 1)

    owner = uuid4()
    set_gateway_cleanup_starter(start if kind == "gateway_cleanup" else None)
    set_score_drain_starter(start if kind == "score_drain" else None)
    set_rebuild_starter(start if kind == "analyze_rebuild" else None)
    try:
        factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
        async with factory() as session:
            await session.execute(sa.text("SELECT 1"))
            if kind == "gateway_cleanup":
                request_gateway_cleanup(session)
            elif kind == "score_drain":
                request_score_drain(session)
            else:
                request_rebuilds(session, [("benchmark", owner)])
            savepoint = await session.begin_nested()
            await session.execute(sa.text("SELECT 1"))
            await savepoint.rollback()
            await background.drain_beside()
            assert started == []
            await session.commit()
        await background.drain_beside()
    finally:
        set_gateway_cleanup_starter(None)
        set_score_drain_starter(None)
        set_rebuild_starter(None)
    assert len(started) == 1


async def test_a_process_without_a_starter_asks_for_nothing(isolated_engine):
    """The API's tests and the CLI name no starter; their commits ask for nothing."""
    set_gateway_cleanup_starter(None)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as session:
        request_gateway_cleanup(session)
        await session.commit()
    await background.drain_beside()


async def test_a_failed_start_is_retried_until_it_succeeds(
    isolated_engine, monkeypatch
):
    """Temporal is down for a commit's ask; the process's one retry asks again after
    its wait, and the commit itself never fails."""
    tried: list[int] = []
    set_gateway_cleanup_starter(_starter_down_for(tried, 1))
    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 0.0)
    try:
        factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
        async with factory() as session:
            request_gateway_cleanup(session)
            await session.commit()
        await background.drain_beside()
        await background.drain_beside()
    finally:
        set_gateway_cleanup_starter(None)
    assert tried == [1, 2]


async def test_many_failed_starts_leave_one_retry_task(monkeypatch):
    """An outage fails every commit's start; the process waits on one retry, since one
    cleanup pass takes everything that waits."""
    tried: list[int] = []
    set_gateway_cleanup_starter(_starter_down_for(tried, 10_000))
    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 3600.0)
    try:
        for _ in range(50):
            gateway_cleanup.start_gateway_cleanup()
        for _ in range(3):
            await asyncio.sleep(0)
        loop = asyncio.get_running_loop()
        waiting = [task for task in background._running if task.get_loop() is loop]
        await background.stop_beside()
    finally:
        set_gateway_cleanup_starter(None)
    assert (len(tried), len(waiting)) == (50, 1)


async def test_a_process_starting_asks_once(monkeypatch):
    """A process that died after its commit lost the ask; the next process to start
    asks once, whatever the database holds."""
    tried: list[int] = []
    set_gateway_cleanup_starter(_starter_down_for(tried, 0))
    try:
        gateway_cleanup.ask_cleanup_beside()
        await background.drain_beside()
    finally:
        set_gateway_cleanup_starter(None)
    assert tried == [1]


@pytest.mark.parametrize("commit", [True, False])
@pytest.mark.parametrize("writer", ["revoke", "replace", "refresh"])
async def test_a_credential_write_asks_for_the_cleanup_once_it_commits(
    engine, tmp_path, asks, writer, commit
):
    """Revoking a login, replacing its key and rotating its sign-in each ask for one
    cleanup pass after they commit, and the same write rolled back asks for none."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    store = LocalFileSecretStore(tmp_path / "writer-ask")
    user_id = f"writer-ask-{uuid4()}"
    expiry = int(datetime.now(UTC).timestamp()) + 600
    async with factory() as setup:
        setup.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
        await setup.commit()
        if writer == "refresh":
            credential = await _codex_credential(
                setup, store, user_id=user_id, exp=expiry
            )
        else:
            credential = await register_credential(
                setup,
                store,
                user_id=user_id,
                provider=CredentialProvider.ANTHROPIC,
                kind=CredentialKind.API_KEY,
                secret=FAKE_ANTHROPIC_KEY,
                salt="writer-ask",
            )
        await setup.commit()
    await background.drain_beside()
    asks.clear()
    who = {"credential_id": credential.credential_id, "user_id": user_id}
    try:
        async with factory() as session:
            if writer == "revoke":
                await revoke_credential(session, store, **who)
            elif writer == "replace":
                await replace_credential_secret(
                    session,
                    store,
                    secret="sk-ant-api03-" + "Qm4Tz8p" * 8,
                    salt="writer-ask-2",
                    **who,
                )
            else:
                await publish_rotated_sign_in(
                    session,
                    store,
                    source_ref=credential.secret_ref,
                    blob=_codex_auth_json(exp=expiry + 3_600, refresh_token="rt-new"),
                    **who,
                )
            await (session.commit() if commit else session.rollback())
        await background.drain_beside()
        assert asks == ([1] if commit else [])
    finally:
        async with engine.begin() as connection:
            await connection.execute(
                sa.delete(UserCredential).where(UserCredential.user_id == user_id)
            )
            await connection.execute(sa.delete(User).where(User.user_id == user_id))
