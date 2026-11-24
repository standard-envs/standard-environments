"""Expiry and launch refusal use the claim generation that owns the work."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from uuid import UUID

import pytest
import sqlalchemy as sa
from run_groups_api_support import USER, _children
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_campaign_cells import _cells, _land, _plain_job
from test_campaign_reconcile import _stray_claim
from test_campaign_returned_scores import _committed_sessions
from test_campaigns_api import _bench, _other_run, _range, _start
from test_campaigns_custom_api import _community, _push_fix
from test_campaigns_custom_api import _start as _start_community
from test_round_completion_api import OTHER
from test_transaction_lock_order import _cross, _deadlocks

from ge_api.db.clock import database_now
from ge_api.db.tables import Campaign, CampaignTask, CanonicalDatasetTask, RunGroup
from ge_api.routers import campaigns as campaigns_router
from ge_api.services import campaign_expiry, campaign_reconcile, campaigns
from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
from ge_api.services.worker_wakes import LIVE_CHANNEL, WorkerWakes
from ge_api.testing import as_user, statement_log
from ge_core.ports.identity import Principal, Role


@pytest.fixture
async def library_campaign(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch
):
    """A committed three-tile Library campaign with the starter's first pledge."""
    factory = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    async with factory() as seed:
        dataset, run = await _bench(client, seed, fake_catalogs, count=3)
        await seed.commit()
    return factory, await _start(client, dataset, run, last=0), run


async def _expiry_listener(isolated_engine, monkeypatch):
    """Connect the real PostgreSQL listener for the expiry consumer."""
    wakes = WorkerWakes()
    monkeypatch.setattr(campaign_expiry, "worker_wakes", wakes)
    listener = TaskShareAuthorizationListener(
        isolated_engine.url.render_as_string(hide_password=False),
        channels={LIVE_CHANNEL: wakes.receive},
        on_reconnect=(wakes.resync,),
        on_disconnect=(wakes.disconnect,),
    )
    await listener.start()
    assert listener.connected
    wakes.resync()
    return listener


async def _assert_deadline_delay(factory, delay, stamp):
    """Compare a wait to the stored stamp and the database clock."""
    async with factory() as session:
        now = await database_now(session)
    expected = (stamp + campaign_expiry.ABANDONED_AFTER - now).total_seconds()
    assert delay == pytest.approx(expected, abs=2)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["library", "community_repoint"])
