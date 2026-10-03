"""SN-U13: the harness registry snapshot as one `harness_registry_snapshots` row
per image, read and overwritten in short transactions by every API replica."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import HarnessRegistrySnapshot
from ge_core.harbor.harness_registry import MAX_SNAPSHOT_AGE_SECONDS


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
        async with self._sessions() as session, session.begin():
            await session.execute(statement)
            await session.execute(
                sa.delete(HarnessRegistrySnapshot).where(
                    HarnessRegistrySnapshot.source_key != source_key,
                    HarnessRegistrySnapshot.attempted_at < expired,
                )
            )
