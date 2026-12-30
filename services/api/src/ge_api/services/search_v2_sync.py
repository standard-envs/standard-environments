"""Publish Search v2 manifests and recover changes across LISTEN gaps."""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import SearchV2IndexVersion
from ge_api.services import search_v2_build as build
from ge_api.services.catalog_search import _OnePass
from ge_api.services.search_v2_reader import SearchV2Holder, SearchV2Unavailable
from ge_api.services.search_v2_revisions import (
    SearchV2Revisions,
    read_search_v2_revisions,
)
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)
READY_CHANNEL = "search_v2_index_ready"


async def latest_compatible_search_v2_manifest(
    session: AsyncSession,
) -> SearchV2IndexVersion | None:
    """Select by snapshot generation before the time the builder finished."""
    version = SearchV2IndexVersion
    return await session.scalar(
        sa.select(version)
        .where(
            version.schema_version == build.SEARCH_V2_SCHEMA_VERSION,
            version.normalizer_version == build.SEARCH_V2_NORMALIZER_VERSION,
            version.taxonomy_version == build._taxonomy_version(),
        )
        .order_by(
            version.content_generation.desc(),
            version.built_at.desc(),
            version.manifest_digest.desc(),
        )
        .limit(1)
    )


async def search_v2_build_owed(
    session: AsyncSession,
    *,
    revisions: SearchV2Revisions | None = None,
    row: SearchV2IndexVersion | None = None,
) -> bool:
    """Reuse the launch revisions or the compatible row selected during verification."""
    if row is None:
        row = await latest_compatible_search_v2_manifest(session)
    if row is None:
        return True
    manifest = build.SearchV2Manifest.model_validate(row, from_attributes=True)
    if revisions is None:
        revisions = await read_search_v2_revisions(session)
    return build.needs_rebuild(manifest, revisions) is not None


async def publish_and_announce(
    sessions: async_sessionmaker[AsyncSession], storage: ObjectStorage, workspace: Path
) -> None:
    """Commit the pointer and its notification after both CAS writes succeed."""
    started_at = time.monotonic()
    manifest, digest = await build.publish_search_v2_index(sessions, storage, workspace)
    async with sessions.begin() as session:
        await session.execute(
            insert(SearchV2IndexVersion)
            .values(manifest_digest=digest, **manifest.model_dump())
            .on_conflict_do_nothing()
        )
        await session.execute(sa.select(sa.func.pg_notify(READY_CHANNEL, digest)))
    logger.info(
        "search v2 index announced: digest=%s content_gen=%d total_ms=%d",
        digest,
        manifest.content_generation,
        int((time.monotonic() - started_at) * 1000),
    )


class SearchV2Coordinator:
    """Keep the local reader and the deployment's builder in sync with PostgreSQL."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        holder: SearchV2Holder,
        ask_for_build: Callable[[], Awaitable[None]],
        invalidate: Callable[[], None],
        *,
        build_enabled: bool = False,
    ) -> None:
        """Keep revision checks independent of slow or failed loads."""
        self._sessions = sessions
        self._holder = holder
        self._invalidate = invalidate
        self._build_enabled = build_enabled
        self._loader = _OnePass(self._load, "loading Search v2")
        self._checker = _OnePass(self._check, "checking Search v2 revisions")
        self._asker = _OnePass(ask_for_build, "requesting a Search v2 build")

    def resync(self) -> None:
        """Reload after LISTEN subscribes and recover missed build requests."""
        self._loader.wake()
        if self._build_enabled:
            self._checker.wake()

    async def _check(self) -> None:
        """Release the session before asking Temporal to start work."""
        async with self._sessions() as session:
            owed = await search_v2_build_owed(session)
        if owed:
            self._asker.wake()

    async def _load(self) -> None:
        """Read the durable selection and wake subscribers after a replacement."""
        async with self._sessions() as session:
            row = await latest_compatible_search_v2_manifest(session)
        if row is None:
            return
        try:
            previous = self._holder.current()
        except SearchV2Unavailable:
            previous = None
        await self._holder.load(row.manifest_digest)
        if self._holder.current() is not previous:
            self._invalidate()

    def receive_changed(
        self, _connection: object, _pid: int, _channel: str, _payload: str
    ) -> None:
        """Ask the deployment workflow to batch committed content changes."""
        if self._build_enabled:
            self._asker.wake()

    def receive_ready(
        self, _connection: object, _pid: int, _channel: str, _payload: str
    ) -> None:
        """Reload the latest compatible pair even when notices arrive out of order."""
        self._loader.wake()

    def receive_access(
        self, _connection: object, _pid: int, _channel: str, _payload: str
    ) -> None:
        """Prompt a permission refresh without requesting a build."""
        self._invalidate()

    async def close(self) -> None:
        """Stop both producers of work before retiring the active generation."""
        await self._checker.close()
        await self._asker.close()
        await self._loader.close()
        await self._holder.close()
