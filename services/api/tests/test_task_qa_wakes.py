"""An open Task QA stream wakes on its conversation's events, not on its own timer."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_task_qa_api import ADMIN
from test_task_qa_api import qa as qa  # noqa: F401

from ge_api.db.tables import User
from ge_api.db.tables.task_qa import TaskQaEvent, TaskQaSession
from ge_api.routers import task_qa_sessions as router
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.task_qa import append_event
from ge_api.services.task_qa_commands import command_wakes
from ge_api.services.task_qa_wakes import (
    TASK_QA_EVENT_CHANNEL,
    TaskQaWakes,
    task_qa_wakes,
)
from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
from ge_api.services.trial_stream_auth_cache import TrialStreamAuthorizationCache
from ge_core.ports.identity import Role


def _notify(wakes: TaskQaWakes, payload: object) -> None:
    """Deliver a notification the way the asyncpg listener calls it."""
    wakes.receive(None, 0, TASK_QA_EVENT_CHANNEL, str(payload))


@pytest.mark.parametrize("commit", [True, False])
async def test_only_a_committed_event_wakes_its_stream(isolated_engine, commit):
    """`append_event` notifies inside its transaction, so a rollback wakes nothing."""
    wakes = TaskQaWakes()
    listener = TaskShareAuthorizationListener(
        isolated_engine.url.render_as_string(hide_password=False),
        TrialStreamAuthorizationCache(),
        channels={TASK_QA_EVENT_CHANNEL: wakes.receive},
    )
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as db:
        db.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await db.flush()
        row = TaskQaSession(owner_id="owner", plugin_version="1", model="m")
        db.add(row)
        await db.commit()
    await listener.start()
    try:
        with (
            wakes.subscribe(row.session_id) as wake,
            wakes.subscribe(uuid4()) as other,
        ):
            async with factory() as db:
                current = await db.get(TaskQaSession, row.session_id)
                await append_event(db, current, "text", {"text": "hello"})
                assert not wake.is_set()
                await (db.commit() if commit else db.rollback())
            if commit:
                await asyncio.wait_for(wake.wait(), timeout=1)
            else:
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(wake.wait(), timeout=0.1)
            assert not other.is_set()
    finally:
        await listener.close()


async def test_a_notification_wakes_only_its_own_conversation():
    """Two tabs on one conversation both wake; another conversation does not."""
    wakes = TaskQaWakes()
    session_id = uuid4()
    with (
        wakes.subscribe(session_id) as first,
        wakes.subscribe(session_id) as second,
        wakes.subscribe(uuid4()) as other,
    ):
        _notify(wakes, session_id)
        assert first.is_set() and second.is_set()
        assert not other.is_set()


async def test_a_malformed_notification_wakes_nothing():
    """The channel carries a conversation ID; anything else is logged and dropped."""
    wakes = TaskQaWakes()
    with wakes.subscribe(uuid4()) as wake:
        _notify(wakes, "not-a-uuid")
        assert not wake.is_set()


async def test_a_stream_registration_starts_no_timer():
    """Waking a stream is the notices' job: registering one adds no background task."""
    wakes = TaskQaWakes()
    before = asyncio.all_tasks()
    with wakes.subscribe(uuid4()), wakes.subscribe(uuid4()):
        await asyncio.sleep(0)
        assert asyncio.all_tasks() == before


@pytest.fixture
async def body(session, qa):  # noqa: F811
    """An open stream on an empty conversation, its frames read one at a time."""
    row, _ = qa
    session_id = UUID(row["session_id"])
    await session.execute(
        sa.delete(TaskQaEvent).where(TaskQaEvent.session_id == session_id)
    )
    await session.flush()

    @asynccontextmanager
    async def factory():
        """Share the isolated fixture transaction with the stream generator."""
        yield session

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(sessionmaker=factory)),
        is_disconnected=AsyncMock(return_value=False),
    )
    principal = await DatabasePrincipalRepository.read_principal(session, ADMIN)
    response = await router.stream(
        session_id, request, principal, after=0, last_event_id=None
    )
    yield SimpleNamespace(
        frames=response.body_iterator, session_id=session_id, request=request
    )
    await response.body_iterator.aclose()


async def _add_event(session, session_id: UUID, sequence: int = 1) -> None:
    """Write an event directly, as if its notification were lost."""
    session.add(
        TaskQaEvent(
            session_id=session_id,
            sequence=sequence,
            event_id=uuid4(),
            kind="text",
            payload={"text": "new evidence"},
        )
    )
    await session.flush()


async def test_an_idle_stream_waits_for_a_wake_instead_of_polling(session, body):
    """After its heartbeat a stream holds no query open until something wakes it."""
    assert await anext(body.frames) == ": heartbeat\n\n"
    pending = asyncio.ensure_future(anext(body.frames))
    await asyncio.sleep(0.05)
    assert not pending.done()

    await _add_event(session, body.session_id)
    _notify(task_qa_wakes, body.session_id)

    frame = await asyncio.wait_for(pending, timeout=1)
    assert frame.startswith("id: 1\n") and "new evidence" in frame


