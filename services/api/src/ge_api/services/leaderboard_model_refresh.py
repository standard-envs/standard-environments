"""Mark model setups on their owner's rebuild events and prepare the shared pages."""

import logging
from typing import cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import LeaderboardModelSettings
from ge_api.services.leaderboard_model_groups import refresh_model_group_settings

logger = logging.getLogger(__name__)

_SETTINGS_OWNER_COLUMNS = {
    "benchmark": LeaderboardModelSettings.custom_benchmark_id,
    "dataset": LeaderboardModelSettings.dataset_id,
}
_AUTOMATIC_SETTINGS = LeaderboardModelSettings.kind != "custom"


async def mark_model_group_settings(
    session: AsyncSession, kind: str, owner_id: UUID
) -> bool:
    """Mark an owner's shared pages stale and move every setup so open pages refetch;
    True when a shared page was marked, since a personal setup scores live."""
    column = _SETTINGS_OWNER_COLUMNS.get(kind)
    # A board kind with no settings owner column holds no model setups.
    if column is None:
        return False
    marked = await session.scalars(
        sa.update(LeaderboardModelSettings)
        .where(column == owner_id)
        .values(dirty=_AUTOMATIC_SETTINGS, updated_at=sa.func.clock_timestamp())
        .returning(LeaderboardModelSettings.dirty)
    )
    return any(marked)


async def rebuild_model_group_settings(
    sessions: async_sessionmaker[AsyncSession], kind: str, owner_id: UUID
) -> bool:
    """Prepare an owner's marked shared pages; True when a mark arrived during it."""
    column = _SETTINGS_OWNER_COLUMNS[kind]
    owned = sa.and_(column == owner_id, _AUTOMATIC_SETTINGS)
    async with sessions() as session:
        seen = {
            settings_id: updated_at
            for settings_id, updated_at in (
                await session.execute(
                    sa.select(
                        LeaderboardModelSettings.id, LeaderboardModelSettings.updated_at
                    ).where(owned, LeaderboardModelSettings.dirty.is_(True))
                )
            ).all()
        }
    for settings_id in sorted(seen):
        try:
            async with sessions() as session, session.begin():
                settings = await session.scalar(
                    sa.select(LeaderboardModelSettings)
                    .where(LeaderboardModelSettings.id == settings_id, owned)
                    .with_for_update()
                )
                if settings is not None and settings.dirty:
                    await refresh_model_group_settings(session, settings)
        except Exception as exc:
            logger.warning(
                "model group rebuild failed kind=%s owner=%s settings=%s "
                "type=%s error=%s",
                kind,
                owner_id,
                settings_id,
                type(exc).__name__,
                exc,
            )
    async with sessions() as session:
        pending = await session.execute(
            sa.select(
                LeaderboardModelSettings.id, LeaderboardModelSettings.updated_at
            ).where(owned, LeaderboardModelSettings.dirty.is_(True))
        )
        return any(updated != seen.get(settings_id) for settings_id, updated in pending)


async def marked_model_group_owners(session: AsyncSession) -> set[tuple[str, UUID]]:
    """Discover shared model work even when its owner has no Standard board."""
    owners: set[tuple[str, UUID]] = set()
    for kind, column in _SETTINGS_OWNER_COLUMNS.items():
        found = await session.scalars(
            sa.select(column).where(
                column.is_not(None),
                _AUTOMATIC_SETTINGS,
                LeaderboardModelSettings.dirty.is_(True),
            )
        )
        owners |= {(kind, cast(UUID, owner_id)) for owner_id in found}
    return owners
