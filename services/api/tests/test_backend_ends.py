"""Shutdown lets dropped-connection backend termination finish before disposal."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from ge_api.db import session


def _schedule_end(monkeypatch, end):
    """Schedule one backend end through the pool invalidation listener."""
    engine = Mock(dispose=AsyncMock())
    creator = Mock(close=AsyncMock())
    monkeypatch.setattr(session, "_engine", engine)
    monkeypatch.setattr(session, "_sessionmaker", None)
    monkeypatch.setattr(session, "_cloud_sql", creator)
    monkeypatch.setattr(session, "_ends", set())
    monkeypatch.setattr(session, "_end_backend", end)
    record = SimpleNamespace(info={session._BACKEND_KEY: (42, datetime.now(UTC))})
    session._end_dropped_backends(engine)(Mock(), record, None)
    (task,) = session._ends
    return engine, creator, task


async def test_our_end_is_dropped_before_the_backend_is_ended(monkeypatch):
    """The pool's close waits for an answer that an ended backend never sends, so the
    connection is already dropped when the listener returns."""
    monkeypatch.setattr(session, "_ends", set())
    monkeypatch.setattr(session, "_end_backend", AsyncMock())
    connection = Mock()
    backend = (42, datetime.now(UTC))
    session._end_dropped_backends(Mock())(
        connection, SimpleNamespace(info={session._BACKEND_KEY: backend}), None
    )
    connection.driver_connection.terminate.assert_called_once_with()
    session._end_backend.assert_not_awaited()
    await asyncio.gather(*session._ends)
    session._end_backend.assert_awaited_once()


async def test_disposal_waits_for_the_scheduled_backend_end(monkeypatch):
    """A dropped backend finishes while the engine and connector are still open."""
    order = []
    engine, creator, task = _schedule_end(
        monkeypatch, AsyncMock(side_effect=lambda *_: order.append("end"))
    )
    engine.dispose.side_effect = lambda: order.append("dispose")
    creator.close.side_effect = lambda: order.append("close")
    try:
        await session.dispose_engine()
        assert order == ["end", "dispose", "close"]
        assert task.done()
    finally:
        await task


async def test_cancelled_backend_end_wait_still_disposes_and_closes(monkeypatch):
    """Cancelling shutdown's wait still disposes the pool and closes its creator."""
    started = asyncio.Event()
    waiting = asyncio.Event()
    order = []

    async def end(*_):
        """Hold the cleanup while shutdown waits for it."""
        started.set()
        await waiting.wait()

    engine, creator, task = _schedule_end(monkeypatch, end)
    engine.dispose.side_effect = lambda: order.append("dispose")
    creator.close.side_effect = lambda: order.append("close")
    disposal = asyncio.create_task(session.dispose_engine())
    try:
        await started.wait()
        await asyncio.sleep(0)
        assert not disposal.done()
        disposal.cancel()
        with pytest.raises(asyncio.CancelledError):
            await disposal
        assert order == ["dispose", "close"]
    finally:
        for pending in (task, disposal):
            pending.cancel()
        await asyncio.gather(task, disposal, return_exceptions=True)


async def test_failed_backend_end_still_disposes_and_closes(monkeypatch):
    """A failed saved cleanup cannot skip engine and creator disposal."""
    engine, creator, task = _schedule_end(
        monkeypatch, AsyncMock(side_effect=RuntimeError("cleanup failed"))
    )
    try:
        await session.dispose_engine()
        assert task.done()
        engine.dispose.assert_awaited_once()
        creator.close.assert_awaited_once()
    finally:
        await asyncio.gather(task, return_exceptions=True)


@pytest.fixture
def foreign_end():
    """A pending task owned by a separate event loop, closed at teardown."""
    loop = asyncio.new_event_loop()
    task = loop.create_task(asyncio.sleep(0))
    try:
        yield task
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            loop.run_until_complete(task)
        loop.close()


async def test_disposal_only_waits_for_ends_on_its_loop(monkeypatch, foreign_end):
    """A task tracked by another loop must not break this engine's disposal."""
    engine, creator, task = _schedule_end(monkeypatch, AsyncMock())
    session._ends.add(foreign_end)
    try:
        await session.dispose_engine()
        assert task.done()
        assert not foreign_end.done()
        engine.dispose.assert_awaited_once()
        creator.close.assert_awaited_once()
    finally:
        await task
