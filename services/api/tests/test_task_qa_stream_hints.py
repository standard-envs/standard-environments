"""A quiet conversation stream ends on a committed authority change and reads nothing
between changes: real commits, a real LISTEN connection, no timer."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_task_qa_api import ADMIN
from test_task_qa_api import qa as qa  # noqa: F401

from ge_api.db.tables import Identity, IdentityDeletion, Task, User
from ge_api.db.tables.task_qa import TaskQaEvent
from ge_api.routers import task_qa_sessions as router
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.task_qa_commands import COMMAND_CHANNEL, command_wakes
from ge_api.services.task_qa_wakes import TASK_QA_EVENT_CHANNEL, task_qa_wakes
from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
from ge_api.services.trial_stream_auth_cache import TrialStreamAuthorizationCache
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Role

HEARTBEAT = ": heartbeat\n\n"
UNAVAILABLE = "event: unavailable\ndata: {}\n\n"


@pytest.fixture
async def session(isolated_engine):
    """Use real commits so PostgreSQL NOTIFY crosses an actual transaction boundary."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as db:
        yield db


@pytest.fixture
async def conversation(session, qa, isolated_engine):  # noqa: F811
    """An open conversation stream whose notices come from a real listener."""
    row, context = qa
    session_id = UUID(row["session_id"])
    await session.execute(
        sa.delete(TaskQaEvent).where(TaskQaEvent.session_id == session_id)
    )
    await session.commit()
    link = SimpleNamespace(connected=True)
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                sessionmaker=async_sessionmaker(
                    isolated_engine, expire_on_commit=False
                ),
                trial_stream_authorization_listener=link,
            )
        ),
        is_disconnected=AsyncMock(return_value=False),
    )
    listener = TaskShareAuthorizationListener(
        isolated_engine.url.render_as_string(hide_password=False),
        TrialStreamAuthorizationCache(),
        channels={
            COMMAND_CHANNEL: command_wakes.receive,
            TASK_QA_EVENT_CHANNEL: task_qa_wakes.receive,
        },
    )
    await listener.start()
    principal = await DatabasePrincipalRepository.read_principal(session, ADMIN)
    await session.commit()
    response = await router.stream(
        session_id, request, principal, after=0, last_event_id=None
    )
    try:
        yield SimpleNamespace(
            frames=response.body_iterator,
            link=link,
            task_id=UUID(context["task_ids"][0]),
        )
    finally:
        await response.body_iterator.aclose()
        await listener.close()


@pytest.mark.parametrize("change", ["inactive", "tombstoned", "demoted"])
async def test_an_authorization_hint_closes_a_quiet_stream(
    session, conversation, change
):
    """A committed authority change ends an idle stream with no timer to notice it."""
    if change == "tombstoned":
        session.add(
            Identity(provider="oidc:review", subject="user_review", user_id=ADMIN)
        )
        await session.commit()
    assert await anext(conversation.frames) == HEARTBEAT
    if change == "inactive":
        await session.execute(
            sa.update(User).where(User.user_id == ADMIN).values(is_active=False)
        )
    elif change == "tombstoned":
        session.add(
            IdentityDeletion(
                provider="oidc:review",
                subject="user_review",
                event_id="event_review",
                deleted_at=datetime.now(UTC),
            )
        )
    else:
        # An admin reads every task, so a private task handed to someone else keeps
        # the stream open; the demotion that follows is what closes it.
        await session.execute(
            sa.update(Task)
            .where(Task.task_id == conversation.task_id)
            .values(contributor_id="dev-contributor", visibility=TaskVisibility.PRIVATE)
        )
        await session.commit()
        assert await asyncio.wait_for(anext(conversation.frames), 1) == HEARTBEAT
        await session.execute(
            sa.update(User).where(User.user_id == ADMIN).values(role=Role.CONTRIBUTOR)
        )
    await session.commit()
    # A second hint within the batch hold of the first waits out the rest of it.
    assert await asyncio.wait_for(anext(conversation.frames), 3) == UNAVAILABLE


async def test_a_hint_for_another_user_does_not_wake_the_stream(session, conversation):
    """Hints are scoped to the references the conversation was authorized against."""
    assert await anext(conversation.frames) == HEARTBEAT
    pending = asyncio.ensure_future(anext(conversation.frames))
    await session.execute(
        sa.update(User).where(User.user_id == "dev-lab").values(is_active=False)
    )
    await session.commit()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(asyncio.shield(pending), timeout=0.3)
    await session.execute(
        sa.update(User).where(User.user_id == ADMIN).values(is_active=False)
    )
    await session.commit()
    assert await asyncio.wait_for(pending, timeout=1) == UNAVAILABLE


async def test_hints_in_a_burst_cost_one_authorization_per_batch_hold(
    conversation, monkeypatch
):
    """Ten hints in a second authorize once; the next burst waits out the hold."""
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

    def burst() -> None:
        """Ten notices shaped as the `users` trigger sends them."""
        for _ in range(10):
            command_wakes.receive(None, 0, COMMAND_CHANNEL, f"user:{ADMIN}")

    assert await anext(conversation.frames) == HEARTBEAT
    clock[0] = 10.0
    burst()
    assert await asyncio.wait_for(anext(conversation.frames), 1) == HEARTBEAT
    clock[0] = 10.25
    burst()
    assert await asyncio.wait_for(anext(conversation.frames), 1) == HEARTBEAT
    assert held == [0.75]
    assert authorize.await_count == 3


async def test_listener_loss_closes_a_quiet_stream_after_one_reauthorization(
    conversation, monkeypatch
):
    """A stream that lost its source of hints cannot stay open silently."""
    authorize = AsyncMock(wraps=router.session_for)
    monkeypatch.setattr(router, "session_for", authorize)
    assert await anext(conversation.frames) == HEARTBEAT
    conversation.link.connected = False
    command_wakes.resync()
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(anext(conversation.frames), 1)
    assert authorize.await_count == 2


async def test_a_new_conversation_stream_is_refused_with_503_while_listen_is_down():
    """No reconnect reads the database before the listener is back."""

    def factory():
        """Fail if the route tries to read before checking listener availability."""
        raise AssertionError("A reconnect attempted a database read")

    state = SimpleNamespace(
        sessionmaker=factory,
        trial_stream_authorization_listener=SimpleNamespace(connected=False),
    )
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    response = await router.stream(
        uuid4(), request, SimpleNamespace(user_id=ADMIN), after=0, last_event_id=None
    )
    assert response.status_code == 503
    assert response.headers["content-type"].startswith("text/plain")
