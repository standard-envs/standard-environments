"""Capability command snapshots and timerless runtime subscriptions."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AbstractAsyncContextManager, contextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import UserCredential
from ge_api.db.tables.task_qa import TaskQaTurn
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.live_changes import HEARTBEAT_SECONDS
from ge_api.services.task_qa import (
    ACTIVE_TURNS,
    broker_session,
    runtime_allowed,
    session_for,
)
from ge_api.services.worker_wakes import wait_for_change

COMMAND_CHANNEL = "ge_task_qa_commands"
KEEPALIVE_SECONDS = HEARTBEAT_SECONDS
AUTH_SUBJECTS = frozenset(
    {
        "user",
        "credential",
        "plugin",
        "task",
        "job",
        "group",
        "analysis",
        "trial",
        "benchmark",
        "draft",
        "overlay",
    }
)


class CommandWakes:
    """Wake runtime subscriptions for committed command and authorization hints."""

    def __init__(self) -> None:
        """Start without subscriptions or background timers."""
        self.streams: dict[UUID, set[asyncio.Event]] = {}
        self.subjects: dict[UUID, set[str]] = {}
        self.hints_only: set[asyncio.Event] = set()

    @contextmanager
    def subscribe(
        self, session_id: UUID, *, auth_only: bool = False
    ) -> Iterator[asyncio.Event]:
        """Register before taking the authoritative snapshot; *auth_only* streams
        hear authorization hints and resyncs, not command-revision notices."""
        wake = asyncio.Event()
        self.streams.setdefault(session_id, set()).add(wake)
        self.subjects.setdefault(session_id, set())
        if auth_only:
            self.hints_only.add(wake)
        try:
            yield wake
        finally:
            self.hints_only.discard(wake)
            self.streams[session_id].remove(wake)
            if not self.streams[session_id]:
                del self.streams[session_id]
                del self.subjects[session_id]

    def identify(self, session_id: UUID, subjects: set[str]) -> None:
        """Scope auth hints after a snapshot; unknown subscriptions accept all."""
        if session_id in self.streams:
            self.subjects[session_id].update(subjects)

    def resync(self) -> None:
        """Wake command subscriptions after LISTEN reconnects."""
        for streams in self.streams.values():
            for wake in streams:
                wake.set()

    def receive(self, _connection: Any, _pid: int, _channel: str, payload: str) -> None:
        """Route committed command and authorization hints to open subscriptions."""
        if payload.partition(":")[0] in AUTH_SUBJECTS:
            for session_id, streams in self.streams.items():
                subjects = self.subjects[session_id]
                if not subjects or payload in subjects:
                    for wake in streams:
                        wake.set()
            return
        try:
            session_id = UUID(payload)
        except ValueError:
            return
        for wake in self.streams.get(session_id, ()):
            if wake not in self.hints_only:
                wake.set()


command_wakes = CommandWakes()


def context_subjects(contexts: list[dict[str, Any]]) -> set[str]:
    """Collect authorized references without another database read."""
    subjects: set[str] = set()
    for context in contexts:
        for kind in ("task", "job", "group", "analysis", "trial"):
            subjects.update(
                f"{kind}:{value}" for value in context.get(f"{kind}_ids") or []
            )
        for key in ("jobs_by_group", "selected_jobs"):
            for group_id, jobs in (context.get(key) or {}).items():
                subjects.add(f"group:{group_id}")
                subjects.update(f"job:{job_id}" for job_id in jobs)
        for group in context.get("group_snapshots", {}).values():
            if group.get("custom_benchmark_id"):
                subjects.add(f"benchmark:{group['custom_benchmark_id']}")
        for source in context.get("task_sources", []):
            for kind in ("task", "job", "group", "draft"):
                if source.get(f"{kind}_id"):
                    subjects.add(f"{kind}:{source[f'{kind}_id']}")
            overlay = source.get("skill_overlay")
            if overlay:
                subjects.add(f"overlay:{overlay['overlay_id']}")
    return subjects


def command_listener_available(request: Request) -> bool:
    """Check whether the stream can receive committed-change hints."""
    listener = getattr(request.app.state, "trial_stream_authorization_listener", None)
    return listener is None or listener.connected


async def command_snapshot(
    db: AsyncSession, session_id: UUID, generation: int, capability: str
) -> tuple[dict[str, Any], datetime | None]:
    """Read commands through the same capability and evidence gates as a claim."""
    row = await broker_session(db, session_id, generation, capability, lock=False)
    principal = await DatabasePrincipalRepository.read_principal(db, row.owner_id)
    if principal is None:
        raise HTTPException(403, "Conversation owner is inactive")
    await runtime_allowed(db, row, principal)
    contexts: list[dict[str, Any]] = []
    await session_for(db, principal, session_id, contexts=contexts)
    # /next owns claims and full turn payloads; this snapshot only signals work.
    # Stop makes a queued turn terminal, so active interrupt flags denote running turns.
    turn = await db.scalar(
        sa.select(TaskQaTurn)
        .where(TaskQaTurn.session_id == session_id, TaskQaTurn.status.in_(ACTIVE_TURNS))
        .order_by(TaskQaTurn.created_at)
        .limit(1)
    )
    credential = await db.get(UserCredential, row.credential_id)
    subjects = {
        f"user:{row.owner_id}",
        f"credential:{row.credential_id}",
        f"plugin:{row.plugin}",
    }
    subjects.update(context_subjects(contexts))
    if row.benchmark_id:
        subjects.add(f"benchmark:{row.benchmark_id}")
    if credential:
        subjects.add(f"user:{credential.user_id}")
    command_wakes.identify(session_id, subjects)
    return {
        "revision": row.command_revision,
        "command": "idle"
        if turn is None
        else "interrupt"
        if turn.interrupt_requested
        else "turn",
        "turn_id": str(turn.turn_id) if turn else None,
    }, credential.expires_at if credential else None


async def command_frames(
    request: Request,
    factory: Callable[[], AbstractAsyncContextManager[AsyncSession]],
    session_id: UUID,
    generation: int,
    capability: str,
) -> AsyncIterator[str]:
    """Reauthorize on changes and expiry; wire keepalives never read the database."""
    # Review 4485005440: command_snapshot owns authorization without Request.
    # This helper owns HTTP framing and uses Request only for transport lifecycle.
    shutdown: asyncio.Event | None = getattr(request.app.state, "stream_shutdown", None)
    if shutdown is not None and shutdown.is_set():
        yield "event: reconnect\ndata: {}\n\n"
        return
    with command_wakes.subscribe(session_id) as wake:
        first = True
        while True:
            if shutdown is not None and shutdown.is_set():
                yield "event: reconnect\ndata: {}\n\n"
                return
            wake.clear()
            try:
                async with factory() as db:
                    snapshot, expires = await command_snapshot(
                        db, session_id, generation, capability
                    )
            except HTTPException:
                # Review 4484829072: /next also rejects 404/409 evidence fences and
                # credential loss; limiting termination to 401/403 weakens those gates.
                yield "event: unavailable\ndata: {}\n\n"
                return
            if not command_listener_available(request):
                yield "event: reconnect\ndata: {}\n\n"
                return
            event = "ready" if first else "command"
            payload = json.dumps(snapshot)
            yield f"event: {event}\nid: {snapshot['revision']}\ndata: {payload}\n\n"
            first = False
            while not wake.is_set():
                if await request.is_disconnected():
                    return
                if shutdown is not None and shutdown.is_set():
                    yield "event: reconnect\ndata: {}\n\n"
                    return
                remaining = (
                    (expires - datetime.now(UTC)).total_seconds() if expires else None
                )
                if remaining is not None and remaining <= 0:
                    break
                delay = (
                    min(KEEPALIVE_SECONDS, remaining)
                    if remaining is not None
                    else KEEPALIVE_SECONDS
                )
                await wait_for_change(wake, shutdown or wake, delay)
                if shutdown is not None and shutdown.is_set():
                    yield "event: reconnect\ndata: {}\n\n"
                    return
                if not wake.is_set():
                    # Review 4485005450: approved wire heartbeat; no state read occurs.
                    yield ": keepalive\n\n"
