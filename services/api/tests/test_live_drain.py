"""Retirement barriers on the live notification listener."""

import json

import pytest

from ge_api.services.live_changes import LIVE_CHANNEL, LiveWakes


def retirement(user: str, stream: str) -> str:
    """Build the notification sent by an authenticated replacement."""
    return "__live_retire__:" + json.dumps([user, stream])


@pytest.mark.asyncio
async def test_retirement_preserves_preceding_notices_and_refuses_another_account():
    """Only the owning account can stop delivery after an ordered marker."""
    wakes = LiveWakes()
    with wakes.subscribe(
        frozenset({"job:a", "job:b"}), user_id="alice", stream_id="old"
    ) as old:
        wakes.receive(None, 0, LIVE_CHANNEL, "job:a")
        wakes.receive(None, 0, LIVE_CHANNEL, retirement("bob", "old"))
        assert not old.retiring
        wakes.receive(None, 0, LIVE_CHANNEL, retirement("alice", "old"))
        wakes.receive(None, 0, LIVE_CHANNEL, "job:b")
        assert old.retiring
        assert old.take()[0] == ["job:a"]
        assert old.safe_to_end


@pytest.mark.asyncio
async def test_disconnect_makes_existing_and_new_streams_unsafe_until_reconnect():
    """A gap in LISTEN cannot produce an authoritative end frame."""
    wakes = LiveWakes()
    with wakes.subscribe(frozenset({"job:a"}), user_id="alice", stream_id="old") as old:
        wakes.disconnect()
        with wakes.subscribe(
            frozenset({"job:a"}), user_id="alice", stream_id="new"
        ) as new:
            wakes.resync()
            wakes.receive(None, 0, LIVE_CHANNEL, retirement("alice", "old"))
            wakes.receive(None, 0, LIVE_CHANNEL, retirement("alice", "new"))
            assert not old.safe_to_end
            assert not new.safe_to_end
            with wakes.subscribe(
                frozenset({"job:a"}), user_id="alice", stream_id="after"
            ) as after:
                assert after.safe_to_end


@pytest.mark.asyncio
async def test_unsafe_retiring_stream_continues_receiving_after_reconnect():
    """A gap removes the drain guarantee, not the old stream's event delivery."""
    wakes = LiveWakes()
    with wakes.subscribe(frozenset({"job:a"}), user_id="alice", stream_id="old") as old:
        wakes.receive(None, 0, LIVE_CHANNEL, retirement("alice", "old"))
        wakes.notify("job:a")
        assert old.take()[0] == []
        wakes.disconnect()
        wakes.resync()
        assert old.take()[1]
        wakes.notify("job:a")
        assert old.take()[0] == ["job:a"]


@pytest.mark.asyncio
async def test_unsafe_retiring_stream_sends_changes_after_resync(monkeypatch):
    """After a listener gap the old stream resyncs and continues sending changes."""
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.routers import live as router

    wakes = LiveWakes()
    monkeypatch.setattr(router, "live_wakes", wakes)
    monkeypatch.setattr(router, "BATCH_SECONDS", 0)
    subjects = frozenset({"docs"})
    monkeypatch.setattr(router, "readable_subjects", AsyncMock(return_value=subjects))
    monkeypatch.setattr(
        router, "refresh_privileged_subjects", AsyncMock(return_value=subjects)
    )

    @asynccontextmanager
    async def factory():
        """Supply an unused mock session."""
        yield SimpleNamespace()

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(sessionmaker=factory)),
        headers={},
        is_disconnected=AsyncMock(return_value=False),
    )
    response = await router.stream_changes(
        request, SimpleNamespace(user_id="alice"), s=["docs"], drain=True
    )
    frames = aiter(response.body_iterator)
    stream_id = (await anext(frames)).split("data: ")[1].strip()
    assert await anext(frames) == 'event: ready\ndata: ["docs"]\n\n'
    wakes.receive(None, 0, LIVE_CHANNEL, retirement("alice", stream_id))
    wakes.disconnect()
    wakes.resync()
    assert await asyncio.wait_for(anext(frames), 0.5) == "event: resync\ndata: {}\n\n"
    wakes.notify("docs")
    assert await asyncio.wait_for(anext(frames), 0.5) == 'data: ["docs"]\n\n'
    await frames.aclose()


