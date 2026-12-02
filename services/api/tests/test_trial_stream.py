from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from ge_core.ports.identity import Principal, Role

CONTRIBUTOR = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
REVIEWER = Principal(user_id="dev-reviewer", role=Role.CONTRIBUTOR)


@pytest.fixture
async def client(api_app, session):
    """Shadows `ge_api.testing.client`: also wires `app.state.sessionmaker`
    to the fixture `session` (166), since a second, uncommitted connection
    can never see this test's writes -- only the shared session can."""
    import httpx

    class _SameSessionScope:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *exc) -> None:
            return None

    api_app.state.sessionmaker = lambda: _SameSessionScope()

    transport = httpx.ASGITransport(app=api_app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http_client:
        yield http_client


_GOOSE_FIXTURE = (
    Path(__file__).parents[3]
    / "packages"
    / "ge-core"
    / "tests"
    / "fixtures"
    / "goose-1.49-stream.jsonl"
)


async def test_a_watch_error_at_close_does_not_replace_a_held_cancel() -> None:
    """1794: a watch that fails as it stops must not replace the cancel the closing
    stream held back from it."""
    from ge_api.routers.trials import _close_watch

    stop = asyncio.Event()

    async def failing_watch():
        """A watch that fails a few loop passes after it is stopped."""
        await stop.wait()
        for _ in range(3):
            await asyncio.sleep(0)
        raise OSError("watched folder vanished")
        yield set()

    watcher = failing_watch()
    next_change = asyncio.create_task(anext(watcher))
    closing = asyncio.create_task(_close_watch(watcher, next_change, stop))
    await asyncio.sleep(0)  # the close is now waiting for the watch to end
    closing.cancel()
    done, _ = await asyncio.wait({closing}, timeout=10)

    assert done, "the close never ended"
    assert closing.cancelled(), f"the held cancel was lost to {closing.exception()!r}"


async def test_every_cancel_while_a_watch_closes_is_held_until_it_ends() -> None:
    """1794: a closing response cancels the stream again on each loop pass; no later
    cancel may abandon the watch before it ends, and the close then raises one."""
    from ge_api.routers.trials import _close_watch

    stop = asyncio.Event()
    ended = asyncio.Event()

    async def slow_watch():
        """A watch that ends a few loop passes after it is stopped."""
        await stop.wait()
        for _ in range(5):
            await asyncio.sleep(0)
        ended.set()
        return
        yield set()

    watcher = slow_watch()
    next_change = asyncio.create_task(anext(watcher))
    closing = asyncio.create_task(_close_watch(watcher, next_change, stop))
    await asyncio.sleep(0)  # the close is now waiting for the watch to end
    for _ in range(3):
        closing.cancel()
        await asyncio.sleep(0)
    done, _ = await asyncio.wait({closing}, timeout=10)

    assert done, "the close never ended"
    assert ended.is_set(), "a later cancel abandoned the watch before it ended"
    assert closing.cancelled()
