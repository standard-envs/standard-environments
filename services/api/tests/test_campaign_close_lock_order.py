"""A published benchmark's close follows its carried tile in one lock order:
campaigns by id in one pass, then tiles; a join's claim then takes the reopened tile."""

import asyncio
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_custom_benchmark_rounds_api import OWNER
from test_live_run_group_retry_writes import _campaign_row
from test_transaction_lock_order import ADMIN, _deadlocks, _graded_world

from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    Task,
)
from ge_api.services import campaigns
from ge_api.services.benchmark_publishing import set_published
from ge_api.services.campaigns import CampaignSource
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role

CAMPAIGN_LOCK = re.compile(
    r"^SELECT campaigns\.campaign_id FROM campaigns WHERE .* "
    r"(FOR (?:UPDATE|NO KEY UPDATE|KEY SHARE))$"
)
TILE_LOCK = re.compile(
    r"^SELECT campaign_tasks\.task_id FROM campaign_tasks WHERE .* FOR UPDATE$"
)


async def _shared_carry(
    factory, world, *, own_campaign: bool
) -> tuple[UUID, UUID | None]:
    """Make *world*'s tile a carry that only a new published benchmark's membership
    keeps counting; returns it and, with *own_campaign*, its own live campaign."""
    async with factory() as seed:
        # A carried tile as a convert writes it, on a trial that only a published
        # benchmark shares: its task is private and the campaign's benchmark is not.
        await seed.execute(
            sa.update(CampaignTask)
            .where(
                CampaignTask.campaign_id == world.campaign.campaign_id,
                CampaignTask.task_id == world.t1.task_id,
            )
            .values(
                state="finished",
                group_id=None,
                claimed_at=None,
                job_id=world.j1.job_id,
                trial_id=world.tr.trial_id,
            )
        )
        await seed.execute(
            sa.update(Task)
            .where(Task.task_id == world.t1.task_id)
            .values(visibility=TaskVisibility.PRIVATE)
        )
        holder = CustomBenchmark(
            owner_id=OWNER,
            name=f"holder-{uuid4().hex}",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
            visibility="public",
            published_at=datetime.now(UTC),
            published_by=OWNER,
        )
        seed.add(holder)
        await seed.flush()
        seed.add(
            CustomBenchmarkTask(
                benchmark_id=holder.benchmark_id,
                ordinal=0,
                task_id=world.t1.task_id,
                task_digest=world.t1.digest,
            )
        )
        own = Campaign(**_campaign_row(holder)) if own_campaign else None
        if own is not None:
            seed.add(own)
        holder_id = holder.benchmark_id
        await seed.commit()
    return holder_id, own.campaign_id if own is not None else None


@contextmanager
def _statements(engine) -> Iterator[list[tuple[str, tuple]]]:
    """Every statement with its parameters that *engine* runs inside the block."""
    seen: list[tuple[str, tuple]] = []

    def record(_conn, _cursor, statement, parameters, *_rest) -> None:
        """Keep one statement, on one line, with its parameters."""
        seen.append((" ".join(statement.split()), parameters))

    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)


def _lock_events(seen) -> list[tuple[str, str, list[UUID]]]:
    """The campaign and tile lock statements in order, as (kind, mode, campaign ids)."""
    events = []
    for statement, parameters in seen:
        if match := CAMPAIGN_LOCK.match(statement):
            array = next(p for p in parameters if isinstance(p, list | tuple))
            events.append(("campaign", match[1], [UUID(str(i)) for i in array]))
        elif TILE_LOCK.match(statement):
            events.append(("tile", "FOR UPDATE", []))
    return events


@pytest.mark.parametrize("own_campaign", [True, False])
async def test_a_close_locks_its_campaigns_in_one_sorted_pass_before_any_tile(
    isolated_engine, own_campaign
):
    """A close with a live campaign of its own locks it and the touched one in one
    FOR UPDATE, else key-shares the touched one; no campaign is new after a tile."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    world = await _graded_world(factory)
    holder_id, own_id = await _shared_carry(factory, world, own_campaign=own_campaign)
    touched = world.campaign.campaign_id

    async with factory() as closer:
        with _statements(isolated_engine.sync_engine) as seen:
            await set_published(closer, ADMIN, holder_id, published=False)
            await closer.commit()

    events = _lock_events(seen)
    kinds = [kind for kind, _, _ in events]
    assert "tile" in kinds, events
    first_tile = kinds.index("tile")
    before, after = events[:first_tile], events[first_tile:]
    ids = [touched] if own_id is None else [touched, own_id]
    mode = "FOR KEY SHARE" if own_id is None else "FOR UPDATE"
    assert before == [("campaign", mode, sorted(ids))]
    held = {i for _, _, locked in before for i in locked}
    assert all(set(locked) <= held for kind, _, locked in after if kind == "campaign")


async def test_a_close_follow_passes_a_joins_hold_and_the_join_claims_the_tile(
    isolated_engine,
):
    """The follow key-shares the campaign, locks the tile, then recounts without FOR
    UPDATE, so a join's hold never stops it and the join claims the reopened tile."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    world = await _graded_world(factory)
    campaign = world.campaign
    keys = (
        CampaignTask.campaign_id == campaign.campaign_id,
        CampaignTask.task_id == world.t1.task_id,
    )
    holder_id, _ = await _shared_carry(factory, world, own_campaign=False)
    join: Any = SimpleNamespace(
        campaign_id=campaign.campaign_id,
        source=CampaignSource(custom_benchmark_id=campaign.custom_benchmark_id),
        key="k",
        from_ordinal=0,
        to_ordinal=10,
        max_tasks=None,
        only=None,
        first=frozenset(),
    )
    reached, release = asyncio.Event(), asyncio.Event()
    with _deadlocks(isolated_engine) as deadlocks:
        async with factory() as joiner, factory() as closer:

            async def joining():
                """Hold the campaign's key share, wait, then claim its open tasks."""
                await campaigns._hold_open(joiner, join)
                reached.set()
                await release.wait()
                claimed, _, _ = await campaigns._claim(
                    joiner, join, Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
                )
                await joiner.commit()
                return claimed

            async def closing() -> None:
                """An admin's unpublish of the benchmark that shares the trial."""
                await set_published(closer, ADMIN, holder_id, published=False)
                await closer.commit()

            holding = asyncio.create_task(joining())
            try:
                await asyncio.wait_for(reached.wait(), 20)
                # A close that waited out the join's key share would time out here.
                await asyncio.wait_for(closing(), 30)
                release.set()
                claimed = await asyncio.wait_for(holding, 30)
            finally:
                release.set()
                if not holding.done():
                    holding.cancel()
                await asyncio.gather(holding, return_exceptions=True)
        assert not deadlocks, deadlocks
    async with factory() as check:
        tile = await check.scalar(sa.select(CampaignTask).where(*keys))
    assert claimed == [(world.t1.task_id, 0)]
    assert tile is not None
    assert (tile.state, tile.contributor_user_id, tile.trial_id) == (
        "claimed",
        OWNER,
        None,
    )