async def test_expiry_with_outside_adoption_commits_while_a_join_waits(
    source, client, api_app, isolated_engine, fake_catalogs, tmp_path, monkeypatch
) -> None:
    """A join waiting on its stale claim resumes after expiry commits the carry."""
    factory = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    async with factory() as seed:
        if source == "library":
            dataset, run = await _bench(client, seed, fake_catalogs, count=3)
            await seed.commit()
            started = await _start(client, dataset, run, last=0)
            ordinal = await _stray_claim(seed, started, age=timedelta(minutes=16))
            tile = next(
                t
                for t in await _cells(seed, started["campaign_id"])
                if t.ordinal == ordinal
            )
            old_task = task_id = tile.task_id
            tile.return_count = 1
            job = await _plain_job(seed, task_id)
        else:
            benchmark, run, tasks = await _community(
                client, seed, fake_catalogs, count=3
            )
            started = await _start_community(client, benchmark, run, last=0)
            ordinal, old_task = 1, tasks[1]
            tile = await seed.get_one(
                CampaignTask, (UUID(started["campaign_id"]), old_task)
            )
            tile.state = "claimed"
            tile.contributor_user_id = USER
            tile.contributor_ref = "old-claim"
            tile.join_key = "stray"
            tile.claimed_at = await database_now(seed) - timedelta(minutes=16)
            tile.return_count = 1
            await seed.commit()
            task_id = await _push_fix(client, seed, tmp_path, old_task)
            assert task_id != old_task
            await seed.refresh(tile)
            assert (tile.task_id, tile.ordinal, tile.state) == (
                old_task,
                ordinal,
                "claimed",
            )
            scored_run = await client.post(
                "/run-groups",
                json={
                    "custom_benchmark_id": benchmark,
                    "idempotency_key": "outside-score-on-repoint",
                    "selection": {"mode": "subset", "task_ids": [str(task_id)]},
                    "run": run,
                },
                headers=as_user(USER),
            )
            assert scored_run.status_code == 202, scored_run.text
            [job] = await _children(seed, scored_run)
        trial = await _land(seed, job, reward=0.75)
    campaign_id = UUID(started["campaign_id"])

    adopted, release = asyncio.Event(), asyncio.Event()
    adopt = campaign_expiry.adopt_scored

    async def pause_carry(*args, **kwargs):
        """Keep the real carry's tile lock until the competing join waits on it."""
        result = await adopt(*args, **kwargs)
        adopted.set()
        await release.wait()
        return result

    async def launch(*args, **kwargs):
        """Fail if the join tries to launch the task covered by the carry."""
        pytest.fail("the scored tile reached launch")

    monkeypatch.setattr(campaign_expiry, "adopt_scored", pause_carry)
    with _deadlocks(isolated_engine) as deadlocks:
        async with (
            isolated_engine.connect() as connection,
            factory(bind=connection) as joining,
            factory() as expiry,
            factory() as observer,
        ):
            pid = await joining.scalar(sa.text("SELECT pg_backend_pid()"))

            async def expire():
                """Deliver the due deadline through the real expiry transaction."""
                await campaign_expiry.expire_due_campaigns(
                    expiry, await database_now(expiry)
                )

            async def join():
                """Resume the old key while the uncommitted carry owns its tile."""
                with pytest.raises(campaigns.CampaignRefused, match="no open task"):
                    await campaigns.join_campaign(
                        joining,
                        Principal(user_id=USER, role=Role.CONTRIBUTOR),
                        campaign_id,
                        campaigns.CampaignJoinRequest.model_validate(
                            _range(run, ordinal, ordinal, "stray")
                        ),
                        launch=launch,
                    )

            await _cross(expire, join, adopted, release, observer, pid)
            assert not deadlocks, deadlocks
            after = await observer.get(CampaignTask, (campaign_id, task_id))
            assert after is not None
            assert (after.ordinal, after.state, after.trial_id) == (
                ordinal,
                "finished",
                trial.trial_id,
            )
            if old_task != task_id:
                assert await observer.get(CampaignTask, (campaign_id, old_task)) is None


@pytest.mark.asyncio
async def test_join_persists_the_database_claim_clock(
    client, library_campaign, monkeypatch
) -> None:
    """Persist the database timestamp on the claim bound by a real join."""
    factory, started, run = library_campaign
    campaign_id = started["campaign_id"]
    async with factory() as seed:
        other = await _other_run(client, seed, run)
        stamp = await database_now(seed) + timedelta(hours=1)
        await seed.commit()

    async def offset_database_clock(session):
        """Give the claim a database time distinct from the application clock."""
        return stamp

    monkeypatch.setattr(campaigns, "database_now", offset_database_clock)
    response = await client.post(
        f"/campaigns/{campaign_id}/joins",
        json=_range(other, 1, 1, "db-clock-claim"),
        headers=as_user(OTHER),
    )
    assert response.status_code == 202, response.text
    async with factory() as check:
        claim = next(
            cell for cell in await _cells(check, campaign_id) if cell.ordinal == 1
        )
        assert claim.group_id is not None
        assert claim.claimed_at == stamp, "claim should use the database timestamp"