async def test_a_quiet_stream_heartbeats_without_reading(session, body, monkeypatch):
    """A keepalive tick is a wire frame: it runs no query and no authorization."""
    monkeypatch.setattr(router, "HEARTBEAT_SECONDS", 0.01, raising=False)
    authorize = AsyncMock(wraps=router.session_for)
    monkeypatch.setattr(router, "session_for", authorize)
    queries = []
    original = session.scalars

    async def counted(*args, **kwargs):
        """Count each query the stream sends while it waits."""
        queries.append(args)
        return await original(*args, **kwargs)

    monkeypatch.setattr(session, "scalars", counted)
    assert await anext(body.frames) == ": heartbeat\n\n"
    settled = (len(queries), authorize.await_count)
    for _ in range(3):
        frame = await asyncio.wait_for(anext(body.frames), timeout=1)
        assert frame == ": heartbeat\n\n"
    assert (len(queries), authorize.await_count) == settled


async def test_a_gap_in_listening_is_recovered_by_one_read_and_one_authorization(
    session, body, monkeypatch
):
    """A listener reconnect reads what a lost notice missed, with no timer to do it."""
    authorize = AsyncMock(wraps=router.session_for)
    monkeypatch.setattr(router, "session_for", authorize)
    assert await anext(body.frames) == ": heartbeat\n\n"
    pending = asyncio.ensure_future(anext(body.frames))
    await asyncio.sleep(0)

    await _add_event(session, body.session_id)
    command_wakes.resync()

    frame = await asyncio.wait_for(pending, timeout=1)
    assert "new evidence" in frame
    assert authorize.await_count == 2


async def test_the_first_pass_authorizes_after_subscribing(body, monkeypatch):
    """Access lost between the route's check and the subscription is not missed."""
    monkeypatch.setattr(
        router, "session_for", AsyncMock(side_effect=HTTPException(404))
    )
    frame = await asyncio.wait_for(anext(body.frames), timeout=1)
    assert frame == "event: unavailable\ndata: {}\n\n"


async def test_events_after_an_empty_read_share_one_freshly_checked_batch(
    session, body, monkeypatch
):
    """Events waking an idle stream wait out the second, then share a checked batch."""
    authorize = AsyncMock(wraps=router.session_for)
    monkeypatch.setattr(router, "session_for", authorize)
    clock = [0.0]
    monkeypatch.setattr(router, "monotonic", lambda: clock[0])
    held = []

    async def sleep(seconds):
        """Record the hold and move the fake clock past it."""
        held.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(router, "asyncio", SimpleNamespace(sleep=sleep))
    assert await anext(body.frames) == ": heartbeat\n\n"

    clock[0] = 5.0
    await _add_event(session, body.session_id, 1)
    _notify(task_qa_wakes, body.session_id)
    first = await asyncio.wait_for(anext(body.frames), timeout=1)
    assert first.startswith("id: 1\n") and authorize.await_count == 2 and not held
    assert await anext(body.frames) == ": heartbeat\n\n"

    clock[0] = 5.25
    await _add_event(session, body.session_id, 2)
    await _add_event(session, body.session_id, 3)
    _notify(task_qa_wakes, body.session_id)
    _notify(task_qa_wakes, body.session_id)
    second = await asyncio.wait_for(anext(body.frames), timeout=1)
    third = await anext(body.frames)

    assert (second.split("\n")[0], third.split("\n")[0]) == ("id: 2", "id: 3")
    assert held == [0.75]
    assert authorize.await_count == 3


async def test_a_viewer_revoked_just_after_a_batch_gets_no_more(
    session, body, monkeypatch
):
    """Access lost right after one batch stops the next, however close it follows."""
    authorize = AsyncMock(wraps=router.session_for)
    monkeypatch.setattr(router, "session_for", authorize)
    assert await anext(body.frames) == ": heartbeat\n\n"
    await _add_event(session, body.session_id, 1)
    _notify(task_qa_wakes, body.session_id)
    frame = await asyncio.wait_for(anext(body.frames), timeout=3)
    assert frame.startswith("id: 1\n")
    assert await anext(body.frames) == ": heartbeat\n\n"

    authorize.side_effect = HTTPException(404)
    await _add_event(session, body.session_id, 2)
    _notify(task_qa_wakes, body.session_id)

    frame = await asyncio.wait_for(anext(body.frames), timeout=3)
    assert frame == "event: unavailable\ndata: {}\n\n"


async def test_a_notice_landing_during_the_read_is_not_lost(session, body):
    """The wake clears before the read, so a notice mid-read wakes the next pass."""
    disconnect_check = body.request.is_disconnected
    original_scalars = session.scalars

    async def read_then_notify(*args, **kwargs):
        """Land a notice after the read saw nothing, before the stream waits."""
        rows = await original_scalars(*args, **kwargs)
        _notify(task_qa_wakes, body.session_id)
        return rows

    session.scalars = read_then_notify
    try:
        assert await anext(body.frames) == ": heartbeat\n\n"
    finally:
        session.scalars = original_scalars

    assert await asyncio.wait_for(anext(body.frames), timeout=1) == ": heartbeat\n\n"
    assert disconnect_check.await_count == 2
