"""One process per deployment serves `control`, on any host: a session
advisory lock held on its own connection, since the flock only sees one host."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import socket
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from uuid import uuid4

import asyncpg

from ge_api.db.cloud_sql import connect_one
from ge_worker.runner_policy import preparation_identity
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


async def _close_connection(connection: asyncpg.Connection, context: str) -> None:
    """Close a lease connection, logging and terminating if graceful close fails."""
    try:
        await connection.close()
    except asyncio.CancelledError:
        connection.terminate()
        raise
    except Exception as error:
        logger.warning(
            "control lease connection could not close during %s: %s: %s",
            context,
            type(error).__name__,
            error,
        )
        connection.terminate()


@dataclass
class ControlLease:
    """Held while its connection stays open; `release` is idempotent."""

    connection: asyncpg.Connection
    key: int
    _watch: asyncio.Task[None] | None = field(default=None, repr=False)
    _session_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    async def _require_runner_policy_lease(self, deployment: str) -> None:
        """Require this connection to hold the selected deployment's control lock."""
        if self.connection.is_closed() or self.key != lease_key(deployment):
            raise ControlLeaseLost("runner policy requires its live control lease")
        unsigned = self.key & 0xFFFFFFFFFFFFFFFF
        held = await self.connection.fetchval(
            "SELECT EXISTS (SELECT 1 FROM pg_locks "
            "WHERE pid = pg_backend_pid() "
            "AND locktype = 'advisory' AND granted AND objsubid = 1 "
            "AND classid::bigint = $1 AND objid::bigint = $2)",
            unsigned >> 32,
            unsigned & 0xFFFFFFFF,
        )
        if not held:
            raise ControlLeaseLost("runner policy control lease is not held")

    async def publish_runner_policy(
        self,
        deployment: str,
        requests: Mapping[str, tuple[str, str]],
        *,
        retain: Sequence[str] = (),
    ) -> bool:
        """Publish on the live SQL session holding this deployment lease; True when a
        selected identity was added, replaced or removed."""
        changed = False
        async with self._session_lock:
            await self._require_runner_policy_lease(deployment)
            async with self.connection.transaction():
                current = {
                    row["environment"]: row["preparation_identity"]
                    for row in await self.connection.fetch(
                        "SELECT environment, preparation_identity FROM "
                        "runner_preparation_policies WHERE deployment = $1",
                        deployment,
                    )
                }
                for environment, (workflow_id, reference) in requests.items():
                    identity = preparation_identity(workflow_id, reference)
                    if current.get(environment) == identity:
                        continue
                    changed = True
                    await self.connection.execute(
                        "INSERT INTO runner_preparation_policies "
                        "(deployment, environment, preparation_identity, "
                        "request_workflow_id, configured_reference) "
                        "VALUES ($1,$2,$3,$4,$5) "
                        "ON CONFLICT (deployment, environment) DO UPDATE SET "
                        "preparation_identity = EXCLUDED.preparation_identity, "
                        "request_workflow_id = EXCLUDED.request_workflow_id, "
                        "configured_reference = EXCLUDED.configured_reference, "
                        "updated_at = now() WHERE runner_preparation_policies."
                        "preparation_identity IS DISTINCT FROM "
                        "EXCLUDED.preparation_identity",
                        deployment,
                        environment,
                        preparation_identity(workflow_id, reference),
                        workflow_id,
                        reference,
                    )
                removed = await self.connection.execute(
                    "DELETE FROM runner_preparation_policies WHERE deployment = $1 "
                    "AND NOT (environment = ANY($2::text[]))",
                    deployment,
                    [*requests, *retain],
                )
                changed = changed or removed != "DELETE 0"
        return changed

    async def refuse_runner_contract(
        self, deployment: str, environment: str, reference: str, reason: str
    ) -> None:
        """Refuse the selected reference when startup cannot establish trust."""
        async with self._session_lock:
            await self._require_runner_policy_lease(deployment)
            await self.connection.execute(
                "INSERT INTO runner_contract_checks AS c "
                "(deployment, environment, preparation_identity, policy_updated_at, "
                "probe_id, checked_at, digest, reason) "
                "SELECT p.deployment, p.environment, p.preparation_identity, "
                "p.updated_at, $5, clock_timestamp(), NULL, $4 "
                "FROM runner_preparation_policies AS p "
                "WHERE p.deployment = $1 AND p.environment = $2 "
                "AND p.configured_reference = $3 "
                "FOR KEY SHARE OF p "
                "ON CONFLICT (deployment, environment) DO UPDATE SET "
                "preparation_identity = EXCLUDED.preparation_identity, "
                "policy_updated_at = EXCLUDED.policy_updated_at, "
                "probe_id = EXCLUDED.probe_id, checked_at = EXCLUDED.checked_at, "
                "digest = EXCLUDED.digest, reason = EXCLUDED.reason "
                "WHERE c.policy_updated_at <= EXCLUDED.policy_updated_at",
                deployment,
                environment,
                reference,
                reason,
                uuid4(),
            )

    async def release(self) -> None:
        """Stop watching, best-effort unlock, and close or terminate the connection."""
        if self._watch is not None:
            self._watch.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._watch
        async with self._session_lock:
            if not self.connection.is_closed():
                try:
                    with contextlib.suppress(Exception):
                        await self.connection.execute(
                            "SELECT pg_advisory_unlock($1)", self.key
                        )
                except asyncio.CancelledError:
                    self.connection.terminate()
                    raise
                await _close_connection(self.connection, "release")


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
        await _close_connection(connection, "acquire cleanup")
        raise
    lease = ControlLease(connection, key)
    lease._watch = asyncio.create_task(
        _watch(lease, deployment, on_lost, watch_seconds)
    )
    return lease


async def _watch(
    lease: ControlLease,
    deployment: str,
    on_lost: Callable[[WorkerFailFast], None],
    interval: float,
) -> None:
    """Serialize heartbeats with publication and release on the one lease session."""
    while True:
        await asyncio.sleep(interval)
        try:
            async with lease._session_lock:
                await asyncio.wait_for(
                    lease.connection.fetchval("SELECT 1"), timeout=interval
                )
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