@pytest.mark.asyncio
async def test_expired_join_refusal_preserves_a_new_claim_with_the_same_key(
    client, library_campaign, monkeypatch
) -> None:
    """An old launch's refusal releases only the generation it acquired."""
    factory, started, run = library_campaign
    campaign_id = UUID(started["campaign_id"])
    async with factory() as seed:
        other = await _other_run(client, seed, run)
        await seed.commit()

    old_paused, new_paused = asyncio.Event(), asyncio.Event()
    refuse_old, resume_new = asyncio.Event(), asyncio.Event()
    original = campaigns_router.submit_group

    async def pause_launch(*args, **kwargs):
        """Pause both launches after their respective claims commit."""
        if not old_paused.is_set():
            old_paused.set()
            await refuse_old.wait()
            raise campaigns.CampaignRefused("the old launch was refused")
        new_paused.set()
        await resume_new.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(campaigns_router, "submit_group", pause_launch)
    key = "repeat-after-expiry"

    async def join():
        """Repeat the same contributor, task and idempotency key."""
        return await client.post(
            f"/campaigns/{campaign_id}/joins",
            json=_range(other, 1, 1, key),
            headers=as_user(OTHER),
        )

    old = asyncio.create_task(join())
    new = None
    try:
        await asyncio.wait_for(old_paused.wait(), 30)
        async with factory() as sweep:
            old_claim = next(
                cell
                for cell in await _cells(sweep, str(campaign_id))
                if cell.ordinal == 1
            )
            assert old_claim.claimed_at is not None
            due = old_claim.claimed_at + campaign_reconcile.ABANDONED_AFTER

            async def expired_clock(session):
                """Let the real sweep observe the old claim past its deadline."""
                return due + timedelta(seconds=1)

            with monkeypatch.context() as clock:
                clock.setattr(campaign_reconcile, "database_now", expired_clock)
                await campaign_reconcile.reconcile_campaigns(sweep)

        new = asyncio.create_task(join())
        await asyncio.wait_for(new_paused.wait(), 30)
        async with factory() as check:
            new_claim = next(
                cell
                for cell in await _cells(check, str(campaign_id))
                if cell.ordinal == 1
            )
            assert new_claim.claimed_at != old_claim.claimed_at
            assert (new_claim.state, new_claim.join_key) == ("claimed", key)

        refuse_old.set()
        refused = await asyncio.wait_for(old, 30)
        assert refused.status_code == 409, refused.text
        async with factory() as check:
            after = next(
                cell
                for cell in await _cells(check, str(campaign_id))
                if cell.ordinal == 1
            )
            assert (after.state, after.claimed_at) == ("claimed", new_claim.claimed_at)

        resume_new.set()
        accepted = await asyncio.wait_for(new, 30)
        assert accepted.status_code == 202, accepted.text
        async with factory() as check:
            groups = await check.scalars(
                sa.select(RunGroup.group_id).where(
                    RunGroup.campaign_id == campaign_id,
                    RunGroup.idempotency_key
                    == campaigns.campaign_launch_key(campaign_id, key),
                )
            )
            assert groups.all() == [UUID(accepted.json()["group_id"])]
    finally:
        refuse_old.set()
        resume_new.set()
        await asyncio.gather(
            *(task for task in (old, new) if task is not None), return_exceptions=True
        )


