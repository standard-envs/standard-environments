"""Share invalidation callbacks belong only to sessions with pending changes."""

import sys
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import Mock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from ge_api.services import task_share_invalidation as invalidation
from ge_api.services.trial_stream_auth_cache import TrialStreamAuthorizationCache
from ge_api.testing import SuiteSession


@contextmanager
def _callback_sessions() -> Iterator[list[Session]]:
    """Observe real callback entries without replacing the registered listener."""
    sessions = []
    callback_code = invalidation._clear_user_share_authorization.__code__
    previous_profile = sys.getprofile()

    def record(frame, event, _argument):
        """Record just this listener's calls during real transaction dispatch."""
        if previous_profile is not None:
            previous_profile(frame, event, _argument)
        if event == "call" and frame.f_code is callback_code:
            sessions.append(frame.f_locals["session"])

    sys.setprofile(record)
    try:
        yield sessions
    finally:
        sys.setprofile(previous_profile)


@pytest.mark.parametrize("commit", [False, True], ids=["rollback", "commit"])
def test_unrelated_sessions_do_not_dispatch_share_invalidation(commit):
    """An ordinary session's transaction never enters the share callback."""
    with Session() as session:
        session.begin()
        with _callback_sessions() as callbacks:
            if commit:
                session.commit()
            else:
                session.rollback()
        assert callbacks == []


@pytest.mark.parametrize("scope", ["user", "all"])
@pytest.mark.parametrize("commit", [False, True], ids=["rollback", "commit"])
@pytest.mark.parametrize(
    "nested_commit", [False, True], ids=["nested-rollback", "nested-commit"]
)
@pytest.mark.parametrize(
    "wrapped", [False, True], ids=["async-session", "suite-session"]
)
async def test_share_invalidation_preserves_session_transaction_lifecycle(
    isolated_engine, monkeypatch, scope, commit, nested_commit, wrapped
):
    """Deduplicate session listeners and retain flags until each outer boundary."""
    cache = TrialStreamAuthorizationCache(ttl_seconds=60)
    effect_name = "invalidate_user" if scope == "user" else "invalidate"
    effect = Mock(wraps=getattr(cache, effect_name))
    monkeypatch.setattr(cache, effect_name, effect)
    monkeypatch.setattr(invalidation, "trial_stream_authorization_cache", cache)
    messages = []

    async def publish(_session, message):
        """Record notification payloads independently of replica delivery."""
        messages.append(message)

    monkeypatch.setattr(invalidation, "_publish_invalidation", publish)
    async with AsyncSession(isolated_engine) as session:
        request_session = SuiteSession(session) if wrapped else session

        async def invalidate():
            """Use the public invalidator against the actual request session."""
            if scope == "user":
                await invalidation.invalidate_user_share_authorization(
                    request_session, "recipient"
                )
            else:
                await invalidation.invalidate_all_share_authorization(request_session)

        pending_key = (
            invalidation._USER_SHARE_INVALIDATIONS
            if scope == "user"
            else invalidation._ALL_SHARE_INVALIDATION
        )
        await session.begin()
        nested = await session.begin_nested()
        await invalidate()
        await invalidate()
        assert effect.call_count == 2
        assert session.info[pending_key]
        for event in ("after_commit", "after_rollback"):
            assert sa.event.contains(
                session.sync_session,
                event,
                invalidation._clear_user_share_authorization,
            )

        with _callback_sessions() as callbacks:
            if nested_commit:
                await nested.commit()
            else:
                await nested.rollback()
        assert callbacks == [session.sync_session]
        assert effect.call_count == 2
        assert session.info[pending_key]

        with _callback_sessions() as callbacks:
            if commit:
                await session.commit()
            else:
                await session.rollback()
        assert callbacks == [session.sync_session]
        assert effect.call_count == 3
        assert pending_key not in session.info

        await session.begin()
        await session.commit()
        assert effect.call_count == 3
        await session.begin()
        await invalidate()
        assert effect.call_count == 4
        with _callback_sessions() as callbacks:
            await session.commit()
        assert callbacks == [session.sync_session]
        assert effect.call_count == 5
        assert pending_key not in session.info

    expected_message = {"scope": scope}
    if scope == "user":
        expected_message["user_id"] = "recipient"
    assert messages == [expected_message] * 3
