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
from task_qa_api_support import ADMIN
from task_qa_api_support import qa as qa  # noqa: F401

from ge_api.db.tables import Identity, IdentityDeletion, Task, User
from ge_api.db.tables.task_qa import TaskQaEvent
from ge_api.routers import task_qa_sessions as router
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.task_qa_commands import COMMAND_CHANNEL, command_wakes
from ge_api.services.task_qa_wakes import TASK_QA_EVENT_CHANNEL, task_qa_wakes
from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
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