@pytest.mark.parametrize("kind", ["start", "claim"])
async def test_committed_deadline_wakes_idle_control_and_expires_without_sweep(
    kind, library_campaign, isolated_engine, monkeypatch
) -> None:
    """A committed deadline arms a one-shot wait and an idle consumer reads nothing."""
    factory, started, _run = library_campaign
    async with factory() as check:
        source = await check.get_one(Campaign, UUID(started["campaign_id"]))

    listener = await _expiry_listener(isolated_engine, monkeypatch)
    stop, advance = asyncio.Event(), asyncio.Event()
    waits: asyncio.Queue[float | None] = asyncio.Queue()
    real_wait = campaign_expiry.wait_for_change
    at_deadline: datetime | None = None

    async def clock(session):
        """Advance only the worker's due cutoff, after it arms the real delay."""
        return at_deadline or await database_now(session)

    async def wait(changed, stop, delay):
        """Expose the idle or armed boundary and deliver one virtual deadline."""
        waits.put_nowait(delay)
        if delay is None:
            await real_wait(changed, stop, delay)
        else:
            await advance.wait()

    monkeypatch.setattr(campaign_expiry, "database_now", clock)
    monkeypatch.setattr(campaign_expiry, "wait_for_change", wait)
    worker = asyncio.create_task(campaign_expiry.campaign_expiries(factory, stop))
    try:
        assert await asyncio.wait_for(waits.get(), 4) is None
        async with (
            isolated_engine.connect() as connection,
            factory(bind=connection) as statements,
        ):
            with statement_log(statements) as sql:
                await asyncio.sleep(0.05)
            assert sql == []

        async with factory() as writer:
            if kind == "start":
                abandoned = Campaign(
                    dataset_id=source.dataset_id,
                    started_by=USER,
                    status="starting",
                    setup={},
                    harness=source.harness,
                    harness_version=source.harness_version,
                    provider=source.provider,
                    model="interrupted-reservation",
                    task_total=source.task_total,
                    created_at=await database_now(writer) - timedelta(minutes=5),
                )
                writer.add(abandoned)
                await writer.flush()
                campaign_id, stamp = abandoned.campaign_id, abandoned.created_at
                await writer.commit()
            else:
                campaign_id = source.campaign_id
                ordinal = await _stray_claim(writer, started, age=timedelta(minutes=5))
                tile = await writer.scalar(
                    sa.select(CampaignTask).where(
                        CampaignTask.campaign_id == campaign_id,
                        CampaignTask.ordinal == ordinal,
                    )
                )
                assert tile is not None and tile.claimed_at is not None
                task_id, stamp = tile.task_id, tile.claimed_at

        delay = await asyncio.wait_for(waits.get(), 4)
        await _assert_deadline_delay(factory, delay, stamp)
        stop.set()
        advance.set()
        await asyncio.wait_for(worker, 4)
        stop, advance = asyncio.Event(), asyncio.Event()
        worker = asyncio.create_task(campaign_expiry.campaign_expiries(factory, stop))
        restarted_delay = await asyncio.wait_for(waits.get(), 4)
        await _assert_deadline_delay(factory, restarted_delay, stamp)
        at_deadline = stamp + campaign_expiry.ABANDONED_AFTER
        advance.set()
        assert await asyncio.wait_for(waits.get(), 4) is None
        async with factory() as check:
            if kind == "start":
                assert await check.get(Campaign, campaign_id) is None
            else:
                reopened = await check.get_one(CampaignTask, (campaign_id, task_id))
                assert (reopened.state, reopened.join_key, reopened.claimed_at) == (
                    "open",
                    None,
                    None,
                )
    finally:
        stop.set()
        advance.set()
        await asyncio.wait_for(worker, 4)
        await listener.close()


async def test_two_control_workers_expire_the_same_claim_once(
    library_campaign, isolated_engine, monkeypatch
) -> None:
    """A second worker that saw the same generation skips it under the tile lock."""
    factory, started, _run = library_campaign
    campaign_id = UUID(started["campaign_id"])
    async with factory() as seed:
        ordinal = await _stray_claim(
            seed, started, age=campaign_expiry.ABANDONED_AFTER + timedelta(seconds=1)
        )
        now = await database_now(seed)

    both_read = asyncio.Event()
    original = campaign_expiry._expire_claims
    seen = 0

    async def expire(session, campaign, stamps, now, *, settle):
        """Hold both passes after the unlocked deadline selection."""
        nonlocal seen
        seen += 1
        if seen == 2:
            both_read.set()
        await asyncio.wait_for(both_read.wait(), 4)
        await original(session, campaign, stamps, now, settle=settle)

    monkeypatch.setattr(campaign_expiry, "_expire_claims", expire)
    async with (
        isolated_engine.connect() as connection,
        factory(bind=connection) as first,
        factory() as second,
    ):
        with statement_log(first) as sql:
            await asyncio.wait_for(
                asyncio.gather(
                    campaign_expiry.expire_due_campaigns(first, now),
                    campaign_expiry.expire_due_campaigns(second, now),
                ),
                10,
            )
    writes = [query for query in sql if query.startswith("UPDATE campaign_tasks SET")]
    assert len(writes) == 1
    async with factory() as check:
        row = next(
            cell
            for cell in await _cells(check, str(campaign_id))
            if cell.ordinal == ordinal
        )
        assert (row.state, row.claimed_at) == ("open", None)


