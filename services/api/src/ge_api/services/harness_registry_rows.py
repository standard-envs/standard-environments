"""SN-U13: the harness registry snapshot as one `harness_registry_snapshots` row
per image, read and overwritten in short transactions by every API replica."""

from __future__ import annotations

import asyncio
import functools
import logging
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
        await self._write(
            statement.on_conflict_do_update(
                index_elements=[HarnessRegistrySnapshot.source_key], set_=values
            ),
            source_key,
            attempted_at,
        )

    async def save_failure(
        self,
        source_key: str,
        snapshot: dict[str, Any] | None,
        error: str | None,
        *,
        attempted_at: datetime,
        loaded: StoredRegistry | None,
    ) -> bool:
        """Write a failed build's row only while the key still holds *loaded*;
        False when another process wrote it first."""
        values = {"snapshot": snapshot, "error": error, "attempted_at": attempted_at}
        statement = pg_insert(HarnessRegistrySnapshot).values(
            source_key=source_key, **values
        )
        key = [HarnessRegistrySnapshot.source_key]
        if loaded is None:
            statement = statement.on_conflict_do_nothing(index_elements=key)
        else:
            statement = statement.on_conflict_do_update(
                index_elements=key,
                set_=values,
                where=HarnessRegistrySnapshot.attempted_at == loaded.attempted_at,
            )
        return await self._write(statement, source_key, attempted_at)

    async def _write(self, statement: Any, source_key: str, at: datetime) -> bool:
        """Run one upsert of *source_key*, drop other images' rows a day past use,
        and say whether the upsert wrote."""
        expired = at - timedelta(seconds=MAX_SNAPSHOT_AGE_SECONDS)
        async with self._sessions() as session, session.begin():
            written = await session.execute(
                statement.returning(HarnessRegistrySnapshot.source_key)
            )
            await session.execute(
                sa.delete(HarnessRegistrySnapshot).where(
                    HarnessRegistrySnapshot.source_key != source_key,
                    HarnessRegistrySnapshot.attempted_at < expired,
                )
            )
            return written.scalar_one_or_none() is not None


@functools.cache
def registry_identity(seed: Path | None) -> tuple[str, str | None]:
    """This image's registry key and proof digest: both fixed for the process,
    since the proof ledger is the one the image ships."""
    digest = gateway_smoke_proofs_digest(None, seed)
    return harness_registry_source_key(digest), digest


def retained_view(stored: StoredRegistry) -> HarnessRegistryView:
    """What a stored row says while no rebuild of it is due or possible."""
    if stored.snapshot is not None:
        return HarnessRegistryView.from_snapshot(stored.snapshot)
    return HarnessRegistryView.unavailable(stored.error or "registry never built")


def _utcnow() -> datetime:
    """The wall clock a stored registry's retry wait is measured on."""
    return datetime.now(UTC)


def _admissible(
    stored: StoredRegistry | None, proofs_digest: str | None, now: datetime
) -> HarnessRegistryView | None:
    """The stored view when no rebuild is due: a current snapshot, or the result
    of a failed build still inside its retry wait."""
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
    return retained_view(stored) if failed and waiting else None


async def admitted_registry(
    store: PostgresRegistrySnapshots, lock: asyncio.Lock, seed: Path | None
) -> HarnessRegistryView:
    """This image's registry row, rebuilt off the event loop once it expires; one
    rebuild per process at a time, and every replica and worker reads the row."""
    try:
        key, proofs_digest = await asyncio.to_thread(registry_identity, seed)
    except Exception as exc:  # noqa: BLE001 -- no key to keep a row under
        logger.warning(
            "harness registry has no identity: %s: %s", type(exc).__name__, exc
        )
        return HarnessRegistryView.unavailable(f"{type(exc).__name__}: {exc}")
    stored = await store.load(key)
    if (view := _admissible(stored, proofs_digest, _utcnow())) is not None:
        return view
    if stored is not None and lock.locked():
        return retained_view(stored)

    async with lock:
        stored = await store.load(key)
        now = _utcnow()
        if (view := _admissible(stored, proofs_digest, now)) is not None:
            return view
        try:
            snapshot = await asyncio.to_thread(
                build_harness_registry,
                smoke_proof_path=None,
                seed_proof_path=seed,
                now=now,
            )
        except Exception as exc:
            logger.exception("harness registry unavailable")
            error = f"{type(exc).__name__}: {exc}"
            if stored is None or stored.snapshot is None:
                saved_snapshot, saved_error = None, error
                view = HarnessRegistryView.unavailable(error)
            else:
                saved_snapshot = stale_harness_registry(stored.snapshot, error, now=now)
                saved_error = None
                view = HarnessRegistryView.from_snapshot(saved_snapshot, error=error)
            if await store.save_failure(
                key, saved_snapshot, saved_error, attempted_at=now, loaded=stored
            ):
                return view
            # Another process wrote the row during this build, so its result stands.
            # Review note (PR 3465): `_admissible(winner)` adds nothing. It returns a
            # current snapshot unchanged, and an inadmissible winner (a failure past its
            # retry wait, a build stamped ahead of this clock) is still the row every
            # replica now serves.
            winner = await store.load(key)
            return view if winner is None else retained_view(winner)
        await store.save(key, snapshot, None, attempted_at=now)
        return HarnessRegistryView.from_snapshot(snapshot)
