"""Retained harness quotas are enforced before shared storage writes."""

from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from ge_api.services.harness_versions import ingest
from ge_api.settings import ApiSettings
from ge_core.harness_package import pack


def source(number: int) -> dict[str, bytes]:
    """Give every save distinct immutable bytes under one harness name."""
    return {
        "se.toml": b'[harness]\nname="quota"\n',
        "main.py": f"print({number})".encode(),
    }


async def test_default_version_limit_and_duplicate_retry(
    session, users, bundle_storage
):
    """The eleventh distinct save is refused while a duplicate remains readable."""
    storage = AsyncMock(wraps=bundle_storage)
    rows = [
        await ingest(session, storage, "dev-contributor", source(i)) for i in range(10)
    ]
    with pytest.raises(HTTPException) as refusal:
        await ingest(session, storage, "dev-contributor", source(10))
    assert refusal.value.status_code == 409
    assert "10" in refusal.value.detail
    assert storage.put_bytes.await_count == 10
    retry = await ingest(session, storage, "dev-contributor", source(0))
    assert retry.version_id == rows[0].version_id
    assert storage.put_bytes.await_count == 10
    other = await ingest(session, storage, "dev-reviewer", source(10))
    assert other.owner_id == "dev-reviewer"


async def test_byte_limit_and_existing_versions_are_preserved(
    session, users, bundle_storage
):
    """New saves count old retained bytes; lowering a limit never deletes data."""
    storage = AsyncMock(wraps=bundle_storage)
    first = await ingest(session, storage, "dev-contributor", source(0))
    settings = ApiSettings(harness_max_versions=10, harness_max_bytes=first.size_bytes)
    with pytest.raises(HTTPException) as refusal:
        await ingest(session, storage, "dev-contributor", source(1), settings=settings)
    assert refusal.value.status_code == 409
    assert storage.put_bytes.await_count == 1
    retry = await ingest(
        session, storage, "dev-contributor", source(0), settings=settings
    )
    assert retry.version_id == first.version_id


async def test_failed_write_reserves_quota_and_retry_reuses_it(
    session, users, bundle_storage
):
    """An ambiguous storage failure cannot buy unlimited unindexed CAS writes."""
    settings = ApiSettings(harness_max_versions=1)
    storage = AsyncMock(wraps=bundle_storage)

    async def stored_then_failed(data, **kwargs):
        """Model a completed remote write whose acknowledgment was lost."""
        await bundle_storage.put_bytes(data, **kwargs)
        raise OSError("lost acknowledgment")

    storage.put_bytes.side_effect = stored_then_failed
    with pytest.raises(OSError):
        await ingest(session, storage, "dev-contributor", source(0), settings=settings)
    with pytest.raises(HTTPException):
        await ingest(session, storage, "dev-contributor", source(1), settings=settings)
    assert storage.put_bytes.await_count == 1
    storage.put_bytes.side_effect = None
    row = await ingest(
        session, storage, "dev-contributor", source(0), settings=settings
    )
    assert row.size_bytes == len(pack(source(0)))
    assert storage.put_bytes.await_count == 2


async def test_concurrent_saves_share_durable_quota_without_holding_connection(
    engine, bundle_storage
):
    """Independent sessions cannot exceed one slot or hold a transaction over CAS."""
    import asyncio
    from uuid import uuid4

    import sqlalchemy as sa
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import HarnessVersion, User
    from ge_api.db.tables.harness_library import HarnessReservation

    owner = f"harness-quota-{uuid4()}"
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as setup:
        setup.add(User(user_id=owner, role="contributor"))
        await setup.commit()
    writes = []
    gate = asyncio.Event()

    async def save(number):
        """Race independent request transactions against one account's last slot."""
        async with factory() as request:
            storage = AsyncMock(wraps=bundle_storage)

            async def store(data, **kwargs):
                """Check connection release at the actual remote-write boundary."""
                assert not request.in_transaction()
                writes.append(number)
                return await bundle_storage.put_bytes(data, **kwargs)

            storage.put_bytes.side_effect = store
            await gate.wait()
            try:
                return await ingest(
                    request,
                    storage,
                    owner,
                    source(number),
                    settings=ApiSettings(harness_max_versions=1),
                )
            except HTTPException as exc:
                return exc.status_code

    tasks = [asyncio.create_task(save(i)) for i in range(8)]
    try:
        gate.set()
        results = await asyncio.wait_for(asyncio.gather(*tasks), 10)
        assert len(writes) == 1
        assert results.count(409) == 7
        async with factory() as fresh:
            assert (
                await fresh.scalar(
                    sa.select(sa.func.count())
                    .select_from(HarnessVersion)
                    .where(HarnessVersion.owner_id == owner)
                )
                == 1
            )
            assert (
                await fresh.scalar(
                    sa.select(sa.func.count())
                    .select_from(HarnessReservation)
                    .where(HarnessReservation.owner_id == owner)
                )
                == 0
            )
    finally:
        await asyncio.gather(*tasks, return_exceptions=True)
        async with factory() as cleanup:
            await cleanup.execute(
                sa.delete(HarnessReservation).where(
                    HarnessReservation.owner_id == owner
                )
            )
            await cleanup.execute(
                sa.delete(HarnessVersion).where(HarnessVersion.owner_id == owner)
            )
            await cleanup.execute(sa.delete(User).where(User.user_id == owner))
            await cleanup.commit()