async def test_a_bind_after_deadline_selection_keeps_its_pledge(
    client, library_campaign, monkeypatch
) -> None:
    """Bind commits while expiry holds an old snapshot, before expiry locks the tile."""
    factory, started, run = library_campaign
    campaign_id = UUID(started["campaign_id"])
    async with factory() as seed:
        ordinal = await _stray_claim(
            seed, started, age=campaign_expiry.ABANDONED_AFTER + timedelta(seconds=1)
        )
        now = await database_now(seed)

    selected, proceed = asyncio.Event(), asyncio.Event()
    original = campaign_expiry._expire_claims

    async def pause(*args, **kwargs):
        """Pause the real expiry after selection and before any locks."""
        selected.set()
        await proceed.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(campaign_expiry, "_expire_claims", pause)
    async with factory() as expiry:
        expiring = asyncio.create_task(
            campaign_expiry.expire_due_campaigns(expiry, now)
        )
        try:
            await asyncio.wait_for(selected.wait(), 4)
            accepted = await client.post(
                f"/campaigns/{campaign_id}/joins",
                json=_range(run, ordinal, ordinal, "stray"),
                headers=as_user(USER),
            )
            assert accepted.status_code == 202, accepted.text
        finally:
            proceed.set()
            await asyncio.wait_for(expiring, 4)
    async with factory() as check:
        row = next(
            cell
            for cell in await _cells(check, str(campaign_id))
            if cell.ordinal == ordinal
        )
        assert row.group_id == UUID(accepted.json()["group_id"])


async def test_activation_after_deadline_selection_keeps_its_campaign(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch
) -> None:
    """Activation recounts a swept starter before stale expiry can lock it."""
    factory = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    async with factory() as seed:
        dataset_id, run = await _bench(client, seed, fake_catalogs, count=3)
        await seed.commit()

    claim_reached, claim_now = asyncio.Event(), asyncio.Event()
    selected, expire_now = asyncio.Event(), asyncio.Event()
    claim_launch = campaigns._claim_launch_bind
    expire = campaign_expiry._expire_start

    async def pause_before_claim(*args, **kwargs):
        """Leave the reservation visible while the sweep repairs a carried tile."""
        claim_reached.set()
        await claim_now.wait()
        return await claim_launch(*args, **kwargs)

    async def expire_selected(*args, **kwargs):
        """Let the already-selected start activate before expiry gets its lock."""
        selected.set()
        await expire_now.wait()
        return await expire(*args, **kwargs)

    monkeypatch.setattr(campaigns, "_claim_launch_bind", pause_before_claim)
    monkeypatch.setattr(campaign_expiry, "_expire_start", expire_selected)
    starting = asyncio.create_task(_start(client, dataset_id, run, last=2))
    expiring = None
    async with factory() as expiry:
        try:
            await asyncio.wait_for(claim_reached.wait(), 4)
            async with factory() as sweep:
                provisional = (
                    await sweep.scalars(
                        sa.select(Campaign).where(Campaign.status == "starting")
                    )
                ).one()
                member = await sweep.get_one(
                    CanonicalDatasetTask, (UUID(dataset_id), 1)
                )
                carry = CampaignTask(
                    campaign_id=provisional.campaign_id,
                    task_id=member.task_id,
                    ordinal=member.ordinal,
                    task_name=member.harbor_name,
                    state="finished",
                    contributor_user_id=USER,
                    contributor_ref="carried",
                    reward=0.5,
                    finished_at=provisional.created_at,
                )
                sweep.add(carry)
                await sweep.commit()
                await campaign_reconcile.reconcile_campaigns(sweep)
                await sweep.refresh(carry)
                assert carry.state == "open"
            expiring = asyncio.create_task(
                campaign_expiry.expire_due_campaigns(
                    expiry, provisional.created_at + campaign_expiry.ABANDONED_AFTER
                )
            )
            await asyncio.wait_for(selected.wait(), 4)
            claim_now.set()
            started = await asyncio.wait_for(starting, 8)
        finally:
            claim_now.set()
            expire_now.set()
            if expiring is not None:
                await asyncio.wait_for(expiring, 4)
            await asyncio.gather(starting, return_exceptions=True)
    async with factory() as check:
        campaign = await check.get_one(Campaign, UUID(started["campaign_id"]))
        group = await check.get_one(RunGroup, UUID(started["group_id"]))
        assert (campaign.finished_count, campaign.claimed_count, campaign.status) == (
            0,
            3,
            "open",
        )
        assert campaign.fired_at is not None
        assert group.campaign_id == campaign.campaign_id


