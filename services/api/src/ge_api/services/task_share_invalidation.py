"""Deployment-shared invalidation for task-share authorization."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from typing import Any
from uuid import UUID

import asyncpg
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from ge_api.db.cloud_sql import connect_one
from ge_api.services.trial_stream_auth_cache import (
    TrialStreamAuthorizationCache,
    trial_stream_authorization_cache,
)

TASK_SHARE_INVALIDATION_CHANNEL = "ge_task_share_invalidation"
TASK_SHARE_INVALIDATION_APPLICATION = "ge-task-share-invalidation"
TASK_SHARE_RECONNECT_DELAYS = (1.0, 2.0, 5.0, 10.0, 30.0)
# 30 s: how long a half-open LISTEN link can stay silent before streams resync.
LISTENER_HEALTH_INTERVAL_SECONDS = 30.0
# 5 s: a SELECT 1 unanswered this long means the link is dead, not slow.
LISTENER_HEALTH_DEADLINE_SECONDS = 5.0

logger = logging.getLogger(__name__)


async def publish_task_share_invalidation(
    session: AsyncSession, *, task_id: UUID, user_id: str
) -> None:
    """Queue one notification; PostgreSQL delivers it only after commit."""
    await _publish_invalidation(session, {"task_id": str(task_id), "user_id": user_id})


_USER_SHARE_INVALIDATIONS = "user_share_invalidations"
_ALL_SHARE_INVALIDATION = "all_share_invalidation"


def _clear_user_share_authorization(session: Session) -> None:
    """Invalidate local cached reads after user grants commit or roll back."""
    if not session.in_nested_transaction():
        for user_id in session.info.pop(_USER_SHARE_INVALIDATIONS, set()):
            trial_stream_authorization_cache.invalidate_user(user_id)
        if session.info.pop(_ALL_SHARE_INVALIDATION, False):
            trial_stream_authorization_cache.invalidate()


def _listen_for_user_share_authorization(session: AsyncSession) -> None:
    """Attach boundary callbacks only to sessions with pending share changes."""
    sync_session = session.sync_session
    for event in ("after_commit", "after_rollback"):
        if not sa.event.contains(sync_session, event, _clear_user_share_authorization):
            sa.event.listen(sync_session, event, _clear_user_share_authorization)


async def invalidate_user_share_authorization(
    session: AsyncSession, user_id: str
) -> None:
    """Invalidate one account locally at transaction boundaries and notify replicas."""
    trial_stream_authorization_cache.invalidate_user(user_id)
    session.info.setdefault(_USER_SHARE_INVALIDATIONS, set()).add(user_id)
    _listen_for_user_share_authorization(session)
    await _publish_invalidation(session, {"scope": "user", "user_id": user_id})


async def invalidate_all_share_authorization(session: AsyncSession) -> None:
    """Invalidate every account, as publishing or unpublishing a benchmark changes
    what all of them may read; locally at transaction boundaries and on replicas."""
    trial_stream_authorization_cache.invalidate()
    session.info[_ALL_SHARE_INVALIDATION] = True
    _listen_for_user_share_authorization(session)
    await _publish_invalidation(session, {"scope": "all"})


async def _publish_invalidation(session: AsyncSession, message: dict[str, str]) -> None:
    """Queue the shared protocol payload for delivery only after PostgreSQL commits."""
    await session.execute(
        sa.text("SELECT pg_notify(:channel, :payload)"),
        {
            "channel": TASK_SHARE_INVALIDATION_CHANNEL,
            "payload": json.dumps(message, separators=(",", ":")),
        },
    )


class TaskShareAuthorizationListener:
    """Own one replica's dedicated PostgreSQL LISTEN connection; `channels` adds
    other subjects to that connection, each as one more mapping entry."""

    def __init__(
        self,
        database_url: str,
        cache: TrialStreamAuthorizationCache,
        *,
        cloud_sql_instance: str = "",
        cloud_sql_impersonate: str = "",
        channels: Mapping[str, Callable[[Any, int, str, str], None]] | None = None,
        on_reconnect: Sequence[Callable[[], None]] = (),
        on_disconnect: Sequence[Callable[[], None]] = (),
    ) -> None:
        """Keep the connection settings, each extra channel's callback, and what runs
        after a reconnect, when notices sent during the gap are lost."""
        self._database_url = database_url
        self._cloud_sql_instance = cloud_sql_instance
        self._cloud_sql_impersonate = cloud_sql_impersonate
        self._cache = cache
        self._channels = {
            TASK_SHARE_INVALIDATION_CHANNEL: self._receive,
            **(channels or {}),
        }
        self._on_reconnect = tuple(on_reconnect)
        self._on_disconnect = tuple(on_disconnect)
        self._connection: asyncpg.Connection | None = None
        self._connection_lock = asyncio.Lock()
        self._connection_terminated_event = asyncio.Event()
        self._supervisor_task: asyncio.Task[None] | None = None
        self.closed = False

    @property
    def connected(self) -> bool:
        """Whether every configured channel has an active LISTEN connection."""
        return self._connection is not None and not self._connection.is_closed()

    async def start(self) -> None:
        """Subscribe now and retry failed connections with failure-only backoff."""
        if self._supervisor_task is not None and not self._supervisor_task.done():
            return
        await self._connect()
        if not self.closed and (
            self._supervisor_task is None or self._supervisor_task.done()
        ):
            self._supervisor_task = asyncio.create_task(self._supervise())

    async def _connect(self) -> bool:
        """Open the connection and subscribe every channel; False once closed."""
        async with self._connection_lock:
            if self.closed:
                return False
            if self._connection is not None and not self._connection.is_closed():
                return True

            self._connection = None
            connection: asyncpg.Connection | None = None
            try:
                connection = await connect_one(
                    self._database_url,
                    instance=self._cloud_sql_instance,
                    impersonate=self._cloud_sql_impersonate,
                    server_settings={
                        "application_name": TASK_SHARE_INVALIDATION_APPLICATION
                    },
                )
                for channel, callback in self._channels.items():
                    await connection.add_listener(channel, callback)
                self._connection = connection
                connection.add_termination_listener(self._connection_terminated)
                if connection.is_closed():
                    self._connection = None
                    self._connection_terminated_event.set()
                    return False
            except asyncio.CancelledError:
                if self._connection is connection:
                    self._connection = None
                if connection is not None:
                    await connection.close()
                raise
            except Exception:
                if self._connection is connection:
                    self._connection = None
                if connection is not None:
                    await connection.close()
                logger.warning(
                    "PostgreSQL notification listener unavailable; retrying connection",
                    exc_info=True,
                )
                return False
            return True

    def _connection_terminated(self, connection: asyncpg.Connection) -> None:
        """Clear the active connection and notify its disconnect subscribers."""
        if connection is not self._connection:
            return
        self._connection = None
        self._connection_terminated_event.set()
        for disconnected in self._on_disconnect:
            disconnected()

    # polling-allowed: lease-expiry TaskShareAuthorizationListener._supervise keepalive:
    # a half-open link never reports its own loss, so it is asked SELECT 1 every 30 s.
    async def _supervise(self) -> None:
        """Probe the connection every interval, and reconnect with backoff once lost."""
        attempt = 0
        while not self.closed:
            connection = self._connection
            if connection is not None and not connection.is_closed():
                try:
                    await asyncio.wait_for(
                        self._connection_terminated_event.wait(),
                        LISTENER_HEALTH_INTERVAL_SECONDS,
                    )
                except TimeoutError:
                    if not await self._answers(connection):
                        connection.terminate()
                        self._connection_terminated(connection)
                    continue
                self._connection_terminated_event.clear()
                attempt = 0
                continue

            delay = TASK_SHARE_RECONNECT_DELAYS[
                min(attempt, len(TASK_SHARE_RECONNECT_DELAYS) - 1)
            ]
            await asyncio.sleep(delay)
            if not self.closed:
                if await self._connect():
                    attempt = 0
                    for reconnected in self._on_reconnect:
                        reconnected()
                else:
                    attempt += 1

    async def _answers(self, connection: asyncpg.Connection) -> bool:
        """Whether the connection answers `SELECT 1` before the deadline."""
        try:
            await asyncio.wait_for(
                connection.fetchval("SELECT 1"), LISTENER_HEALTH_DEADLINE_SECONDS
            )
        except Exception:
            logger.warning(
                "PostgreSQL notification listener stopped answering; reconnecting",
                exc_info=True,
            )
            return False
        return True

    def _receive(
        self,
        _connection: asyncpg.Connection,
        _process_id: int,
        _channel: str,
        payload: str,
    ) -> None:
        """Apply an every-account, user-wide or task-specific invalidation."""
        try:
            message = json.loads(payload)
            if message.get("scope") == "all":
                self._cache.invalidate()
                return
            if message.get("scope") == "user" and isinstance(
                message.get("user_id"), str
            ):
                self._cache.invalidate_user(message["user_id"])
                return
            key = (str(message["user_id"]), UUID(str(message["task_id"])))
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            logger.warning("ignored malformed task-share invalidation")
            return
        self._cache.invalidate_key(key)

    async def close(self) -> None:
        """Stop the supervisor, leave every channel and close the connection."""
        self.closed = True
        for disconnected in self._on_disconnect:
            disconnected()
        supervisor_task = self._supervisor_task
        self._supervisor_task = None
        if supervisor_task is not None:
            supervisor_task.cancel()
            with suppress(asyncio.CancelledError):
                await supervisor_task

        async with self._connection_lock:
            connection = self._connection
            self._connection = None
            if connection is None or connection.is_closed():
                return
            connection.remove_termination_listener(self._connection_terminated)
            for channel, callback in self._channels.items():
                await connection.remove_listener(channel, callback)
            await connection.close()