async def test_upload_route_uses_configured_limit(
    api_app, client, users, bundle_storage
):
    """HTTP and CLI uploads return the configured refusal before a CAS write."""
    from ge_api.testing import as_user

    original = api_app.state.api_settings
    api_app.state.api_settings = original.model_copy(update={"harness_max_bytes": 1})
    try:
        response = await client.post(
            "/harnesses/versions",
            headers=as_user("dev-contributor"),
            content=pack(source(0)),
        )
        assert response.status_code == 409, response.text
        assert "1 bytes" in response.json()["detail"]
    finally:
        api_app.state.api_settings = original


async def test_cancelled_save_keeps_durable_charge_for_fresh_session(
    engine, bundle_storage
):
    """A disconnected request retains quota until an identical retry finishes."""
    import asyncio
    from uuid import uuid4

    import sqlalchemy as sa
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import HarnessVersion, User
    from ge_api.db.tables.harness_library import HarnessReservation

    owner = f"harness-cancel-{uuid4()}"
    factory = async_sessionmaker(engine, expire_on_commit=False)
    started, release = asyncio.Event(), asyncio.Event()
    settings = ApiSettings(harness_max_versions=1)

    async def save():
        """Keep the remote write active after the request is cancelled."""
        async with factory() as request:
            storage = AsyncMock(wraps=bundle_storage)

            async def store(data, **kwargs):
                """Complete the already-started immutable write before unwinding."""
                assert not request.in_transaction()
                started.set()
                await release.wait()
                return await bundle_storage.put_bytes(data, **kwargs)

            storage.put_bytes.side_effect = store
            await ingest(request, storage, owner, source(0), settings=settings)

    async with factory() as setup:
        setup.add(User(user_id=owner, role="contributor"))
        await setup.commit()
    task = asyncio.create_task(save())
    try:
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        async with factory() as fresh:
            assert (
                await fresh.scalar(
                    sa.select(sa.func.count())
                    .select_from(HarnessReservation)
                    .where(HarnessReservation.owner_id == owner)
                )
                == 1
            )
            with pytest.raises(HTTPException):
                await ingest(fresh, bundle_storage, owner, source(1), settings=settings)
            row = await ingest(
                fresh, bundle_storage, owner, source(0), settings=settings
            )
            assert row.owner_id == owner
            assert (
                await fresh.scalar(
                    sa.select(sa.func.count())
                    .select_from(HarnessReservation)
                    .where(HarnessReservation.owner_id == owner)
                )
                == 0
            )
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        async with factory() as cleanup:
            await cleanup.execute(
                sa.delete(HarnessReservation).where(
                    HarnessReservation.owner_id == owner
                )
            )
            await cleanup.execute(
                sa.delete(HarnessVersion).where(HarnessVersion.owner_id == owner)
            )
            await cleanup.execute(sa.delete(User).where(User.user_id == owner))
            await cleanup.commit()


def test_quota_downgrade_preserves_unfinished_storage_charges(database_url):
    """A rollback cannot silently erase quota for an archive already written."""
    from uuid import uuid4

    import sqlalchemy as sa
    from alembic import command
    from test_migrations import _alembic_config

    from ge_api.testing import temporary_migrated_database

    with temporary_migrated_database(
        database_url, purpose="harness-quota-downgrade"
    ) as url:
        config = _alembic_config(url)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with engine.begin() as conn:
                conn.execute(
                    sa.text(
                        "INSERT INTO users (user_id, role) "
                        "VALUES ('quota-owner', 'contributor')"
                    )
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO harness_reservations "
                        "(reservation_id, owner_id, name, digest, "
                        "provenance, size_bytes) "
                        "VALUES (:id, 'quota-owner', 'quota', :digest, 'upload', 100)"
                    ),
                    {"id": uuid4(), "digest": "sha256:" + "a" * 64},
                )
            with pytest.raises(
                RuntimeError, match="pending harness storage reservations"
            ):
                command.downgrade(config, "f36b7a91c204")
            with engine.begin() as conn:
                assert (
                    conn.scalar(sa.text("SELECT count(*) FROM harness_reservations"))
                    == 1
                )
                conn.execute(sa.text("DELETE FROM harness_reservations"))
            command.downgrade(config, "f36b7a91c204")
            command.upgrade(config, "head")
        finally:
            engine.dispose()