@pytest.mark.parametrize("write", ["claim", "unlink"])
async def test_a_community_tile_update_wakes_expiry(
    write, client, api_app, isolated_engine, fake_catalogs, monkeypatch
) -> None:
    """Both claiming a pinned open tile and unlinking an old tile send a wake."""
    factory = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    async with factory() as seed:
        benchmark, run, tasks = await _community(client, seed, fake_catalogs, count=3)
        other = await _other_run(client, seed, run)
        await seed.commit()
    started = await _start_community(client, benchmark, run, last=0)
    campaign_id = UUID(started["campaign_id"])
    target = tasks[1] if write == "claim" else tasks[0]
    async with factory() as seed:
        tile = await seed.get_one(CampaignTask, (campaign_id, target))
        if write == "claim":
            assert tile.state == "open"
        else:
            assert tile.group_id is not None
            tile.claimed_at = await database_now(seed) - campaign_expiry.ABANDONED_AFTER
            await seed.commit()

    listener = await _expiry_listener(isolated_engine, monkeypatch)
    waits: asyncio.Queue[float | None] = asyncio.Queue()
    stop, release = asyncio.Event(), asyncio.Event()
    wait_for_change = campaign_expiry.wait_for_change
    submit = campaigns_router.submit_group

    async def observe(changed, stop, delay):
        """Record each result from the real deadline wait calculation."""
        waits.put_nowait(delay)
        await wait_for_change(changed, stop, delay)

    async def pause_launch(*args, **kwargs):
        """Hold the real join after its claim update commits."""
        await release.wait()
        return await submit(*args, **kwargs)

    monkeypatch.setattr(campaign_expiry, "wait_for_change", observe)
    monkeypatch.setattr(campaigns_router, "submit_group", pause_launch)
    worker = asyncio.create_task(campaign_expiry.campaign_expiries(factory, stop))
    joining = None
    try:
        assert await asyncio.wait_for(waits.get(), 4) is None
        if write == "claim":
            joining = asyncio.create_task(
                client.post(
                    f"/campaigns/{campaign_id}/joins",
                    json=_range(other, 1, 1, "community-expiry"),
                    headers=as_user(OTHER),
                )
            )
            delay = await asyncio.wait_for(waits.get(), 4)
            async with factory() as check:
                claimed = await check.get_one(CampaignTask, (campaign_id, target))
                assert claimed.group_id is None and claimed.claimed_at is not None
                await _assert_deadline_delay(factory, delay, claimed.claimed_at)
        else:
            async with factory() as writer:
                bound = await writer.get_one(CampaignTask, (campaign_id, target))
                bound.group_id = None
                await writer.commit()
            assert await asyncio.wait_for(waits.get(), 4) is None
            async with factory() as check:
                reopened = await check.get_one(CampaignTask, (campaign_id, target))
                assert (reopened.state, reopened.claimed_at) == ("open", None)
    finally:
        release.set()
        stop.set()
        await asyncio.wait_for(worker, 4)
        await listener.close()
        if joining is not None:
            result = await asyncio.wait_for(joining, 8)
            assert result.status_code == 202, result.text


