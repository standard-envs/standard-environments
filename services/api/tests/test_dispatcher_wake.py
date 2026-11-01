"""The dispatcher wake a transaction asks for fires on its outermost commit."""

import asyncio

import pytest

from ge_api.db import session as db_session
from ge_api.db.session import wake_dispatcher_on_commit


@pytest.fixture
def wakes(monkeypatch) -> list[bool]:
    """Each dispatcher pass the session's commits ask for."""
    passes: list[bool] = []

    async def wake() -> None:
        """Record the dispatcher pass the commit asks for."""
        passes.append(True)

    monkeypatch.setattr(db_session, "_waker", wake)
    return passes


async def test_a_wake_asked_in_a_released_savepoint_waits_for_the_outer_commit(
    session, wakes
) -> None:
    """Releasing a savepoint is not a commit: a pass before it would miss the change."""
    await session.begin()
    async with session.begin_nested():
        wake_dispatcher_on_commit(session.sync_session)
    await asyncio.sleep(0)

    assert wakes == []
    await session.commit()
    await asyncio.sleep(0)
    assert wakes == [True]


async def test_a_rolled_back_sibling_savepoint_keeps_the_outer_wake(
    session, wakes
) -> None:
    """A later savepoint that rolls back drops its own work, not an earlier ask."""
    await session.begin()
    async with session.begin_nested():
        wake_dispatcher_on_commit(session.sync_session)
    sibling = await session.begin_nested()
    await sibling.rollback()
    await session.commit()
    await asyncio.sleep(0)

    assert wakes == [True]
