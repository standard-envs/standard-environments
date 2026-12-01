"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from uuid import UUID

import pytest
import sqlalchemy as sa
from campaign_cells_support import (
    FINISHED,
    _cells,
    _grading,
    _land,
    _plain_job,
    _trial,
)
from campaign_reconcile_support import _hand_back
from campaigns_api_support import ADMIN, _bench, _other_run, _start
from run_groups_api_support import USER
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_round_completion_api import OTHER
from transaction_lock_order_support import _deadlocks, _waits_on_a_lock

from ge_api.db import session as db_session
from ge_api.db.tables import (
    Campaign,
    CampaignFollowAsk,
    Contributor,
    JobSubmission,
    Trial,
    User,
    UserCapability,
)
from ge_api.db.tables.catalog import EnvironmentImage
from ge_api.deps import get_session
from ge_api.services import (
    campaign_cells,
    campaign_reconcile,
)
from ge_api.services.campaign_reconcile import reconcile_campaigns
from ge_api.testing import drain_score_queue
from ge_core.harbor.scaffold import DEFAULT_AGENT_IMAGE, DEFAULT_VERIFIER_IMAGE
from ge_core.models.catalog import ImageDigestSource, ImageOrigin
from ge_core.models.sandbox_images import CENTRAL_REPOSITORY
from ge_core.models.user import Capability, ContributorStatus
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus


async def _committed_sessions(
    api_app, isolated_engine, monkeypatch
) -> async_sessionmaker[AsyncSession]:
    """Wire `api_app` onto committed `isolated_engine` sessions with base fixtures."""
    factory = async_sessionmaker(
        isolated_engine,
        expire_on_commit=False,
        autoflush=db_session.SESSION_AUTOFLUSH,
    )
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    async with factory() as setup:
        setup.add_all(
            [
                User(
                    user_id=USER,
                    role=Role.CONTRIBUTOR,
                    display_name="Dev Contributor",
                ),
                User(
                    user_id=OTHER,
                    role=Role.CONTRIBUTOR,
                    display_name="Dev Reviewer",
                ),
                User(user_id=ADMIN, role=Role.ADMIN, display_name="Dev Admin"),
            ]
        )
        await setup.flush()
        setup.add(UserCapability(user_id=OTHER, capability=Capability.CAN_REVIEW))
        setup.add_all(
            [
                Contributor(
                    user_id=USER,
                    handle="dev-contributor",
                    status=ContributorStatus.ACTIVE,
                ),
                Contributor(
                    user_id=OTHER,
                    handle="dev-reviewer",
                    status=ContributorStatus.CORE,
                ),
            ]
        )
        for index, reference in enumerate(
            ("python:3.12-slim", DEFAULT_AGENT_IMAGE, DEFAULT_VERIFIER_IMAGE)
        ):
            name, tag = reference.rsplit(":", 1)
            setup.add(
                EnvironmentImage(
                    reference=reference,
                    repository=f"{CENTRAL_REPOSITORY}/{name.rsplit('/', 1)[-1]}",
                    tag=tag,
                    registry_host=CENTRAL_REPOSITORY.split("/", 1)[0],
                    resolved_digest="sha256:" + str(5 + index) * 64,
                    digest_source=ImageDigestSource.REGISTRY_DIGEST,
                    image_origin=ImageOrigin.PLATFORM,
                )
            )
        await setup.commit()
    return factory


async def _open_with_returned(client, sessions, fake_catalogs, attempts: int = 1):
    """An open campaign whose first claimed task was handed back: the start, that
    task's `(job_id, task_id)` copied before the hand-back, and a second run."""
    async with sessions() as setup:
        dataset_id, run = await _bench(client, setup, fake_catalogs, count=3)
        await setup.commit()
    run = {**run, "n_attempts": attempts}
    started = await _start(client, dataset_id, run, last=1)
    async with sessions() as setup:
        await setup.execute(
            sa.update(Campaign)
            .where(Campaign.campaign_id == UUID(started["campaign_id"]))
            .values(status="open", fired_at=sa.func.now())
        )
        await setup.commit()
        cells = await _cells(setup, started["campaign_id"])
        # The hand-back clears the tile's job on this same object, so copy it first.
        first = (cells[0].job_id, cells[0].task_id)
        await _hand_back(setup, started, ordinal=0, last_failure="failed")
        join_run = await _other_run(client, setup, run)
        await setup.commit()
    return started, first, join_run


