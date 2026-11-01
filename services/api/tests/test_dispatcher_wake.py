"""The dispatcher wake a transaction asks for fires on its outermost commit."""

import asyncio

from ge_api.db import session as db_session
from ge_api.db.session import wake_dispatcher_on_commit


async def test_a_wake_asked_in_a_released_savepoint_waits_for_the_outer_commit(
    session, monkeypatch
) -> None:
    """Releasing a savepoint is not a commit: a pass before it would miss the change."""
    wakes: list[bool] = []

    async def wake() -> None:
        """Record the dispatcher pass the commit asks for."""
        wakes.append(True)

    monkeypatch.setattr(db_session, "_waker", wake)
    await session.begin()
    async with session.begin_nested():
        wake_dispatcher_on_commit(session.sync_session)
    await asyncio.sleep(0)

    assert wakes == []
    await session.commit()
    await asyncio.sleep(0)
    assert wakes == [True]
