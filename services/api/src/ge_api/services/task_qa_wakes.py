"""Wakes a process's open Task QA streams when their conversation gains an event."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID

TASK_QA_EVENT_CHANNEL = "ge_task_qa_events"

logger = logging.getLogger(__name__)


class TaskQaWakes:
    """One process's open streams by conversation; a committed notice wakes them."""

    def __init__(self) -> None:
        """Start with no open streams."""
        self._streams: dict[UUID, set[asyncio.Event]] = {}

    @contextmanager
    def subscribe(self, session_id: UUID) -> Iterator[asyncio.Event]:
        """Register one open stream for its conversation's event notices."""
        wake = asyncio.Event()
        self._streams.setdefault(session_id, set()).add(wake)
        try:
            yield wake
        finally:
            streams = self._streams[session_id]
            streams.discard(wake)
            if not streams:
                del self._streams[session_id]

    def receive(
        self, _connection: Any, _process_id: int, _channel: str, payload: str
    ) -> None:
        """Wake the streams of the conversation an asyncpg notification names."""
        try:
            session_id = UUID(payload)
        except ValueError:
            logger.warning("ignored malformed Task QA event notification")
            return
        for wake in self._streams.get(session_id, ()):
            wake.set()


task_qa_wakes = TaskQaWakes()
