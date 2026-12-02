"""An open Task QA stream wakes on its conversation's events, not on its own timer."""

import asyncio
from uuid import uuid4

from ge_api.services.task_qa_wakes import (
    TASK_QA_EVENT_CHANNEL,
    TaskQaWakes,
)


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
