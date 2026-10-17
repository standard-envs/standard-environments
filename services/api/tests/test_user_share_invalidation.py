"""User-scoped share invalidation owns its transaction and replica boundaries."""

import asyncio
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.services import task_share_invalidation as invalidation
from ge_api.services.trial_stream_auth_cache import TrialStreamAuthorizationCache


@pytest.mark.parametrize("commit", [False, True])
async def test_user_invalidation_clears_local_and_committed_replica_grants(
    isolated_engine, monkeypatch, commit
):
    """Invalidate locally at transaction boundaries and notify replicas on commit."""
    local = TrialStreamAuthorizationCache(ttl_seconds=60)
    remote = TrialStreamAuthorizationCache(ttl_seconds=60)
    monkeypatch.setattr(
        invalidation, "trial_stream_authorization_cache", local, raising=False
    )
    keys = [("recipient", uuid4()), ("recipient", uuid4()), ("other", uuid4())]

    async def allow():
        """Model a previously authorized stream."""
        return True

    async def deny():
        """Model authorization after the database grant changed."""
        return False

    for cache in (local, remote):
        for key in keys:
            assert await cache.authorize(key, allow)
    received = asyncio.Event()
    original_invalidate_user = remote.invalidate_user

    def receive_user(user_id):
        """Record actual PostgreSQL listener delivery and invalidate its replica."""
        original_invalidate_user(user_id)
        received.set()

    monkeypatch.setattr(remote, "invalidate_user", receive_user)
    listener = invalidation.TaskShareAuthorizationListener(
        isolated_engine.url.render_as_string(hide_password=False), remote
    )
    await listener.start()
    assert listener._connection is not None
    try:
        factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
        async with factory() as session:
            await invalidation.invalidate_user_share_authorization(session, "recipient")
            for key in keys[:2]:
                assert not await local.authorize(key, deny)
                assert await remote.authorize(key, deny)
            assert await local.authorize(keys[2], deny)
            assert not received.is_set()
            # Repopulate a stale local grant during the open transaction.
            local.invalidate_user("recipient")
            for key in keys[:2]:
                assert await local.authorize(key, allow)
            if commit:
                await session.commit()
            else:
                await session.rollback()
            for key in keys[:2]:
                assert not await local.authorize(key, deny)
            assert await local.authorize(keys[2], deny)
            if commit:
                await asyncio.wait_for(received.wait(), timeout=1)
            else:
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(received.wait(), timeout=0.1)
            for key in keys[:2]:
                assert await remote.authorize(key, deny) is (not commit)
            assert await remote.authorize(keys[2], deny)
            # A later unrelated transaction must not repeat the invalidation.
            local.invalidate_user("recipient")
            assert await local.authorize(keys[0], allow)
            await session.commit()
            assert await local.authorize(keys[0], deny)
    finally:
        await listener.close()
