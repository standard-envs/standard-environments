"""Synthetic event transport and PostgreSQL proof for identity lifecycle controls."""

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from workos_webhook_support import EventsApi, deleted_event

from ge_api.db.schema_revision import alembic_head
from ge_api.db.tables.identity import (
    Identity,
    IdentityDeletion,
    IdentityEventCursor,
    User,
)
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.identity_lifecycle import (
    DeletionEvent,
    IdentityLifecycle,
    OwnerMapping,
    WorkOSDeletionFeed,
)
from ge_core.ports.identity import Role

PROVIDER = "oidc:https://api.workos.com/:client_test"


def event(subject="user_alice", event_id="event_a"):
    return {
        "id": event_id,
        "event": "user.deleted",
        "created_at": "2026-09-05T00:00:00Z",
        "data": {"id": subject, "email": "never-store@example.com"},
    }


async def test_authenticated_feed_is_fixed_bounded_and_validated():
    def handle(request):
        assert str(request.url).startswith("https://api.workos.com/events?")
        assert request.headers["authorization"] == "Bearer synthetic"
        assert dict(request.url.params) == {
            "events": "user.deleted",
            "limit": "100",
            "order": "asc",
            "after": "event_old",
        }
        return httpx.Response(200, json={"data": [event()]})

    feed = WorkOSDeletionFeed("synthetic", transport=httpx.MockTransport(handle))
    rows = await feed.fetch("event_old")
    assert rows[0].data.id == "user_alice"
    assert "email" not in rows[0].model_dump_json()


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(302, headers={"location": "https://attacker.invalid"}),
        httpx.Response(503),
        httpx.Response(200, content=b"x" * 1_000_001),
        httpx.Response(200, json={"data": [event()] * 101}),
        httpx.Response(200, json={"data": [{**event(), "event": "user.created"}]}),
        httpx.Response(
            200, json={"data": [{**event(), "created_at": "2026-09-05T00:00:00"}]}
        ),
    ],
)
async def test_untrusted_or_incomplete_feed_fails_closed(response):
    feed = WorkOSDeletionFeed(
        "synthetic", transport=httpx.MockTransport(lambda _: response)
    )
    with pytest.raises((httpx.HTTPError, ValueError)):
        await feed.fetch(None)


async def test_deletion_before_first_login_and_duplicate_delivery(isolated_engine):
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    lifecycle = IdentityLifecycle(sessions, PROVIDER)
    fetch = AsyncMock(return_value=[DeletionEvent.model_validate(event())])
    assert await lifecycle.reconcile(fetch) == 1
    assert await lifecycle.reconcile(fetch) == 1
    assert fetch.call_args_list[0].args == (None,)
    assert fetch.call_args_list[1].args == ("event_a",)
    repository = DatabasePrincipalRepository(sessions)
    assert await repository.resolve(PROVIDER, "user_alice") is None
    assert await repository.resolve(PROVIDER + "different", "user_alice") is not None
    async with sessions() as session:
        assert (
            await session.scalar(
                sa.select(sa.func.count()).select_from(IdentityDeletion)
            )
            == 1
        )
        assert (await session.get(IdentityEventCursor, PROVIDER)).event_id == "event_a"


async def test_deletion_denies_worker_lookup_without_mutating_local_permissions(
    isolated_engine,
):
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    repository = DatabasePrincipalRepository(sessions)
    alice = await repository.resolve(PROVIDER, "user_alice")
    async with sessions() as session, session.begin():
        user = await session.get(User, alice.user_id)
        user.is_active = False
        user.role = Role.ADMIN
    lifecycle = IdentityLifecycle(sessions, PROVIDER)
    await lifecycle.reconcile(
        AsyncMock(return_value=[DeletionEvent.model_validate(event())])
    )
    assert await repository.resolve(PROVIDER, "user_alice") is None
    assert await repository.principal_for(alice.user_id) is None
    async with sessions() as session, session.begin():
        user = await session.get(User, alice.user_id)
        assert not user.is_active and user.role is Role.ADMIN
        user.is_active = True
    assert await repository.principal_for(alice.user_id) is None