@pytest.mark.asyncio
async def test_stream_drains_an_inflight_authorization_before_end(monkeypatch):
    """A notice awaiting authorization must precede the retirement end frame."""
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.routers import live as router

    wakes = LiveWakes()
    monkeypatch.setattr(router, "live_wakes", wakes)
    monkeypatch.setattr(router, "BATCH_SECONDS", 0)
    monkeypatch.setattr(
        router, "readable_subjects", AsyncMock(return_value=frozenset({"docs_drafts"}))
    )

    def privileged(subjects):
        """Treat this subject as requiring authorization."""
        return subjects

    monkeypatch.setattr(router, "privileged_subjects", privileged)
    verifying, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def refresh(_db, _principal, subjects, _resolve, _delivering):
        """Block the second authorization until the test releases it."""
        nonlocal calls
        calls += 1
        if calls == 2:
            verifying.set()
            await release.wait()
        return subjects

    monkeypatch.setattr(router, "refresh_privileged_subjects", refresh)

    @asynccontextmanager
    async def factory():
        """Supply an unused mock session."""
        yield SimpleNamespace()

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(sessionmaker=factory)),
        headers={},
        is_disconnected=AsyncMock(return_value=False),
    )
    response = await router.stream_changes(
        request, SimpleNamespace(user_id="alice"), s=["docs_drafts"], drain=True
    )
    frames = aiter(response.body_iterator)
    stream_id = (await anext(frames)).split("data: ")[1].strip()
    assert await anext(frames) == 'event: ready\ndata: ["docs_drafts"]\n\n'
    wakes.notify("docs_drafts")
    pending = asyncio.create_task(anext(frames))
    await asyncio.wait_for(verifying.wait(), 0.5)
    wakes.receive(None, 0, LIVE_CHANNEL, retirement("alice", stream_id))
    await asyncio.sleep(0)
    assert not pending.done()
    release.set()
    assert await asyncio.wait_for(pending, 0.5) == 'data: ["docs_drafts"]\n\n'
    assert await asyncio.wait_for(anext(frames), 0.5) == "event: end\ndata: {}\n\n"
    await frames.aclose()


@pytest.mark.asyncio
async def test_replacement_commits_marker_after_subscribing_on_another_process(
    monkeypatch,
):
    """The old process hears the marker after replacement registration."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import UUID, uuid4

    from ge_api.routers import live as router

    old_wakes, new_wakes = LiveWakes(), LiveWakes()
    old_id = str(uuid4())
    monkeypatch.setattr(router, "live_wakes", new_wakes)
    monkeypatch.setattr(
        router, "readable_subjects", AsyncMock(return_value=frozenset({"job:a"}))
    )
    monkeypatch.setattr(
        router,
        "refresh_privileged_subjects",
        AsyncMock(return_value=frozenset({"job:a"})),
    )
    payloads = []

    async def execute(statement):
        """Record the pending PostgreSQL notification."""
        assert len(new_wakes._streams) == 1
        assert not old.retiring
        assert LIVE_CHANNEL in statement.compile().params.values()
        payloads.extend(
            str(value)
            for value in statement.compile().params.values()
            if str(value).startswith("__live_retire__:")
        )

    async def commit():
        """Deliver the notification only at its transaction's commit."""
        old_wakes.receive(None, 0, LIVE_CHANNEL, payloads[0])

    @asynccontextmanager
    async def factory():
        """Supply a mock session that models transaction commit."""
        yield SimpleNamespace(execute=execute, commit=commit)

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(sessionmaker=factory)),
        headers={},
        is_disconnected=AsyncMock(return_value=False),
    )
    with old_wakes.subscribe(
        frozenset({"job:a"}), user_id="alice", stream_id=old_id
    ) as old:
        response = await router.stream_changes(
            request,
            SimpleNamespace(user_id="alice"),
            s=["job:a"],
            retire=UUID(old_id),
            drain=True,
        )
        frames = aiter(response.body_iterator)
        assert (await anext(frames)).startswith("event: stream\n")
        assert await anext(frames) == 'event: ready\ndata: ["job:a"]\n\n'
        assert old.retiring
        await frames.aclose()


