"""Wakes a process's open Task QA streams when their conversation gains an event."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID

TASK_QA_EVENT_CHANNEL = "ge_task_qa_events"
# Reads an event whose notice was lost; keeps the tunnel from closing a quiet stream.
WAKE_ALL_SECONDS = 15

logger = logging.getLogger(__name__)


class TaskQaWakes:
    """One process's open streams by conversation, and the one timer that wakes all."""

    def __init__(self) -> None:
        """Start with no open streams and no timer."""
        self._streams: dict[UUID, set[asyncio.Event]] = {}
        self._timer: asyncio.Task[None] | None = None

    @contextmanager
    def subscribe(self, session_id: UUID) -> Iterator[asyncio.Event]:
        """Register one open stream; the timer runs only while a stream is open."""
        wake = asyncio.Event()
        self._streams.setdefault(session_id, set()).add(wake)
        self._timer = self._timer or asyncio.create_task(self._wake_on_timer())
        try:
            yield wake
        finally:
            streams = self._streams[session_id]
            streams.discard(wake)
            if not streams:
                del self._streams[session_id]
            if not self._streams and self._timer is not None:
                self._timer.cancel()
                self._timer = None

    def wake_all(self) -> None:
        """Wake every open stream in this process."""
        for streams in self._streams.values():
            for wake in streams:
                wake.set()

    async def _wake_on_timer(self) -> None:
        """Run the one batched timer every open stream shares."""
        while True:
            await asyncio.sleep(WAKE_ALL_SECONDS)
            self.wake_all()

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