async def _outside_score_owed_to_the_sweep(session, monkeypatch, job, **score):
    """Commit the outside score and its ask after the follow fails."""
    follow = campaign_cells.follow_jobs

    async def fail_outside(session, job_ids, *args, **kwargs):
        """Fail only this score's follow so its savepoint rolls back."""
        if job.job_id in job_ids:
            raise RuntimeError("outside-score follow failed")
        return await follow(session, job_ids, *args, **kwargs)

    with monkeypatch.context() as failed:
        failed.setattr(campaign_cells, "follow_jobs", fail_outside)
        trial = await _land(session, job, **score)
    assert await session.scalar(
        sa.select(sa.exists().where(CampaignFollowAsk.job_ids.contains([job.job_id])))
    )
    return trial


async def _drain_against_a_paused_sweep(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch, caplog, own_tile_0
):
    """A sweep pauses after restoring tile 1 while a drain regrades tile 1, and with
    *own_tile_0* first scores tile 0 for its own group; the drain waits on tile 1."""
    sessions = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    started, (first_job, first_task), _ = await _open_with_returned(
        client, sessions, fake_catalogs
    )
    async with sessions() as setup:
        [_, second] = await _cells(setup, started["campaign_id"])
        own_job = await setup.get(JobSubmission, second.job_id)
        assert own_job is not None
        own = await _land(setup, own_job, reward=0.25)
        await _hand_back(setup, started, ordinal=1, last_failure="failed")
        outsider = await _plain_job(setup, first_task)
        await _outside_score_owed_to_the_sweep(
            setup, monkeypatch, outsider, reward=0.4, at=FINISHED - timedelta(hours=1)
        )
        await drain_score_queue(setup, rebuild=False)
        await setup.commit()

    caplog.clear()
    reached, release = asyncio.Event(), asyncio.Event()
    original = campaign_reconcile.readopt_open_returned

    async def paused(session, *args):
        """Hold the sweep right after its restore locked tile 1."""
        restored = await original(session, *args)
        reached.set()
        await release.wait()
        return restored

    monkeypatch.setattr(campaign_reconcile, "readopt_open_returned", paused)
    with (
        _deadlocks(isolated_engine) as deadlocks,
        caplog.at_level(logging.WARNING, logger=campaign_cells.__name__),
    ):
        async with sessions() as sweeper, sessions() as drainer:

            async def drain() -> tuple[Trial | None, JobSubmission]:
                """Tile 1's finished regrade, after tile 0's own score if asked."""
                scored = await drainer.get(JobSubmission, own_job.job_id)
                assert scored is not None
                mine = None
                if own_tile_0:
                    job = await drainer.get(JobSubmission, first_job)
                    assert job is not None
                    mine = await _trial(drainer, job, reward=0.8)
                regrade = await _grading(drainer, scored, own)
                await _trial(drainer, regrade, reward=0.3)
                regrade.status = regrade.terminal_status = RunStatus.SUCCEEDED
                await drain_score_queue(drainer, rebuild=False)
                await drainer.commit()
                return mine, regrade

            sweeping = asyncio.create_task(reconcile_campaigns(sweeper))
            try:
                await asyncio.wait_for(reached.wait(), 30)
                async with sessions() as observer:
                    # The drain waits on the sweep's lock on tile 1.
                    draining = asyncio.create_task(drain())
                    try:
                        await _waits_on_a_lock(observer, draining)
                    finally:
                        release.set()
                swept, drained = await asyncio.wait_for(
                    asyncio.gather(sweeping, draining, return_exceptions=True), 60
                )
            finally:
                release.set()
    assert not deadlocks, deadlocks
    assert not isinstance(swept, BaseException), swept
    assert not isinstance(drained, BaseException), drained
    # A follow that fails is logged and dropped, so a clean log is part of the result.
    assert "campaign cells failed" not in caplog.text, caplog.text
    async with sessions() as check:
        [kept, restored] = await _cells(check, started["campaign_id"])
    mine, regrade = drained
    assert (restored.state, restored.group_id) == (
        "finished",
        UUID(started["group_id"]),
    )
    assert (restored.job_id, restored.reward) == (regrade.job_id, pytest.approx(0.3))
    return started, kept, mine


async def _finishes_or_waits(observer, pending: asyncio.Task) -> None:
    """Return once *pending* has finished or waits in PostgreSQL on a lock."""
    for _ in range(500):
        if pending.done():
            return
        waiting = await observer.scalar(
            sa.text(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
        )
        # A new transaction reads a fresh activity snapshot.
        await observer.rollback()
        if waiting:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the carry neither finished nor waited on a lock")
