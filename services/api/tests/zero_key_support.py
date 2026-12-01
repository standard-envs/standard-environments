"""The match Zero makes between a stored row's keys and an account's stored list."""

from collections.abc import Collection
from uuid import UUID

import sqlalchemy as sa

from ge_api.db.tables import AnalyzePageKey, RunGroupKey, User
from ge_api.services.page_keys import page_keys
from ge_api.services.run_group_keys import store_group_keys
from ge_api.services.trial_keys import store_trial_keys


async def _held(session, user_id: str) -> set[str]:
    """The keys of *user_id*'s stored list."""
    held = sa.select(User.permissions).where(User.user_id == user_id)
    return set(await session.scalar(held) or ())


async def keyed_pages(session, user_id: str, board_ids: Collection[UUID]) -> set[UUID]:
    """The stored pages of *board_ids* carrying a key *user_id* holds, once the run
    group and trial passes have stored their keys."""
    await store_group_keys(session)
    await store_trial_keys(session)
    held = await _held(session, user_id)
    carried = await page_keys(session, set(board_ids))
    return {page for _board, page, key in carried if key in held}


async def stored_pages(session, user_id: str, board_ids: Collection[UUID]) -> set[UUID]:
    """The pages of *board_ids* whose stored key rows include one *user_id* holds: what
    Zero matches, with no pass run and no rule asked here."""
    carried = sa.select(AnalyzePageKey.page_id).where(
        AnalyzePageKey.board_id.in_(board_ids),
        AnalyzePageKey.key.in_(await _held(session, user_id)),
    )
    return set(await session.scalars(carried))


async def keyed_groups(session, user_id: str, group_ids: Collection[UUID]) -> set[UUID]:
    """The run groups of *group_ids* whose stored keys include one *user_id* holds."""
    carried = sa.select(RunGroupKey.group_id).where(
        RunGroupKey.group_id.in_(group_ids),
        RunGroupKey.key.in_(await _held(session, user_id)),
    )
    return set(await session.scalars(carried))
