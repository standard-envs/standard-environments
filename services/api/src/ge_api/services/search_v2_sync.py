"""Recover ranked search work across LISTEN gaps."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import BenchmarkSearchDigest, BenchmarkSearchStale
from ge_api.services.catalog_search import _OnePass
from ge_api.services.dataset_filters import current_publication_ids
from ge_api.services.search_v2_reader import SearchV2Holder

READY_CHANNEL = "search_v2_index_ready"


async def search_v2_build_owed(session: AsyncSession) -> bool:
    """Check for durable changes and current publications awaiting their first fill."""
    current = current_publication_ids().subquery()
    missing = sa.select(current.c.dataset_id).where(
        ~sa.exists().where(BenchmarkSearchDigest.dataset_id == current.c.dataset_id)
    )
    marks = sa.select(BenchmarkSearchStale.mark_id)
    return bool(await session.scalar(sa.select(marks.exists() | missing.exists())))


class SearchV2Coordinator:
    """Request one deployment build for a burst of committed changes."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        holder: SearchV2Holder,
        ask_for_build: Callable[[], Awaitable[None]],
        invalidate: Callable[[], None],
        *,
        build_enabled: bool = False,
    ) -> None:
        """Coalesce checks and requests independently."""
        self._sessions = sessions
        self._holder = holder
        self._invalidate = invalidate
        self._build_enabled = build_enabled
        self._checker = _OnePass(self._check, "checking ranked search marks")
        self._asker = _OnePass(ask_for_build, "requesting a Search v2 build")

    def resync(self) -> None:
        """Recover missed build requests after LISTEN subscribes."""
        if self._build_enabled:
            self._checker.wake()

    async def _check(self) -> None:
        """Release the session before asking Temporal to start work."""
        async with self._sessions() as session:
            owed = await search_v2_build_owed(session)
        if owed:
            self._asker.wake()

    def receive_changed(
        self, _connection: object, _pid: int, _channel: str, _payload: str
    ) -> None:
        """Check for work before asking Temporal to start the job."""
        self.resync()

    def receive_ready(
        self, _connection: object, _pid: int, _channel: str, _payload: str
    ) -> None:
        """Ignore late notices from the retired Tantivy job."""

    def receive_access(
        self, _connection: object, _pid: int, _channel: str, _payload: str
    ) -> None:
        """Prompt a permission refresh without requesting a build."""
        self._invalidate()

    async def close(self) -> None:
        """Stop requests and close the inactive HTTP reader."""
        await self._checker.close()
        await self._asker.close()
        await self._holder.close()
