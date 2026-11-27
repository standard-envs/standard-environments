"""SN-U13: the harness registry snapshot as one `harness_registry_snapshots` row
per image, read and overwritten in short transactions by every API replica."""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import HarnessRegistrySnapshot
from ge_core.harbor.harness_registry import (
    MAX_SNAPSHOT_AGE_SECONDS,
    HarnessRegistryView,
    build_harness_registry,
    current_harness_registry,
    gateway_smoke_proofs_digest,
    harness_registry_source_key,
    stale_harness_registry,
)

logger = logging.getLogger(__name__)

HARNESS_REGISTRY_RETRY_SECONDS: Final[float] = 30.0


def _utcnow() -> datetime:
    """The wall clock a stored registry's retry wait is measured on."""
    return datetime.now(UTC)


@functools.cache
def harness_registry_identity(seed: Path | None) -> tuple[str, str | None]:
    """This image's registry key and proof digest: fixed per process."""
    digest = gateway_smoke_proofs_digest(None, seed)
    return harness_registry_source_key(digest), digest


def _retained_view(stored: StoredRegistry) -> HarnessRegistryView:
    """What a stored row says while no rebuild of it is due or possible."""
    if stored.snapshot is not None:
        return HarnessRegistryView.from_snapshot(stored.snapshot)
    return HarnessRegistryView.unavailable(stored.error or "registry never built")


def _admissible(
    stored: StoredRegistry | None, proofs_digest: str | None, now: datetime
) -> HarnessRegistryView | None:
    """The stored view when no rebuild is due."""
    if stored is None:
        return None
    current = current_harness_registry(
        stored.snapshot, now=now, smoke_proofs_digest=proofs_digest
    )
    if current is not None:
        return HarnessRegistryView.from_snapshot(current)
    failed = stored.snapshot is None or stored.snapshot.get("freshness") == "stale"
    waiting = now - stored.attempted_at < timedelta(
        seconds=HARNESS_REGISTRY_RETRY_SECONDS
    )
    return _retained_view(stored) if failed and waiting else None


async def load_harness_registry_view(
    store: PostgresRegistrySnapshots,
    lock: asyncio.Lock,
    *,
    seed: Path | None,
    now_fn: Callable[[], datetime] = _utcnow,
    identity_fn: Callable[[Path | None], tuple[str, str | None]] = (
        harness_registry_identity
    ),
    build_fn: Callable[..., dict[str, Any]] = build_harness_registry,
) -> HarnessRegistryView:
    """Read or rebuild this image's stored harness registry view."""
    try:
        key, proofs_digest = await asyncio.to_thread(identity_fn, seed)
    except Exception as exc:  # noqa: BLE001 -- no key to keep a row under
        logger.warning(
            "harness registry has no identity: %s: %s", type(exc).__name__, exc
        )
        return HarnessRegistryView.unavailable(f"{type(exc).__name__}: {exc}")
    stored = await store.load(key)
    if (view := _admissible(stored, proofs_digest, now_fn())) is not None:
        return view
    if stored is not None and lock.locked():
        return _retained_view(stored)

    async with lock:
        stored = await store.load(key)
        now = now_fn()
        if (view := _admissible(stored, proofs_digest, now)) is not None:
            return view
        try:
            snapshot = await asyncio.to_thread(
                build_fn,
                smoke_proof_path=None,
                seed_proof_path=seed,
                now=now,
            )
        except Exception as exc:
            logger.exception("harness registry unavailable")
            error = f"{type(exc).__name__}: {exc}"
            if stored is None or stored.snapshot is None:
                await store.save(key, None, error, attempted_at=now)
                return HarnessRegistryView.unavailable(error)
            stale = stale_harness_registry(stored.snapshot, error, now=now)
            await store.save(key, stale, None, attempted_at=now)
            return HarnessRegistryView.from_snapshot(stale, error=error)
        await store.save(key, snapshot, None, attempted_at=now)
        return HarnessRegistryView.from_snapshot(snapshot)


@dataclass(frozen=True, slots=True)
class StoredRegistry:
    """One image's stored snapshot, or the error of a build that never succeeded."""

    snapshot: dict[str, Any] | None
    error: str | None
    attempted_at: datetime


class PostgresRegistrySnapshots:
    """The registry rows, keyed by `harness_registry_source_key`."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        """Read and write through *sessions*, one transaction per call."""
        self._sessions = sessions

    async def load(self, source_key: str) -> StoredRegistry | None:
        """The row for *source_key*, or None when this image never built one."""
        async with self._sessions() as session:
            row = await session.get(HarnessRegistrySnapshot, source_key)
            if row is None:
                return None
            return StoredRegistry(row.snapshot, row.error, row.attempted_at)

    async def save(
        self,
        source_key: str,
        snapshot: dict[str, Any] | None,
        error: str | None,
        *,
        attempted_at: datetime,
    ) -> None:
        """Overwrite this key's row, and drop other images' rows a day past use."""
        values = {"snapshot": snapshot, "error": error, "attempted_at": attempted_at}
        statement = pg_insert(HarnessRegistrySnapshot).values(
            source_key=source_key, **values
        )
        statement = statement.on_conflict_do_update(
            index_elements=[HarnessRegistrySnapshot.source_key], set_=values
        )
        expired = attempted_at - timedelta(seconds=MAX_SNAPSHOT_AGE_SECONDS)
        async with self._sessions() as session:
            tx = session.begin_nested() if session.in_transaction() else session.begin()
            async with tx:
                await session.execute(statement)
                await session.execute(
                    sa.delete(HarnessRegistrySnapshot).where(
                        HarnessRegistrySnapshot.source_key != source_key,
                        HarnessRegistrySnapshot.attempted_at < expired,
                    )
                )
