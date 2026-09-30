"""One process per deployment serves `control`, on any host: a session
advisory lock held on its own connection, since the flock only sees one host."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import socket
from collections.abc import Callable
from dataclasses import dataclass, field

import asyncpg

from ge_api.db.cloud_sql import connect_one
from ge_worker.schema_gate import WorkerFailFast

APPLICATION_PREFIX = "ge-control:"
WATCH_SECONDS = 10.0

logger = logging.getLogger(__name__)

_HOLDER = """
SELECT a.application_name FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid
WHERE l.locktype = 'advisory' AND l.granted AND l.objsubid = 1
  AND l.classid::bigint = $1 AND l.objid::bigint = $2
"""


class ControlLeaseHeld(WorkerFailFast):
    """Another process, on this host or another, already serves `control`."""

    def __init__(self, deployment: str, holder: str | None) -> None:
        self.deployment = deployment
        self.holder = holder
        super().__init__(
            f"{holder or 'another process'} already serves control "
            f"for deployment {deployment!r}"
        )


class ControlLeaseLost(WorkerFailFast):
    """The lease connection dropped, so another process may now hold control."""


def lease_key(deployment: str) -> int:
    digest = hashlib.blake2b(
        f"{APPLICATION_PREFIX}{deployment}".encode(), digest_size=8
    )
    return int.from_bytes(digest.digest(), "big", signed=True)


def application_name() -> str:
    return f"{APPLICATION_PREFIX}{socket.gethostname()}:{os.getpid()}"[:63]


@dataclass
class ControlLease:
    """Held while its connection stays open; `release` is idempotent."""

    connection: asyncpg.Connection
    key: int
    _watch: asyncio.Task[None] | None = field(default=None, repr=False)

    async def release(self) -> None:
        if self._watch is not None:
            self._watch.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._watch
        if not self.connection.is_closed():
            with contextlib.suppress(Exception):
                await self.connection.execute("SELECT pg_advisory_unlock($1)", self.key)
            await self.connection.close()


async def acquire_control_lease(
    database_url: str,
    deployment: str,
    *,
    on_lost: Callable[[WorkerFailFast], None],
    watch_seconds: float = WATCH_SECONDS,
    cloud_sql_instance: str = "",
    cloud_sql_impersonate: str = "",
) -> ControlLease:
    """Take the deployment's lease or raise `ControlLeaseHeld` naming the holder."""
    connection = await connect_one(
        database_url,
        instance=cloud_sql_instance,
        impersonate=cloud_sql_impersonate,
        server_settings={"application_name": application_name()},
    )
    key = lease_key(deployment)
    try:
        if not await connection.fetchval("SELECT pg_try_advisory_lock($1)", key):
            unsigned = key & 0xFFFFFFFFFFFFFFFF
            holder = await connection.fetchval(
                _HOLDER, unsigned >> 32, unsigned & 0xFFFFFFFF
            )
            raise ControlLeaseHeld(deployment, holder)
    except BaseException:
        await connection.close()
        raise
    lease = ControlLease(connection, key)
    lease._watch = asyncio.create_task(
        _watch(connection, deployment, on_lost, watch_seconds)
    )
    return lease


async def _watch(
    connection: asyncpg.Connection,
    deployment: str,
    on_lost: Callable[[WorkerFailFast], None],
    interval: float,
) -> None:
    while True:
        await asyncio.sleep(interval)
        try:
            await asyncio.wait_for(connection.fetchval("SELECT 1"), timeout=interval)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("control lease for %s lost: %s", deployment, exc)
            on_lost(ControlLeaseLost(f"control lease for {deployment!r} lost: {exc}"))
            return


__all__ = [
    "APPLICATION_PREFIX",
    "ControlLease",
    "ControlLeaseHeld",
    "ControlLeaseLost",
    "acquire_control_lease",
    "lease_key",
]
