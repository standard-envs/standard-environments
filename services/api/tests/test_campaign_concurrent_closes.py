"""Concurrent withdrawals follow a shared carried tile before they commit."""

from __future__ import annotations

import asyncio
from uuid import UUID

import pytest
import sqlalchemy as sa
import test_campaigns_convert_api as convert_api
from sqlalchemy.ext.asyncio import AsyncSession
from test_campaign_closed_benchmark_follow import _held_by
from test_campaign_follow_asks import _committed
from test_campaigns_api import ADMIN
from test_transaction_lock_order import _waits_on_a_lock

from ge_api.db.tables import Campaign, CampaignTask
from ge_api.services import campaigns
from ge_api.services.benchmark_publishing import set_published
from ge_api.services.custom_benchmarks import set_member_order
from ge_core.ports.identity import Principal, Role


@pytest.mark.parametrize(
    ("first", "second"),
    [("close", "close"), ("close", "drop"), ("drop", "drop")],
)
async def test_concurrent_withdrawals_reopen_the_last_shared_carry(
    first, second, client, api_app, isolated_engine, monkeypatch, fake_catalogs
) -> None:
    """The second withdrawal waits at its own write on the shared member's stored key
    row, so it reads its candidates after the first commits; the last one reopens."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    own_api_key = convert_api._own_api_key

    async def committed_key(client, session, user):
        """Make the seeded listing visible to the conversion's own session."""
        credential_id = await own_api_key(client, session, user)
        await session.commit()
        return credential_id

    monkeypatch.setattr(convert_api, "_own_api_key", committed_key)
    async with factory() as seed:
        campaign_id, member, holders = await _held_by(client, seed, fake_catalogs, 2)
        campaign_id = UUID(str(campaign_id))
        campaign = await seed.get_one(Campaign, campaign_id, populate_existing=True)
        before = campaign.finished_count
        await seed.commit()

    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    reached = [asyncio.Event(), asyncio.Event()]
    proceed = [asyncio.Event(), asyncio.Event()]

    async def withdraw(session: AsyncSession, index: int, action: str) -> None:
        """Do the real close or member drop in its own committed transaction."""
        if action == "close":
            await set_published(session, principal, holders[index], published=False)
        else:
            await set_member_order(session, principal, holders[index], [], [member])
        await session.commit()

    async with factory() as left, factory() as right:
        read_candidates = campaigns.follow_score_candidates

        async def observe(session, *args, **kwargs):
            """Pause each withdrawal after its real candidate read has returned."""
            result = await read_candidates(session, *args, **kwargs)
            for index, withdrawing in enumerate((left, right)):
                if session is withdrawing:
                    reached[index].set()
                    await proceed[index].wait()
            return result

        monkeypatch.setattr(campaigns, "follow_score_candidates", observe)

        tasks = [asyncio.create_task(withdraw(left, 0, first))]
        try:
            await asyncio.wait_for(reached[0].wait(), 30)
            # The second withdrawal's own connection, held from here to its commit.
            backend = await right.scalar(sa.text("SELECT pg_backend_pid()"))
            tasks.append(asyncio.create_task(withdraw(right, 1, second)))
            # `refresh_task_keys` locks the member's key row in each withdrawal's write.
            async with factory() as observer:
                await _waits_on_a_lock(observer, tasks[1], backend=backend)
            assert not reached[1].is_set()
            proceed[0].set()
            await asyncio.wait_for(tasks[0], 30)
            await asyncio.wait_for(reached[1].wait(), 30)
            proceed[1].set()
            await asyncio.wait_for(tasks[1], 30)
        finally:
            for gate in proceed:
                gate.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async with factory() as check:
        tile = await check.get_one(CampaignTask, (campaign_id, member))
        assert (tile.state, tile.trial_id) == ("open", None)
        campaign = await check.get_one(Campaign, campaign_id)
        assert campaign.finished_count == before - 1
