"""A published benchmark's close follows its carried tile past a join that holds the
campaign, and that join's claim then takes the reopened tile."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_custom_benchmark_rounds_api import OWNER
from test_transaction_lock_order import ADMIN, _deadlocks, _graded_world

from ge_api.db.tables import CampaignTask, CustomBenchmark, CustomBenchmarkTask, Task
from ge_api.services import campaigns
from ge_api.services.benchmark_publishing import set_published
from ge_api.services.campaigns import CampaignSource
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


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
    async with factory() as seed:
        # A carried tile as a convert writes it, on a trial that only a published
        # benchmark shares: its task is private and the campaign's benchmark is not.
        await seed.execute(
            sa.update(CampaignTask)
            .where(*keys)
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
        holder_id = holder.benchmark_id
        await seed.commit()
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