async def test_feed_failure_does_not_advance_cursor_and_empty_poll_is_recorded(
    isolated_engine,
):
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    lifecycle = IdentityLifecycle(sessions, PROVIDER)
    await lifecycle.reconcile(AsyncMock(return_value=[]))
    async with sessions() as session:
        cursor = await session.get(IdentityEventCursor, PROVIDER)
        assert cursor.event_id is None
        checked = cursor.checked_at
    with pytest.raises(RuntimeError):
        await lifecycle.reconcile(
            AsyncMock(side_effect=RuntimeError("network failure"))
        )
    async with sessions() as session:
        cursor = await session.get(IdentityEventCursor, PROVIDER)
        assert cursor.event_id is None and cursor.checked_at == checked


async def test_concurrent_consumers_serialize_cursor_progress(isolated_engine):
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    lifecycle = IdentityLifecycle(sessions, PROVIDER)

    async def fetch(after):
        await asyncio.sleep(0.01)
        if after is None:
            return [DeletionEvent.model_validate(event())]
        assert after == "event_a"
        return []

    assert sorted(
        await asyncio.gather(lifecycle.reconcile(fetch), lifecycle.reconcile(fetch))
    ) == [0, 1]


async def test_drain_applies_every_page_in_order(isolated_engine):
    """250 events over three pages are all stored, each asked for after the last."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    events = EventsApi([deleted_event(number) for number in range(1, 251)])
    feed = WorkOSDeletionFeed("synthetic", transport=httpx.MockTransport(events))

    assert await IdentityLifecycle(sessions, PROVIDER).drain(feed.fetch) == 250

    assert [call.get("after") for call in events.calls] == [
        None,
        "event_0100",
        "event_0200",
    ]
    async with sessions() as session:
        count = await session.scalar(
            sa.select(sa.func.count()).select_from(IdentityDeletion)
        )
        cursor = await session.get(IdentityEventCursor, PROVIDER)
    assert count == 250 and cursor.event_id == "event_0250"


async def test_drain_stops_when_a_page_does_not_move_the_cursor(isolated_engine):
    """A feed ignoring `after` repeats its full page; drain reads it twice, stops."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    events = EventsApi(
        [deleted_event(number) for number in range(1, 101)], ignore_after=True
    )
    feed = WorkOSDeletionFeed("synthetic", transport=httpx.MockTransport(events))

    await asyncio.wait_for(
        IdentityLifecycle(sessions, PROVIDER).drain(feed.fetch), timeout=30
    )

    assert [call.get("after") for call in events.calls] == [None, "event_0100"]
    async with sessions() as session:
        count = await session.scalar(
            sa.select(sa.func.count()).select_from(IdentityDeletion)
        )
        cursor = await session.get(IdentityEventCursor, PROVIDER)
    assert count == 100 and cursor.event_id == "event_0100"


async def test_explicit_mapping_dry_run_apply_replay_and_local_suspension(
    isolated_engine,
):
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with sessions() as session, session.begin():
        session.add(User(user_id="dev-owner", role=Role.ADMIN, is_active=False))
    lifecycle = IdentityLifecycle(sessions, PROVIDER)
    rows = [OwnerMapping(subject="user_alice", user_id="dev-owner")]
    assert await lifecycle.map_owners(rows) == ["add"]
    async with sessions() as session:
        assert await session.get(Identity, (PROVIDER, "user_alice")) is None
    assert await lifecycle.map_owners(rows, apply=True) == ["add"]
    assert await lifecycle.map_owners(rows, apply=True) == ["existing"]
    assert (
        await DatabasePrincipalRepository(sessions).resolve(PROVIDER, "user_alice")
        is None
    )


async def test_mapping_conflict_rolls_back_whole_batch(isolated_engine):
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with sessions() as session, session.begin():
        session.add_all(
            [
                User(user_id="owner-a", role=Role.CONTRIBUTOR),
                User(user_id="owner-b", role=Role.CONTRIBUTOR),
                User(user_id="owner-c", role=Role.CONTRIBUTOR),
            ]
        )
        await session.flush()
        session.add(Identity(provider=PROVIDER, subject="user_z", user_id="owner-c"))
    lifecycle = IdentityLifecycle(sessions, PROVIDER)
    with pytest.raises(ValueError, match="already belongs"):
        await lifecycle.map_owners(
            [
                OwnerMapping(subject="user_a", user_id="owner-b"),
                OwnerMapping(subject="user_z", user_id="owner-a"),
            ],
            apply=True,
        )
    async with sessions() as session:
        assert await session.get(Identity, (PROVIDER, "user_a")) is None


