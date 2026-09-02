"""Deployment-shared invalidation for task-share authorization."""

from __future__ import annotations

import json
import logging
from uuid import UUID

import asyncpg
import sqlalchemy as sa
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.trial_stream_auth_cache import TrialStreamAuthorizationCache

TASK_SHARE_INVALIDATION_CHANNEL = "ge_task_share_invalidation"
TASK_SHARE_INVALIDATION_APPLICATION = "ge-task-share-invalidation"

logger = logging.getLogger(__name__)


async def publish_task_share_invalidation(
    session: AsyncSession, *, task_id: UUID, user_id: str
) -> None:
    """Queue one notification; PostgreSQL delivers it only after commit."""
    payload = json.dumps(
        {"task_id": str(task_id), "user_id": user_id}, separators=(",", ":")
    )
    await session.execute(
        sa.text("SELECT pg_notify(:channel, :payload)"),
        {"channel": TASK_SHARE_INVALIDATION_CHANNEL, "payload": payload},
    )


class TaskShareAuthorizationListener:
    """Own one replica's dedicated PostgreSQL LISTEN connection."""

    def __init__(self, database_url: str, cache: TrialStreamAuthorizationCache) -> None:
        url = make_url(database_url).set(drivername="postgresql")
        self._dsn = url.render_as_string(hide_password=False)
        self._cache = cache
        self._connection: asyncpg.Connection | None = None
        self.closed = False

    async def start(self) -> None:
        connection: asyncpg.Connection | None = None
        try:
            connection = await asyncpg.connect(
                self._dsn,
                server_settings={
                    "application_name": TASK_SHARE_INVALIDATION_APPLICATION
                },
            )
            await connection.add_listener(
                TASK_SHARE_INVALIDATION_CHANNEL, self._receive
            )
        except Exception:
            if connection is not None:
                await connection.close()
            logger.warning(
                "task-share invalidation listener unavailable; retaining TTL fallback",
                exc_info=True,
            )
            return
        self._connection = connection

    def _receive(
        self,
        _connection: asyncpg.Connection,
        _process_id: int,
        _channel: str,
        payload: str,
    ) -> None:
        try:
            message = json.loads(payload)
            key = (str(message["user_id"]), UUID(str(message["task_id"])))
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            logger.warning("ignored malformed task-share invalidation")
            return
        self._cache.invalidate_key(key)

    async def close(self) -> None:
        connection = self._connection
        self._connection = None
        try:
            if connection is not None and not connection.is_closed():
                await connection.remove_listener(
                    TASK_SHARE_INVALIDATION_CHANNEL, self._receive
                )
                await connection.close()
        finally:
            self.closed = True
