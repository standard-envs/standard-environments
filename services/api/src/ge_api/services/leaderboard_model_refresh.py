"""Select affected model audiences and refresh them through owner rebuilds."""

import logging
from typing import cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.base import uuid_array
from ge_api.db.tables import LeaderboardModelSettings, RunGroup
from ge_api.services.analyze_rebuild import request_rebuilds
from ge_api.services.dataset_leaderboard import (
    ModelEvidenceChanges,
    community_scope,
    creator_scope,
    scoped_evidence_candidates,
)
from ge_api.services.leaderboard_model_groups import refresh_model_group_settings
from ge_api.services.run_group_membership import group_job_membership

logger = logging.getLogger(__name__)

_SETTINGS_OWNER_COLUMNS = {
    "benchmark": LeaderboardModelSettings.custom_benchmark_id,
    "dataset": LeaderboardModelSettings.dataset_id,
}


async def _model_changed_settings(
    session: AsyncSession, kind: str, owner_id: UUID, changes: ModelEvidenceChanges
) -> list[UUID] | None:
    """Signal benchmark root changes or admit dataset changes to their audiences."""
    if changes.ambiguous:
        return None
    if not changes.trials:
        return []
    changed = changes.source()
    if kind == "benchmark":
        launched = group_job_membership(job_ids=sa.select(changed.c.root_agent_job_id))
        belongs = (
            sa.select(1)
            .select_from(launched)
            .join(RunGroup, RunGroup.group_id == launched.c.group_id)
            .where(RunGroup.custom_benchmark_id == owner_id)
            .exists()
        )
        return list(
            await session.scalars(
                sa.select(LeaderboardModelSettings.id).where(
                    LeaderboardModelSettings.custom_benchmark_id == owner_id,
                    belongs,
                )
            )
        )
    communal = await session.scalar(
        sa.select(
            scoped_evidence_candidates(community_scope(owner_id), changed).exists()
        )
    )
    if communal:
        return None
    launched = group_job_membership(job_ids=sa.select(changed.c.root_agent_job_id))
    creators = (
        sa.select(RunGroup.submitted_by)
        .join(launched, launched.c.group_id == RunGroup.group_id)
        .where(RunGroup.dataset_id == owner_id)
    )
    personal = (
        await session.execute(
            sa.select(
                LeaderboardModelSettings.id, LeaderboardModelSettings.created_by
            ).where(
                LeaderboardModelSettings.dataset_id == owner_id,
                LeaderboardModelSettings.kind == "custom",
                LeaderboardModelSettings.created_by.in_(creators),
            )
        )
    ).all()
    affected = []
    for settings_id, creator in personal:
        assert creator is not None
        scope = creator_scope(owner_id, creator)
        if await session.scalar(
            sa.select(scoped_evidence_candidates(scope, changed).exists())
        ):
            affected.append(settings_id)
    return affected


async def mark_model_group_settings(
    session: AsyncSession,
    kind: str,
    owner_id: UUID,
    *,
    changes: ModelEvidenceChanges | None = None,
) -> bool:
    """Invalidate affected model pages and coalesce their owner's rebuild."""
    column = _SETTINGS_OWNER_COLUMNS[kind]
    affected = (
        None
        if changes is None
        else await _model_changed_settings(session, kind, owner_id, changes)
    )
    if affected == []:
        return False
    changed = await session.scalars(
        sa.update(LeaderboardModelSettings)
        .where(
            column == owner_id,
            sa.true()
            if affected is None
            else LeaderboardModelSettings.id == sa.any_(uuid_array(affected)),
        )
        .values(dirty=True, updated_at=sa.func.clock_timestamp())
        .returning(LeaderboardModelSettings.id)
    )
    if not list(changed):
        return False
    request_rebuilds(session, [(kind, owner_id)])
    return True


async def rebuild_model_group_settings(
    sessions: async_sessionmaker[AsyncSession], kind: str, owner_id: UUID
) -> bool:
    """Refresh marked model settings under row locks; retain failed and racing marks."""
    column = _SETTINGS_OWNER_COLUMNS[kind]
    owned = column == owner_id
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
    """Discover owners with dirty model pages even when they have no Standard board."""
    owners: set[tuple[str, UUID]] = set()
    for kind, column in _SETTINGS_OWNER_COLUMNS.items():
        found = await session.scalars(
            sa.select(column).where(
                column.is_not(None), LeaderboardModelSettings.dirty.is_(True)
            )
        )
        owners |= {(kind, cast(UUID, owner_id)) for owner_id in found}
    return owners
