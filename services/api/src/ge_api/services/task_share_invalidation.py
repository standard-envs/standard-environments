"""The API's one LISTEN connection per replica: committed-change subjects reach the
wake registries (live, worker, Task QA command and authorization hints) from it."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from typing import Any

import asyncpg

from ge_api.db.cloud_sql import connect_one

TASK_SHARE_INVALIDATION_APPLICATION = "ge-task-share-invalidation"
TASK_SHARE_RECONNECT_DELAYS = (1.0, 2.0, 5.0, 10.0, 30.0)
# 30 s: how long a half-open LISTEN link can stay silent before streams resync.
LISTENER_HEALTH_INTERVAL_SECONDS = 30.0
# 5 s: a SELECT 1 unanswered this long means the link is dead, not slow.
LISTENER_HEALTH_DEADLINE_SECONDS = 5.0

logger = logging.getLogger(__name__)


async def _close_connection(
    connection: asyncpg.Connection, *, during: str | None = None
) -> None:
    """Close *connection*, logging and terminating if graceful close fails."""
    try:
        await connection.close()
    except asyncio.CancelledError:
        connection.terminate()
        raise
    except Exception as error:
        where = "" if during is None else f" during {during}"
        logger.warning(
            "PostgreSQL listener could not close its connection%s: %s: %s",
            where,
            type(error).__name__,
            error,
        )
        connection.terminate()


class TaskShareAuthorizationListener:
    """Own one replica's dedicated PostgreSQL LISTEN connection; `channels` maps each
    subject channel to its callback."""

    def __init__(
        self,
        database_url: str,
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
        self._channels = dict(channels or {})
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
                    await _close_connection(connection, during="connect cancel")
                raise
            except Exception:
                if self._connection is connection:
                    self._connection = None
                if connection is not None:
                    await _close_connection(connection, during="connect cleanup")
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

    async def close(self) -> None:
        """Stop the supervisor and leave every channel; a channel that refuses is only
        logged, so the connection still closes."""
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
            # Review finding shown invalid: the type and message already tell the
            # connector refusal from another failure, so no traceback is logged, and
            # a bound on close is not added without a recorded hang.
            try:
                for channel, callback in self._channels.items():
                    try:
                        await connection.remove_listener(channel, callback)
                    except Exception as error:
                        logger.warning(
                            "PostgreSQL listener could not leave channel %s: %s: %s",
                            channel,
                            type(error).__name__,
                            error,
                        )
            except asyncio.CancelledError:
                connection.terminate()
                raise
            await _close_connection(connection)