async def test_mapping_rejects_deleted_and_ambiguous_owners(isolated_engine):
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    lifecycle = IdentityLifecycle(sessions, PROVIDER)
    await lifecycle.reconcile(
        AsyncMock(return_value=[DeletionEvent.model_validate(event())])
    )
    with pytest.raises(ValueError, match="Deleted"):
        await lifecycle.map_owners(
            [OwnerMapping(subject="user_alice", user_id="owner")], apply=True
        )
    with pytest.raises(ValueError, match="Multiple subjects"):
        await lifecycle.map_owners(
            [
                OwnerMapping(subject="user_a", user_id="owner"),
                OwnerMapping(subject="user_b", user_id="owner"),
            ]
        )


async def test_concurrent_mappings_cannot_link_two_subjects_to_one_owner(
    isolated_engine,
):
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with sessions() as session, session.begin():
        session.add(User(user_id="owner", role=Role.CONTRIBUTOR))
    lifecycle = IdentityLifecycle(sessions, PROVIDER)
    results = await asyncio.gather(
        *(
            lifecycle.map_owners(
                [OwnerMapping(subject=subject, user_id="owner")], apply=True
            )
            for subject in ("user_a", "user_b")
        ),
        return_exceptions=True,
    )
    assert sum(isinstance(result, ValueError) for result in results) == 1
    async with sessions() as session:
        assert (
            await session.scalar(sa.select(sa.func.count()).select_from(Identity)) == 1
        )


async def test_mapping_first_login_race_never_reassigns_an_identity(isolated_engine):
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with sessions() as session, session.begin():
        session.add(User(user_id="owner", role=Role.CONTRIBUTOR))
    lifecycle = IdentityLifecycle(sessions, PROVIDER)
    repository = DatabasePrincipalRepository(sessions)
    mapped, principal = await asyncio.gather(
        lifecycle.map_owners(
            [OwnerMapping(subject="user_alice", user_id="owner")], apply=True
        ),
        repository.resolve(PROVIDER, "user_alice"),
        return_exceptions=True,
    )
    async with sessions() as session:
        identity = await session.get(Identity, (PROVIDER, "user_alice"))
        assert identity.user_id == principal.user_id
        if isinstance(mapped, ValueError):
            assert identity.user_id != "owner"
        else:
            assert identity.user_id == "owner"


@pytest.fixture
def tombstone_migration_database(database_url):
    """Keep a refused downgrade's committed DDL out of the shared schema."""
    from ge_api.testing import temporary_migrated_database

    with temporary_migrated_database(database_url, purpose="tombstone-refusal") as url:
        yield url


def test_migration_refuses_to_erase_deletion_tombstones(tombstone_migration_database):
    from argparse import Namespace

    from alembic import command
    from alembic.config import Config

    from ge_api.testing import API_ROOT

    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    config.cmd_opts = Namespace(x=[f"url={tombstone_migration_database}"])
    sync_url = tombstone_migration_database.replace("+asyncpg", "+psycopg")
    config.set_main_option("sqlalchemy.url", sync_url)
    engine = sa.create_engine(sync_url)
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO identity_deletions "
                    "(provider, subject, event_id, deleted_at) "
                    "VALUES ('migration-proof', 'user_proof', 'event_proof', now())"
                )
            )
        with pytest.raises(sa.exc.DBAPIError, match="deletion tombstones exist"):
            command.downgrade(config, "164a1b2c3d4e")
        with engine.connect() as connection:
            assert (
                connection.scalar(sa.text("SELECT version_num FROM alembic_version"))
                == alembic_head()
            )
            assert (
                connection.scalar(
                    sa.text(
                        "SELECT count(*) FROM identity_deletions "
                        "WHERE provider='migration-proof'"
                    )
                )
                == 1
            )
    finally:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "DELETE FROM identity_deletions WHERE provider='migration-proof'"
                )
            )
        engine.dispose()


