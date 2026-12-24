"""Timerless worker waits for committed subject changes."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
from typing import Any

LIVE_CHANNEL = "ge_live_changes"
QUEUE_CHANNEL = "ge_worker_queues"
#: A dispatcher notice adds its deployment after this; one that adds none wakes all.
DISPATCHER_SUBJECT = "queue:dispatcher:"
RUN_END_EVENTS_SUBJECT = "queue:run-end-events"
DATA_REMOVALS_SUBJECT = "queue:data-removals"
#: The first wait of an outbox whose delivery failed; each failure after it doubles it.
DELIVERY_BACKOFF_SECONDS = 5


async def wait_for_change(
    changed: asyncio.Event,
    stop: asyncio.Event,
    delay: float | None,
    *,
    shutdown: asyncio.Event | None = None,
) -> None:
    """Wait for one change, shutdown, or a known deadline; only a queue with a stated
    deadline or a failed backoff passes *delay*, so an idle wait has no timer."""
    events = {event for event in (changed, stop, shutdown) if event is not None}
    waits = [asyncio.create_task(event.wait()) for event in events]
    try:
        await asyncio.wait(waits, timeout=delay, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for wait in waits:
            wait.cancel()
        await asyncio.gather(*waits, return_exceptions=True)


class WorkerWakesUnavailable(RuntimeError):
    """The worker cannot safely wait while its notification listener is down."""


class WorkerWakes:
    """Route subject notices to worker waits without a heartbeat or state timer."""

    def __init__(self) -> None:
        """Start unavailable until the process subscribes its database listener."""
        self._waiters: dict[str, set[asyncio.Event]] = defaultdict(set)
        self._available = False

    def receive(
        self, _connection: Any, _process_id: int, _channel: str, payload: str
    ) -> None:
        """Wake only operations subscribed to the committed subject."""
        for event in tuple(self._waiters.get(payload, ())):
            event.set()

    def resync(self) -> None:
        """Re-read all subscribed state after LISTEN has subscribed again."""
        self._available = True
        self._wake_all()

    def disconnect(self) -> None:
        """Interrupt active waits so durable activities retry after listener loss."""
        self._available = False
        self._wake_all()

    def require_available(self) -> None:
        """Refuse new work when committed cancellation cannot reach its waiter."""
        if not self._available:
            raise WorkerWakesUnavailable("worker change listener unavailable")

    def _wake_all(self) -> None:
        """Wake each operation once even when it subscribes to several subjects."""
        for event in {event for events in self._waiters.values() for event in events}:
            event.set()

    @property
    def available(self) -> bool:
        """Report whether the shared listener can deliver committed changes."""
        return self._available

    @contextmanager
    def subscription(self, subjects: Iterable[str]) -> Iterator[asyncio.Event]:
        """Register before a durable snapshot and wake on changes or listener state."""
        event = asyncio.Event()
        keys = frozenset(subjects)
        for subject in keys:
            self._waiters[subject].add(event)
        try:
            yield event
        finally:
            for subject in keys:
                self._waiters[subject].discard(event)
                if not self._waiters[subject]:
                    del self._waiters[subject]

    async def wait_until(
        self, subjects: Iterable[str], ready: Callable[[], Awaitable[bool]]
    ) -> None:
        """Subscribe before reading, then re-read only after a notice or reconnect."""
        with self.subscription(subjects) as event:
            while True:
                event.clear()
                self.require_available()
                if await ready():
                    return
                if not self._available:
                    raise WorkerWakesUnavailable("worker change listener disconnected")
                await event.wait()


worker_wakes = WorkerWakes()
