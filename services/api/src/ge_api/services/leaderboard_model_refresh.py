"""Mark model setups on their owner's rebuild events; store their pages and boards."""

import logging
from collections.abc import Iterable
from typing import cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import (
    LeaderboardModelGroup,
    LeaderboardModelSettings,
)
from ge_api.services.analyze_parts import DATA, clear_mark, mark_boards, marks_of
from ge_api.services.leaderboard_model_groups import refresh_model_group_settings
from ge_api.services.model_setup_tables import (
    SETTINGS_OWNER_COLUMNS,
    SETUP_TABLES,
)

logger = logging.getLogger(__name__)


async def setup_boards(
    session: AsyncSession, kind: str, settings_ids: Iterable[UUID]
) -> list[UUID]:
    """The board of each of these setups that keeps one; one holding a group but not
    built yet gets a placeholder (a row holding only its mark) to mark and watch."""
    table, column = SETUP_TABLES[kind]
    ids = sorted(set(settings_ids))
    if not ids:
        return []
    owner = SETTINGS_OWNER_COLUMNS[kind]
    held = (
        await session.execute(
            sa.select(LeaderboardModelSettings.id, owner).where(
                LeaderboardModelSettings.id.in_(ids),
                sa.exists().where(
                    LeaderboardModelGroup.settings_id == LeaderboardModelSettings.id
                ),
            )
        )
    ).all()
    if held:
        # Two marks of one new setup race here: the later takes the earlier's row.
        await session.execute(
            insert(table.__table__).on_conflict_do_nothing(),
            [
                {
                    "settings_id": settings_id,
                    column: owner_id,
                    "trial_ids": [],
                    "run_group_ids": [],
                }
                for settings_id, owner_id in held
            ],
        )
    # A setup whose groups were all removed keeps its row until the rebuild drops it.
    return list(
        await session.scalars(
            sa.select(table.board_id).where(table.settings_id.in_(ids))
        )
    )


async def mark_setups(
    session: AsyncSession, kind: str, settings_ids: Iterable[UUID], why: str = DATA
) -> None:
    """Mark these setups for their owner's rebuild, and their boards stale (a
    definition mark when the saved groups changed)."""
    ids = list(settings_ids)
    await session.execute(
        sa.update(LeaderboardModelSettings)
        .where(LeaderboardModelSettings.id.in_(ids))
        .values(dirty=True, updated_at=sa.func.clock_timestamp())
    )
    # The database's stamp expires a held row's `updated_at`: reload it, as async
    # access cannot lazy-load.
    for held in list(session.identity_map.values()):
        if isinstance(held, LeaderboardModelSettings) and held.id in ids:
            await session.refresh(held, ["dirty", "updated_at"])
    await mark_boards(session, await setup_boards(session, kind, ids), why)


async def mark_model_group_settings(
    session: AsyncSession, kind: str, owner_id: UUID, why: str = DATA
) -> bool:
    """Mark every setup of an owner, personal ones too, for its rebuild (by definition
    when what they compare changed); True when one was marked."""
    column = SETTINGS_OWNER_COLUMNS.get(kind)
    # A board kind with no settings owner column holds no model setups.
    if column is None:
        return False
    ids = list(
        await session.scalars(
            sa.select(LeaderboardModelSettings.id).where(column == owner_id)
        )
    )
    if ids:
        await mark_setups(session, kind, ids, why)
    return bool(ids)


async def rebuild_model_group_settings(
    sessions: async_sessionmaker[AsyncSession], kind: str, owner_id: UUID
) -> bool:
    """Store an owner's marked setups, each in its own commit; True when a mark arrived
    during it."""
    column = SETTINGS_OWNER_COLUMNS[kind]
    table, _ = SETUP_TABLES[kind]
    # Review finding (each creator's personal setup rebuilds per change) holds no load
    # today: personal setups are built as their creator by design, and production held
    # one setup, none personal, on 2026-11-01.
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
                if settings is None or not settings.dirty:
                    continue
                held = table.settings_id == settings_id
                boards = list(
                    await session.scalars(sa.select(table.board_id).where(held))
                )
                # Read before the build: a mark set while it runs moves the digest.
                marks = await marks_of(session, boards)
                await refresh_model_group_settings(session, settings)
                for board, (digest, _why) in marks.items():
                    await clear_mark(session, board, digest)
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
    """Discover marked model setups even when their owner has no Standard board."""
    owners: set[tuple[str, UUID]] = set()
    for kind, column in SETTINGS_OWNER_COLUMNS.items():
        found = await session.scalars(
            sa.select(column).where(
                column.is_not(None), LeaderboardModelSettings.dirty.is_(True)
            )
        )
        owners |= {(kind, cast(UUID, owner_id)) for owner_id in found}
    return owners


async def backfill_model_setups(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Mark, once, each setup holding a group, never built and with no stored row (saved
    before setups were stored); the score worker's start runs it. Returns how many."""
    from ge_api.services.analyze_rebuild import request_rebuilds

    try:
        async with sessions() as session, session.begin():
            done = 0
            for kind, column in SETTINGS_OWNER_COLUMNS.items():
                table, _ = SETUP_TABLES[kind]
                unstored = (
                    await session.execute(
                        sa.select(LeaderboardModelSettings.id, column).where(
                            column.is_not(None),
                            # A build that stored nothing set it; a change marks that.
                            LeaderboardModelSettings.computed_at.is_(None),
                            sa.exists().where(
                                LeaderboardModelGroup.settings_id
                                == LeaderboardModelSettings.id
                            ),
                            ~sa.exists().where(
                                table.settings_id == LeaderboardModelSettings.id
                            ),
                        )
                    )
                ).all()
                if unstored:
                    await mark_setups(session, kind, [i for i, _ in unstored])
                    owners = sorted({cast(UUID, o) for _, o in unstored})
                    request_rebuilds(session, [(kind, o) for o in owners])
                done += len(unstored)
    except Exception as exc:
        logger.warning(
            "model setup backfill failed type=%s error=%s", type(exc).__name__, exc
        )
        return 0
    return done