async def assert_waiting_for_identity_lock(sessions, pending):
    async def wait_for_database_waiter():
        async with sessions() as probe:
            while True:
                assert not pending.done()
                waiting = await probe.scalar(
                    sa.text(
                        "SELECT EXISTS (SELECT 1 FROM pg_locks "
                        "WHERE locktype = 'advisory' AND NOT granted "
                        "AND database = (SELECT oid FROM pg_database "
                        "WHERE datname = current_database()))"
                    )
                )
                if waiting:
                    return
                await asyncio.sleep(0.01)

    await asyncio.wait_for(wait_for_database_waiter(), timeout=5)


@pytest.mark.parametrize("lookup", ["resolve", "principal_for"])
@pytest.mark.parametrize("linked", [False, True])
async def test_principal_reads_wait_for_inflight_deletion(
    isolated_engine, lookup, linked
):
    """Wait for deletion while taking linked locks in Python string order."""
    from ge_api.services.identity_lifecycle import identity_lock

    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    repository = DatabasePrincipalRepository(sessions)
    principal = await repository.resolve(PROVIDER, "user_alice")
    deleted_provider = PROVIDER + "linked" if linked else PROVIDER
    deleted_subject = "user_Z" if linked else "user_alice"
    earlier_provider = PROVIDER + "Z"
    if linked:
        async with sessions() as session, session.begin():
            session.add_all(
                Identity(provider=provider, subject=subject, user_id=principal.user_id)
                for provider, subject in (
                    (deleted_provider, "user_a"),
                    (deleted_provider, deleted_subject),
                    (earlier_provider, "user_alice"),
                )
            )
    async with asyncio.TaskGroup() as tasks:
        async with sessions.begin() as session:
            await identity_lock(session, f"{deleted_provider}\n{deleted_subject}")
            session.add(
                IdentityDeletion(
                    provider=deleted_provider,
                    subject=deleted_subject,
                    event_id="event_delete",
                    deleted_at=DeletionEvent.model_validate(event()).created_at,
                )
            )
            await session.flush()
            pending = tasks.create_task(
                repository.resolve(PROVIDER, "user_alice")
                if lookup == "resolve"
                else repository.principal_for(principal.user_id)
            )
            await assert_waiting_for_identity_lock(sessions, pending)
            if linked:
                async with sessions() as probe, probe.begin():
                    try_lock = sa.text(
                        "SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"
                    )
                    assert not await probe.scalar(
                        try_lock, {"key": f"{PROVIDER}\nuser_alice"}
                    )
                    assert not await probe.scalar(
                        try_lock, {"key": f"{earlier_provider}\nuser_alice"}
                    )
                    assert await probe.scalar(
                        try_lock, {"key": f"{deleted_provider}\nuser_a"}
                    )
        assert await asyncio.wait_for(pending, timeout=5) is None


@pytest.mark.parametrize("lookup", ["resolve", "principal_for"])
async def test_status_is_read_after_waiting_for_identity_lock(isolated_engine, lookup):
    """An account suspended during the advisory lock wait is refused."""
    from ge_api.services.identity_lifecycle import identity_lock

    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    repository = DatabasePrincipalRepository(sessions)
    principal = await repository.resolve(PROVIDER, "user_alice")
    async with sessions() as blocker:
        transaction = await blocker.begin()
        await identity_lock(blocker, f"{PROVIDER}\nuser_alice")
        pending = asyncio.create_task(
            repository.resolve(PROVIDER, "user_alice")
            if lookup == "resolve"
            else repository.principal_for(principal.user_id)
        )
        await assert_waiting_for_identity_lock(sessions, pending)
        async with sessions() as writer, writer.begin():
            await writer.execute(
                sa.update(User)
                .where(User.user_id == principal.user_id)
                .values(is_active=False)
            )
        await transaction.rollback()
        assert await asyncio.wait_for(pending, timeout=5) is None
