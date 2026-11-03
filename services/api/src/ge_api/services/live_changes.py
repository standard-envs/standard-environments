"""Live changes: table triggers name what changed, and each open page's stream hears
only the subjects it subscribed to and may read."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Literal, cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.sync_reads import ResourceKind, SyncResource, readable_resources
from ge_core.ports.identity import Principal

LIVE_CHANNEL = "ge_live_changes"
# A quiet stream is woken this often to send a heartbeat the tunnel will not close.
HEARTBEAT_SECONDS = 15

logger = logging.getLogger(__name__)

#: Who may hear each subject kind: `sync` uses the Zero/REST read rule of that name,
#: `self` is the viewer's own id (jobs under `user`, rarer owned rows apart so a busy
#: run wakes none of them), `open` names no row. The next kind is one row here.
LIVE_KINDS: dict[str, Literal["sync", "self", "open"]] = {
    "job": "sync",
    "trial": "sync",
    "run_group": "sync",
    "analysis": "sync",
    "user": "self",
    "endpoints": "self",
    "listings": "self",
    "repo_imports": "self",
    "skill2env": "self",
    "scores": "open",
    "pipelines": "open",
}


async def readable_subjects(
    session: AsyncSession, principal: Principal, subjects: Iterable[str]
) -> frozenset[str]:
    """The subjects this viewer may hear; malformed, unknown or unreadable ones drop."""
    allowed: set[str] = set()
    asked: list[SyncResource] = []
    for subject in subjects:
        kind, _, key = subject.partition(":")
        rule = LIVE_KINDS.get(kind)
        if rule == "open" and not key or rule == "self" and key == principal.user_id:
            allowed.add(subject)
        elif rule == "sync":
            try:
                asked.append(SyncResource(kind=cast(ResourceKind, kind), id=UUID(key)))
            except ValueError:
                continue
    if asked:
        named = {f"{r.kind}:{r.id}" for r in asked}
        for resource in await readable_resources(session, principal, asked):
            if (subject := f"{resource.kind}:{resource.id}") in named:
                allowed.add(subject)
    return frozenset(allowed)


@dataclass(eq=False)
class LiveStream:
    """One open stream: its subjects, what changed since its last frame, its wake."""

    subjects: frozenset[str]
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    changed: set[str] = field(default_factory=set)
    resync: bool = False

    def take(self) -> tuple[list[str], bool]:
        """Return and clear the subjects changed and the resync mark since last take."""
        changed, resync = sorted(self.changed), self.resync
        self.changed.clear()
        self.resync = False
        return changed, resync


class LiveWakes:
    """One process's open streams by subject, and the one heartbeat timer they share."""

    def __init__(self) -> None:
        """Start with no open streams and no timer."""
        self._by_subject: dict[str, set[LiveStream]] = {}
        self._streams: set[LiveStream] = set()
        self._timer: asyncio.Task[None] | None = None

    @contextmanager
    def subscribe(self, subjects: frozenset[str]) -> Iterator[LiveStream]:
        """Register one open stream; the timer runs only while a stream is open."""
        stream = LiveStream(subjects)
        self._streams.add(stream)
        for subject in subjects:
            self._by_subject.setdefault(subject, set()).add(stream)
        self._timer = self._timer or asyncio.create_task(self._wake_on_timer())
        try:
            yield stream
        finally:
            self._streams.discard(stream)
            for subject in subjects:
                listening = self._by_subject[subject]
                listening.discard(stream)
                if not listening:
                    del self._by_subject[subject]
            if not self._streams and self._timer is not None:
                self._timer.cancel()
                self._timer = None

    def notify(self, subject: str) -> None:
        """Mark the subject changed on every stream that subscribed to it."""
        for stream in self._by_subject.get(subject, ()):
            stream.changed.add(subject)
            stream.wake.set()

    def resync(self) -> None:
        """Tell every open stream to re-read everything: notices may have been lost."""
        for stream in self._streams:
            stream.resync = True
            stream.wake.set()

    def wake_all(self) -> None:
        """Wake every open stream so a quiet one sends its heartbeat."""
        for stream in self._streams:
            stream.wake.set()

    async def _wake_on_timer(self) -> None:
        """Run the one batched timer every open stream shares."""
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            self.wake_all()

    def receive(
        self, _connection: Any, _process_id: int, _channel: str, payload: str
    ) -> None:
        """Wake the streams of the subject an asyncpg notification names."""
        self.notify(payload)


live_wakes = LiveWakes()
