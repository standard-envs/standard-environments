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
from task_qa_api_support import ADMIN
from task_qa_api_support import qa as qa  # noqa: F401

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
from ge_core.ports.identity import Role


def _notify(wakes: TaskQaWakes, payload: object) -> None:
    """Deliver a notification the way the asyncpg listener calls it."""
    wakes.receive(None, 0, TASK_QA_EVENT_CHANNEL, str(payload))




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