async def test_a_later_claim_preserves_the_earlier_deadline(library_campaign) -> None:
    """When another claim arrives, the worker still selects the earliest stamp."""
    factory, started, _run = library_campaign
    async with factory() as session:
        first = await _stray_claim(session, started, age=timedelta(minutes=5))
        tile = next(
            c
            for c in await _cells(session, started["campaign_id"])
            if c.ordinal == first
        )
        await _assert_deadline_delay(
            factory, await campaign_expiry._next_delay(session), tile.claimed_at
        )
        await _stray_claim(session, started, age=timedelta(minutes=1))
        await _assert_deadline_delay(
            factory, await campaign_expiry._next_delay(session), tile.claimed_at
        )


async def test_failed_expiry_waits_for_backoff_then_retries(
    isolated_engine, monkeypatch
):
    """A transient failure rests before the very next attempt."""
    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(campaign_expiry, "worker_wakes", wakes)
    resting, release, stop = asyncio.Event(), asyncio.Event(), asyncio.Event()
    attempts = 0

    async def fail_once(session, now):
        """Fail the first pass and stop after the retry."""
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient expiry failure")
        stop.set()

    async def rest_until_released(stopped, delay):
        """Keep the failed pass in its backoff until the witness releases it."""
        assert delay == campaign_expiry.FIRST_BACKOFF_SECONDS
        resting.set()
        await release.wait()

    monkeypatch.setattr(campaign_expiry, "expire_due_campaigns", fail_once)
    monkeypatch.setattr(campaign_expiry, "rest", rest_until_released)
    worker = asyncio.create_task(
        campaign_expiry.campaign_expiries(async_sessionmaker(isolated_engine), stop)
    )
    try:
        await asyncio.wait_for(resting.wait(), 2)
        assert attempts == 1
        release.set()
        await asyncio.wait_for(stop.wait(), 2)
        assert attempts == 2
    finally:
        stop.set()
        release.set()
        await asyncio.wait_for(worker, 4)


async def test_reclaimed_tile_with_due_stamp_survives_an_old_expiry(
    library_campaign,
) -> None:
    """Even a newer claim already past the cutoff needs its own expiry selection."""
    factory, started, _run = library_campaign
    campaign_id = UUID(started["campaign_id"])
    async with factory() as expiring, factory() as reclaiming:
        ordinal = await _stray_claim(
            expiring,
            started,
            age=campaign_expiry.ABANDONED_AFTER + timedelta(seconds=5),
        )
        old = next(
            c for c in await _cells(expiring, campaign_id) if c.ordinal == ordinal
        )
        assert old.claimed_at is not None
        now = await database_now(expiring)
        stamp = old.claimed_at + timedelta(seconds=1)
        assert stamp <= now - campaign_expiry.ABANDONED_AFTER
        await reclaiming.execute(
            sa.update(CampaignTask)
            .where(
                CampaignTask.campaign_id == campaign_id,
                CampaignTask.task_id == old.task_id,
            )
            .values(claimed_at=stamp, join_key="new-generation")
        )
        await reclaiming.commit()
        await campaign_expiry._expire_claims(
            expiring, campaign_id, {old.task_id: (old.join_key, old.claimed_at)}, now
        )
        await expiring.commit()
    async with factory() as check:
        current = await check.get_one(CampaignTask, (campaign_id, old.task_id))
        assert (current.state, current.join_key, current.claimed_at) == (
            "claimed",
            "new-generation",
            stamp,
        )
