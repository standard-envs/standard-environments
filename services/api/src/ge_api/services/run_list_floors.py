"""Release floors for stored run rows: what each row shows before and after a pass, and
the floor a narrowing pass writes so a trailing replica cannot serve the old row."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import RunListFloor, RunListKey, RunListPart, RunListRow

#: Keys `_keys` adds to filter a list by source or family; no viewer holds one.
FILTER_KEYS = ("dataset:", "cb:", "family:")

#: How a pass writes the rows, `store_runs`, passed in so this module never imports it.
Store = Callable[[AsyncSession, Collection[UUID], datetime | None], Awaitable[object]]


def job_ids_bound(job_ids: Iterable[UUID]) -> sa.ColumnElement[Any]:
    """*job_ids* as one array bind, however many there are."""
    return sa.any_(sa.literal(sorted(set(job_ids)), sa.ARRAY(sa.Uuid)))


async def _shown(
    session: AsyncSession, job_ids: Collection[UUID]
) -> dict[UUID, set[tuple[str, ...]]]:
    """What each stored row of *job_ids* shows: its viewer keys (not `FILTER_KEYS`),
    the trials whose reward its row and parts hold, and where its preference sits."""
    bound = RunListRow.job_id == job_ids_bound(job_ids)
    rewards = sa.func.jsonb_object_keys(RunListRow.row["trial_rewards"])
    part_rewards = sa.func.jsonb_object_keys(RunListPart.body["trial_rewards"])
    redirected = sa.exists().where(
        RunListPart.job_id == RunListRow.job_id,
        RunListPart.body.has_key("human_preference"),
    )
    queries: list[sa.Select[Any]] = [
        sa.select(RunListKey.job_id, sa.literal("key"), RunListKey.key).where(
            RunListKey.job_id == job_ids_bound(job_ids),
            ~sa.or_(*(RunListKey.key.startswith(key) for key in FILTER_KEYS)),
        ),
        sa.select(RunListRow.job_id, sa.literal("reward"), rewards).where(bound),
        # A part holding a preference replaces the row's, as a regrade's does once its
        # source is hidden, so that swap drops this token and a new vote never does.
        sa.select(RunListRow.job_id, sa.literal("preference"), sa.literal("")).where(
            bound,
            RunListRow.row["human_preference"].as_string().is_not(None),
            ~redirected,
        ),
        sa.select(
            RunListPart.job_id,
            sa.literal("part"),
            sa.func.concat_ws(" ", RunListPart.part, RunListPart.key, part_rewards),
        ).where(RunListPart.job_id == job_ids_bound(job_ids)),
        sa.select(
            RunListPart.job_id,
            sa.literal("part preference"),
            sa.func.concat_ws(" ", RunListPart.part, RunListPart.key),
        ).where(
            RunListPart.job_id == job_ids_bound(job_ids),
            RunListPart.body.has_key("human_preference"),
        ),
    ]
    shown: dict[UUID, set[tuple[str, ...]]] = {}
    for query in queries:
        for job_id, kind, value in await session.execute(query):
            shown.setdefault(job_id, set()).add((kind, value))
    return shown


async def store_with_floors(
    session: AsyncSession,
    job_ids: Collection[UUID],
    store: Store,
    previous_keys: Mapping[UUID, Iterable[str]] | None = None,
) -> None:
    """Store the runs with *store*, flooring each whose rewritten row stopped showing a
    key, reward or preference its old row showed, under every key that old row held."""
    # Read after `_answer`'s lock, not `now()`: a pass that waited on the lock must not
    # stamp its rows and floors before the rows the lock's last holder committed.
    at = await session.scalar(sa.select(sa.func.clock_timestamp()))
    before = await _shown(session, job_ids)
    for job_id, keys in (previous_keys or {}).items():
        before.setdefault(job_id, set()).update(
            ("key", key) for key in keys if not key.startswith(FILTER_KEYS)
        )
    await store(session, job_ids, at)
    after = await _shown(session, job_ids)
    floors = [
        {"job_id": job_id, "key": value, "floor_at": at}
        for job_id, old in before.items()
        if old - after.get(job_id, set())
        for kind, value in old
        if kind == "key"
    ]
    if floors:
        statement = insert(RunListFloor)
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=[RunListFloor.job_id, RunListFloor.key],
                set_={"floor_at": statement.excluded.floor_at},
            ),
            floors,
        )