@pytest.mark.asyncio
async def test_replacement_does_not_retire_when_its_listener_is_down(monkeypatch):
    """A replacement without a listener cannot take ownership from the old stream."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from ge_api.routers import live as router

    wakes = LiveWakes()
    wakes.disconnect()
    monkeypatch.setattr(router, "live_wakes", wakes)
    monkeypatch.setattr(
        router, "readable_subjects", AsyncMock(return_value=frozenset({"job:a"}))
    )
    monkeypatch.setattr(
        router,
        "refresh_privileged_subjects",
        AsyncMock(return_value=frozenset({"job:a"})),
    )
    execute = AsyncMock()

    @asynccontextmanager
    async def factory():
        """Keep the session observable without a database."""
        yield SimpleNamespace(execute=execute, commit=AsyncMock())

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(sessionmaker=factory)),
        headers={},
        is_disconnected=AsyncMock(return_value=False),
    )
    response = await router.stream_changes(
        request,
        SimpleNamespace(user_id="alice"),
        s=["job:a"],
        retire=uuid4(),
        drain=True,
    )
    frames = aiter(response.body_iterator)
    await anext(frames)
    await anext(frames)
    execute.assert_not_awaited()
    await frames.aclose()


@pytest.mark.asyncio
async def test_retirement_drains_batched_public_and_private_changes(monkeypatch):
    """Neither a batch delay nor pending account checks can hide queued wakes."""
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.routers import live as router

    wakes = LiveWakes()
    monkeypatch.setattr(router, "live_wakes", wakes)
    monkeypatch.setattr(router, "BATCH_SECONDS", 0.02)
    subjects = frozenset({"docs", "docs_drafts"})
    monkeypatch.setattr(router, "readable_subjects", AsyncMock(return_value=subjects))
    auth_started, allow_auth = asyncio.Event(), asyncio.Event()
    account_started, allow_account = asyncio.Event(), asyncio.Event()
    calls = {"auth": 0, "account": 0}

    async def refresh(_db, _principal, allowed, _resolve, _delivering):
        """Hold the recheck of the private notice."""
        calls["auth"] += 1
        if calls["auth"] == 2:
            auth_started.set()
            await allow_auth.wait()
        return allowed

    async def account(user_id):
        """Hold the second account check for the public notice."""
        calls["account"] += 1
        if calls["account"] == 2:
            account_started.set()
            await allow_account.wait()
        return SimpleNamespace(user_id=user_id)

    @asynccontextmanager
    async def factory():
        """Supply an unused mock session."""
        yield SimpleNamespace()

    monkeypatch.setattr(router, "refresh_privileged_subjects", refresh)

    def services(_request):
        """Return the mock identity service."""
        return SimpleNamespace(identity=SimpleNamespace(principal_for=account))

    monkeypatch.setattr(router, "get_services", services)
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(sessionmaker=factory)),
        headers={},
        is_disconnected=AsyncMock(return_value=False),
    )
    response = await router.stream_changes(
        request, SimpleNamespace(user_id="alice"), s=sorted(subjects), drain=True
    )
    frames = aiter(response.body_iterator)
    stream_id = (await anext(frames)).split("data: ")[1].strip()
    assert await anext(frames) == 'event: ready\ndata: ["docs", "docs_drafts"]\n\n'
    wakes.notify("docs")
    assert await asyncio.wait_for(anext(frames), 0.5) == 'data: ["docs"]\n\n'
    pending = asyncio.create_task(anext(frames))
    await asyncio.sleep(0)
    wakes.notify("docs")
    wakes.notify("docs_drafts")
    wakes.receive(None, 0, LIVE_CHANNEL, retirement("alice", stream_id))
    await asyncio.wait_for(auth_started.wait(), 0.5)
    await asyncio.wait_for(account_started.wait(), 0.5)
    assert not pending.done()
    allow_auth.set()
    assert await asyncio.wait_for(pending, 0.5) == 'data: ["docs_drafts"]\n\n'
    pending = asyncio.create_task(anext(frames))
    await asyncio.sleep(0)
    assert not pending.done()
    allow_account.set()
    assert await asyncio.wait_for(pending, 0.5) == 'data: ["docs"]\n\n'
    assert await asyncio.wait_for(anext(frames), 0.5) == "event: end\ndata: {}\n\n"
    await frames.aclose()


@pytest.mark.asyncio
async def test_idle_stream_emits_end_on_retirement_marker(monkeypatch):
    """An unchanged drain-capable stream emits end on its retirement marker."""
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.routers import live as router

    wakes = LiveWakes()
    monkeypatch.setattr(router, "live_wakes", wakes)
    subjects = frozenset({"docs"})
    monkeypatch.setattr(router, "readable_subjects", AsyncMock(return_value=subjects))
    monkeypatch.setattr(
        router, "refresh_privileged_subjects", AsyncMock(return_value=subjects)
    )

    @asynccontextmanager
    async def factory():
        """Supply an unused mock session."""
        yield SimpleNamespace()

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(sessionmaker=factory)),
        headers={},
        is_disconnected=AsyncMock(return_value=False),
    )
    response = await router.stream_changes(
        request, SimpleNamespace(user_id="alice"), s=["docs"], drain=True
    )
    frames = aiter(response.body_iterator)
    try:
        stream_id = (
            (await asyncio.wait_for(anext(frames), 0.5)).split("data: ")[1].strip()
        )
        assert (
            await asyncio.wait_for(anext(frames), 0.5)
            == 'event: ready\ndata: ["docs"]\n\n'
        )
        pending = asyncio.create_task(anext(frames))
        await asyncio.sleep(0)
        assert not pending.done()
        wakes.receive(None, 0, LIVE_CHANNEL, retirement("alice", stream_id))
        assert await asyncio.wait_for(pending, 0.5) == "event: end\ndata: {}\n\n"
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(frames), 0.5)
    finally:
        await frames.aclose()


@pytest.mark.asyncio
async def test_idle_stream_closes_cleanly_on_server_shutdown(monkeypatch):
    """Server shutdown ends an idle live stream cleanly without waiting for SIGKILL."""
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.routers import live as router

    wakes = LiveWakes()
    monkeypatch.setattr(router, "live_wakes", wakes)
    subjects = frozenset({"docs"})
    monkeypatch.setattr(router, "readable_subjects", AsyncMock(return_value=subjects))
    monkeypatch.setattr(
        router, "refresh_privileged_subjects", AsyncMock(return_value=subjects)
    )

    @asynccontextmanager
    async def factory():
        """Supply an unused mock session."""
        yield SimpleNamespace()

    shutdown = asyncio.Event()
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(sessionmaker=factory, stream_shutdown=shutdown)
        ),
        headers={},
        is_disconnected=AsyncMock(return_value=False),
    )
    response = await router.stream_changes(
        request, SimpleNamespace(user_id="alice"), s=["docs"], drain=True
    )
    frames = aiter(response.body_iterator)
    try:
        assert (await asyncio.wait_for(anext(frames), 0.5)).startswith("event: stream")
        assert (
            await asyncio.wait_for(anext(frames), 0.5)
            == 'event: ready\ndata: ["docs"]\n\n'
        )
        pending = asyncio.create_task(anext(frames))
        await asyncio.sleep(0)
        assert not pending.done()
        shutdown.set()
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(pending, 0.5)
    finally:
        await frames.aclose()


@pytest.mark.asyncio
async def test_stream_closes_immediately_when_shutdown_already_set(monkeypatch):
    """A stream accepted during shutdown ends immediately instead of blocking drain."""
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.routers import live as router

    wakes = LiveWakes()
    monkeypatch.setattr(router, "live_wakes", wakes)
    subjects = frozenset({"docs"})
    monkeypatch.setattr(router, "readable_subjects", AsyncMock(return_value=subjects))
    monkeypatch.setattr(
        router, "refresh_privileged_subjects", AsyncMock(return_value=subjects)
    )

    @asynccontextmanager
    async def factory():
        """Supply an unused mock session."""
        yield SimpleNamespace()

    shutdown = asyncio.Event()
    shutdown.set()
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(sessionmaker=factory, stream_shutdown=shutdown)
        ),
        headers={},
        is_disconnected=AsyncMock(return_value=False),
    )
    response = await router.stream_changes(
        request, SimpleNamespace(user_id="alice"), s=["docs"], drain=True
    )
    frames = aiter(response.body_iterator)
    try:
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(frames), 0.5)
    finally:
        await frames.aclose()
