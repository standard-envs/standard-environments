"""Release floors for stored run rows: what each row shows before and after a pass, and
the floor a narrowing pass writes so a trailing replica cannot serve the old row."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Iterable
from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import RunListFloor, RunListKey, RunListPart, RunListRow
from ge_api.services.run_visibility import OPEN_BENCHMARK_KEY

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
    """What each stored row of *job_ids* shows, as `(kind, key, value)`: viewer keys
    (not `FILTER_KEYS`), rewards its row and parts hold, and its preference's place."""
    bound = RunListRow.job_id == job_ids_bound(job_ids)
    rewards = sa.func.jsonb_object_keys(RunListRow.row["trial_rewards"])
    part_rewards = sa.func.jsonb_object_keys(RunListPart.body["trial_rewards"])
    redirected = sa.exists().where(
        RunListPart.job_id == RunListRow.job_id,
        RunListPart.body.has_key("human_preference"),
    )
    none = sa.literal("")
    queries: list[sa.Select[Any]] = [
        sa.select(RunListKey.job_id, sa.literal("key"), RunListKey.key, none).where(
            RunListKey.job_id == job_ids_bound(job_ids),
            ~sa.or_(*(RunListKey.key.startswith(key) for key in FILTER_KEYS)),
        ),
        sa.select(RunListRow.job_id, sa.literal("reward"), none, rewards).where(bound),
        # A part holding a preference replaces the row's, as a regrade's does once its
        # source is hidden, so that swap drops this token and a new vote never does.
        sa.select(RunListRow.job_id, sa.literal("preference"), none, none).where(
            bound,
            RunListRow.row["human_preference"].as_string().is_not(None),
            ~redirected,
        ),
        sa.select(
            RunListPart.job_id,
            sa.literal("part"),
            RunListPart.key,
            sa.func.concat_ws(" ", RunListPart.part, part_rewards),
        ).where(RunListPart.job_id == job_ids_bound(job_ids)),
        sa.select(
            RunListPart.job_id,
            sa.literal("part preference"),
            RunListPart.key,
            RunListPart.part,
        ).where(
            RunListPart.job_id == job_ids_bound(job_ids),
            RunListPart.body.has_key("human_preference"),
        ),
    ]
    shown: dict[UUID, set[tuple[str, ...]]] = {}
    for query in queries:
        for job_id, *token in await session.execute(query):
            shown.setdefault(job_id, set()).add(tuple(token))
    return shown


async def store_with_floors(
    session: AsyncSession, job_ids: Collection[UUID], store: Store
) -> None:
    """Store the runs with *store*, flooring each whose rewritten row stopped showing a
    key, reward or preference its old row showed, under every key that old row held."""
    # Read after `_answer`'s lock, not `now()`: a pass that waited on the lock must not
    # stamp its rows and floors before the rows the lock's last holder committed.
    at = await session.scalar(sa.select(sa.func.clock_timestamp()))
    before = await _shown(session, job_ids)
    await store(session, job_ids, at)
    after = await _shown(session, job_ids)
    # Losing only `bench:open` and its parts floors no run (an unpublish would floor
    # 11,877 runs for every account, 2026-11-28): no reader's `viewer_run_keys` hold it.
    narrowed = {
        job_id: old
        for job_id, old in before.items()
        if any(
            key != OPEN_BENCHMARK_KEY for _, key, _ in old - after.get(job_id, set())
        )
    }
    floors = [
        {"job_id": job_id, "key": key, "floor_at": at}
        for job_id, old in narrowed.items()
        for kind, key, _value in old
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
