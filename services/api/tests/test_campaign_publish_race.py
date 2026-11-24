"""Concurrent sweeps publish a campaign once and never write over a stale sort."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from uuid import UUID

import pytest
import sqlalchemy as sa
from test_campaign_cells import (
    _cells,
    _fresh_campaign,
    _land,
)
from test_campaign_reconcile import EARLIER_VERSION, OTHER_DIGEST, _community
from test_campaigns_api import _bench, _start
from test_campaigns_custom_api import _community as _custom_community
from test_campaigns_custom_api import _start as _start_custom
from test_round_completion_api import ROUND_DIGEST
from test_z_campaign_version_races import race_sessions as _race_sessions

from ge_api.db import background
from ge_api.db.tables import (
    AnalyzeBoardPart,
    Campaign,
    CampaignTask,
    JobSubmission,
    LeaderboardGroup,
    StoredDatasetRounds,
    Task,
    Trial,
)
from ge_api.deps import get_session
from ge_api.services import campaign_cells, campaign_reconcile
from ge_api.services.analyze_rebuild import set_rebuild_starter
from ge_api.services.analyze_stats import mark_family_boards
from ge_api.services.campaign_cells import NOT_COMPARABLE
from ge_api.services.campaign_reconcile import (
    _publish,
)
from ge_api.services.dataset_groups import COMMUNITY_KEY
from ge_api.testing import seed_dev_users

race_sessions = _race_sessions


async def _race_complete(
    race_sessions, api_app, fake_catalogs, *, kind: str, second: bool = False
) -> tuple[dict, UUID | None, dict | None]:
    """Commit one complete unpublished campaign, a Library or a Community one, and a
    second one under another setup when *second* is set."""
    import httpx

    previous = api_app.dependency_overrides.get(get_session)
    async with race_sessions() as setup:
        await seed_dev_users(setup)

        async def _override():
            """Yield the race setup session across launch requests."""
            yield setup

        api_app.dependency_overrides[get_session] = _override
        try:
            transport = httpx.ASGITransport(app=api_app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as race_client:
                other = None
                if kind == "library":
                    dataset_str, run = await _bench(
                        race_client, setup, fake_catalogs, count=2
                    )
                    started = await _start(race_client, dataset_str, run)
                    targets = [(started, "0.156.1")]
                    if second:
                        other = await _start(
                            race_client,
                            dataset_str,
                            {**run, "harness_versions": {"codex": EARLIER_VERSION}},
                            key="second",
                        )
                        targets.append((other, EARLIER_VERSION))
                    dataset_id = UUID(dataset_str)
                else:
                    benchmark_id, run, _ = await _custom_community(
                        race_client, setup, fake_catalogs, count=2
                    )
                    started = await _start_custom(race_client, benchmark_id, run)
                    targets = [(started, "0.156.1")]
                    dataset_id = None
                for item, version in targets:
                    for cell in await _cells(setup, item["campaign_id"]):
                        job = await setup.get(JobSubmission, cell.job_id)
                        await _land(setup, job, reward=1.0, version=version)
            await setup.commit()
        finally:
            if previous is None:
                api_app.dependency_overrides.pop(get_session, None)
            else:
                api_app.dependency_overrides[get_session] = previous
        return started, dataset_id, other


async def _race_library(
    race_sessions, api_app, fake_catalogs, *, second: bool = False
) -> tuple[dict, UUID, dict | None]:
    """`_race_complete` for a Library benchmark, whose dataset id is never None."""
    started, dataset_id, other = await _race_complete(
        race_sessions, api_app, fake_catalogs, kind="library", second=second
    )
    assert dataset_id is not None
    return started, dataset_id, other


def _after_sorting(session, then) -> None:
    """Run the async *then* once, right after the pass's three batched reads (due list,
    marked tiles, setups) sort its candidates and before it locks any of them."""
    original = session.execute
    reads = 0

    async def sorted_execute(statement, *args, **kwargs):
        """Run `execute`, then *then* once after the third read completes."""
        nonlocal reads
        result = await original(statement, *args, **kwargs)
        reads += 1
        if reads == 3:
            await then()
        return result

    session.execute = sorted_execute


async def _mark_task(race_sessions, campaign_id: UUID, **values) -> None:
    """Commit *values* onto a campaign's first task, from a session of its own."""
    async with race_sessions() as writer:
        await writer.execute(
            sa.update(CampaignTask)
            .where(CampaignTask.campaign_id == campaign_id, CampaignTask.ordinal == 0)
            .values(**values)
        )
        await writer.commit()


async def _mark_campaign(race_sessions, campaign_id: UUID, **values) -> None:
    """Commit *values* onto a campaign row, from a session of its own."""
    async with race_sessions() as writer:
        await writer.execute(
            sa.update(Campaign)
            .where(Campaign.campaign_id == campaign_id)
            .values(**values)
        )
        await writer.commit()


async def _only_the_header_is_marked(session, dataset_id: UUID) -> None:
    """The one mark left is the dataset's rounds header, committed by the scored trials;
    no group or judge board kept a mark through the rolled-back save."""
    header = await session.scalar(
        sa.select(StoredDatasetRounds.board_id).where(
            StoredDatasetRounds.dataset_id == dataset_id
        )
    )
    marked = list(await session.scalars(sa.select(AnalyzeBoardPart.board_id)))
    assert marked == [header], (marked, header)


async def _set_digest(race_sessions, campaign_id: UUID, digest: str) -> None:
    """Commit *digest* onto the second task's trial, from a session of its own."""
    async with race_sessions() as writer:
        trial_id = (
            sa.select(CampaignTask.trial_id)
            .where(CampaignTask.campaign_id == campaign_id, CampaignTask.ordinal == 1)
            .scalar_subquery()
        )
        await writer.execute(
            sa.update(Trial)
            .where(Trial.trial_id == trial_id)
            .values(evaluation_config_digest=digest)
        )
        await writer.commit()


async def _set_version(race_sessions, campaign_id: UUID, version: str) -> None:
    """Commit *version* as the harness version of every trial of a campaign."""
    async with race_sessions() as writer:
        trial_ids = sa.select(CampaignTask.trial_id).where(
            CampaignTask.campaign_id == campaign_id
        )
        for trial in await writer.scalars(
            sa.select(Trial).where(Trial.trial_id.in_(trial_ids))
        ):
            trial.evaluation_config = {
                **(trial.evaluation_config or {}),
                "harness_version": version,
            }
        await writer.commit()


@pytest.mark.parametrize("kind", ["library", "community"])
async def test_concurrent_publishers_stamp_a_campaign_once(
    race_sessions, api_app, fake_catalogs, kind
) -> None:
    """Two publishers that sorted the same campaign ready stamp it once, with the
    winner's time, and write at most one Community group (none for a custom one)."""
    started, dataset_id, _ = await _race_complete(
        race_sessions, api_app, fake_catalogs, kind=kind
    )
    first_at = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)
    second_at = datetime(2026, 11, 19, 12, 5, tzinfo=UTC)
    enumerated = asyncio.Barrier(2)

    async with race_sessions() as s1, race_sessions() as s2:
        _after_sorting(s1, enumerated.wait)
        _after_sorting(s2, enumerated.wait)
        async with asyncio.timeout(20):
            c1, c2 = await asyncio.gather(
                _publish(s1, first_at), _publish(s2, second_at)
            )

    assert (c1 + c2, sorted((c1, c2))) == (1, [0, 1])
    winner_at = first_at if c1 == 1 else second_at
    async with race_sessions() as verify:
        campaign = await _fresh_campaign(verify, started)
        assert (campaign.published_at, campaign.publish_error) == (winner_at, None)
        groups = list(
            await verify.scalars(
                sa.select(LeaderboardGroup).where(
                    LeaderboardGroup.system_key == COMMUNITY_KEY
                )
            )
        )
        if kind == "library":
            assert [g.dataset_id for g in groups] == [dataset_id]
        else:
            assert groups == []


async def test_a_stale_candidate_waits_when_marked_and_clears_stale_error(
    race_sessions, api_app, fake_catalogs
) -> None:
    """A campaign marked after the sweep sorted it ready waits, its stale error clears,
    and the first sweep after the mark clears publishes it."""
    started, dataset_id, _ = await _race_library(race_sessions, api_app, fake_catalogs)
    campaign_id = UUID(started["campaign_id"])
    first_at = datetime(2026, 11, 19, 13, 0, tzinfo=UTC)
    second_at = datetime(2026, 11, 19, 13, 5, tzinfo=UTC)

    async def mark_and_err() -> None:
        """Mark the first task not comparable and leave a stale error."""
        await _mark_task(race_sessions, campaign_id, last_failure=NOT_COMPARABLE)
        await _mark_campaign(race_sessions, campaign_id, publish_error="stale error")

    async with race_sessions() as s1:
        _after_sorting(s1, mark_and_err)
        assert await _publish(s1, first_at) == 0
    async with race_sessions() as verify:
        campaign = await _fresh_campaign(verify, started)
        assert (campaign.published_at, campaign.publish_error) == (None, None)
        assert await _community(verify, dataset_id) is None
    await _mark_task(race_sessions, campaign_id, last_failure=None)
    async with race_sessions() as s2:
        assert await _publish(s2, second_at) == 1
    async with race_sessions() as verify:
        campaign = await _fresh_campaign(verify, started)
        assert (campaign.published_at, campaign.publish_error) == (second_at, None)
        assert await _community(verify, dataset_id) is not None


async def test_a_stale_split_sort_writes_no_error_onto_a_published_campaign(
    race_sessions, api_app, fake_catalogs
) -> None:
    """A sweep that sorted a campaign split leaves it alone once a second sweep, after
    a digest repair, has published it: no published campaign carries a stale error."""
    started, _, _ = await _race_library(race_sessions, api_app, fake_catalogs)
    campaign_id = UUID(started["campaign_id"])
    first_at = datetime(2026, 11, 19, 14, 0, tzinfo=UTC)
    second_at = datetime(2026, 11, 19, 14, 5, tzinfo=UTC)
    await _set_digest(race_sessions, campaign_id, OTHER_DIGEST)

    async def repair_then_publish() -> None:
        """Restore the digest, then publish the campaign from a second sweep."""
        await _set_digest(race_sessions, campaign_id, ROUND_DIGEST)
        async with race_sessions() as s2:
            assert await _publish(s2, second_at) == 1

    async with race_sessions() as s1:
        _after_sorting(s1, repair_then_publish)
        assert await _publish(s1, first_at) == 0
    async with race_sessions() as verify:
        campaign = await _fresh_campaign(verify, started)
        assert (campaign.published_at, campaign.publish_error) == (second_at, None)


async def test_a_failed_dataset_save_rolls_back_group_marks_and_ask_then_retries(
    race_sessions, api_app, fake_catalogs, monkeypatch
) -> None:
    """A failure after the boards are marked rolls back the group, the marks and their
    rebuild ask, records the error, and the retry starts one rebuild."""
    started, dataset_id, _ = await _race_library(race_sessions, api_app, fake_catalogs)
    first_at = datetime(2026, 11, 19, 14, 0, tzinfo=UTC)
    second_at = datetime(2026, 11, 19, 14, 5, tzinfo=UTC)
    real_mark = campaign_reconcile.mark_dataset_boards
    starts: list[tuple] = []

    async def start(*args) -> None:
        """Record one post-commit rebuild start."""
        starts.append(args)

    async def mark_then_fail(session, ds_id, groups) -> None:
        """Mark the boards for real, then fail inside the publish savepoint."""
        await real_mark(session, ds_id, groups)
        raise RuntimeError("dataset board mark failed")

    set_rebuild_starter(start)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(campaign_reconcile, "mark_dataset_boards", mark_then_fail)
            async with race_sessions() as s1:
                assert await _publish(s1, first_at) == 0
        await background.drain_beside()
        async with race_sessions() as verify:
            campaign = await _fresh_campaign(verify, started)
            assert campaign.published_at is None
            assert campaign.publish_error == campaign_reconcile._PUBLISH_FAILED
            assert await _community(verify, dataset_id) is None
            await _only_the_header_is_marked(verify, dataset_id)
        assert starts == []
        async with race_sessions() as s2:
            assert await _publish(s2, second_at) == 1
        await background.drain_beside()
    finally:
        set_rebuild_starter(None)
    async with race_sessions() as verify:
        campaign = await _fresh_campaign(verify, started)
        assert (campaign.published_at, campaign.publish_error) == (second_at, None)
        assert await _community(verify, dataset_id) is not None
    assert len(starts) == 1


async def test_a_blocked_campaign_is_never_locked_by_the_sweep(
    race_sessions, api_app, fake_catalogs, monkeypatch
) -> None:
    """A blocked campaign takes no row lock, so a writer can lock it with no wait while
    the next one publishes, and that one still publishes."""
    first, _, second = await _race_library(
        race_sessions, api_app, fake_catalogs, second=True
    )
    assert second is not None
    first_id, second_id = UUID(first["campaign_id"]), UUID(second["campaign_id"])
    real_mark = campaign_reconcile.mark_dataset_boards
    probed: list[bool] = []
    await _mark_task(race_sessions, first_id, last_failure=NOT_COMPARABLE)
    await _mark_campaign(
        race_sessions, first_id, completed_at=datetime(2026, 11, 19, 10, 0, tzinfo=UTC)
    )
    await _mark_campaign(
        race_sessions, second_id, completed_at=datetime(2026, 11, 19, 10, 5, tzinfo=UTC)
    )

    async def probe_then_mark(session, ds_id, groups) -> None:
        """While the second publishes, lock the first with no wait, then mark."""
        async with race_sessions() as probe:
            locked = await probe.scalar(
                sa.select(Campaign.campaign_id)
                .where(Campaign.campaign_id == first_id)
                .with_for_update(nowait=True)
            )
            probed.append(locked == first_id)
            await probe.rollback()
        await real_mark(session, ds_id, groups)

    with monkeypatch.context() as patch:
        patch.setattr(campaign_reconcile, "mark_dataset_boards", probe_then_mark)
        async with race_sessions() as pub:
            assert await _publish(pub, datetime(2026, 11, 19, 15, 0, tzinfo=UTC)) == 1
    assert probed == [True]
    async with race_sessions() as verify:
        assert (await _fresh_campaign(verify, first)).published_at is None
        assert (await _fresh_campaign(verify, second)).published_at is not None


async def test_c4_score_mark_then_campaign_concurrent_with_publication(
    race_sessions, api_app, fake_catalogs, monkeypatch, caplog
) -> None:
    """A score's Analyze mark then campaign recount and a Library publication overlap
    without a deadlock: both take the marks, then the campaign row."""
    first, dataset_id, second = await _race_library(
        race_sessions, api_app, fake_catalogs, second=True
    )
    assert second is not None
    first_id, second_id = UUID(first["campaign_id"]), UUID(second["campaign_id"])
    async with race_sessions() as setup:
        # The first publication leaves the dataset a Community group, so the second
        # campaign publishes into an existing one.
        assert await campaign_reconcile.publish_campaign(
            setup, first_id, datetime(2026, 11, 19, 15, 30, tzinfo=UTC)
        )
        family = (
            await setup.execute(
                sa.select(Task.org, Task.name)
                .join(CampaignTask, CampaignTask.task_id == Task.task_id)
                .where(CampaignTask.campaign_id == second_id, CampaignTask.ordinal == 0)
            )
        ).one()
    publisher_marking = asyncio.Event()
    writer_marked = asyncio.Event()
    real_mark = campaign_reconcile.mark_dataset_boards

    async def coordinated_mark(session, *args) -> None:
        """Hold the publisher before its marks until the score has marked first."""
        publisher_marking.set()
        await writer_marked.wait()
        await real_mark(session, *args)

    async def publish() -> bool:
        """Publish the second campaign on a session of its own."""
        async with race_sessions() as session:
            return await campaign_reconcile.publish_campaign(
                session, second_id, datetime(2026, 11, 19, 15, 35, tzinfo=UTC)
            )

    async def project() -> None:
        """Mark the task's boards, change a tile, then recount its campaign."""
        async with race_sessions() as session:
            await publisher_marking.wait()
            try:
                marked = await mark_family_boards(session, {(family[0], family[1])})
                assert ("dataset", dataset_id) in marked
                await session.execute(
                    sa.update(CampaignTask)
                    .where(
                        CampaignTask.campaign_id == second_id,
                        CampaignTask.ordinal == 0,
                    )
                    .values(reward=0.5)
                )
            finally:
                writer_marked.set()
            await campaign_cells.recount_campaigns(session, [second_id])
            await session.commit()

    with monkeypatch.context() as patch, caplog.at_level(logging.ERROR):
        patch.setattr(campaign_reconcile, "mark_dataset_boards", coordinated_mark)
        async with asyncio.timeout(20):
            outcomes = await asyncio.gather(
                publish(), project(), return_exceptions=True
            )
    assert outcomes == [True, None], [str(outcome) for outcome in outcomes]
    assert "deadlock detected" not in caplog.text.lower()
    async with race_sessions() as verify:
        campaign = await _fresh_campaign(verify, second)
        assert (campaign.published_at is not None, campaign.publish_error) == (
            True,
            None,
        )
        assert await _community(verify, dataset_id) is not None


async def test_staged_library_publish_rolls_back_when_marked_before_campaign_lock(
    race_sessions, api_app, fake_catalogs, monkeypatch
) -> None:
    """A mark that lands after the group and boards are staged but before the campaign
    lock rolls both back and clears a stale error; the next sweep publishes."""
    started, dataset_id, _ = await _race_library(race_sessions, api_app, fake_catalogs)
    campaign_id = UUID(started["campaign_id"])
    first_at = datetime(2026, 11, 19, 16, 0, tzinfo=UTC)
    second_at = datetime(2026, 11, 19, 16, 5, tzinfo=UTC)
    real_mark = campaign_reconcile.mark_dataset_boards
    await _mark_campaign(race_sessions, campaign_id, publish_error="stale error")

    async def mark_then_block(session, ds_id, groups) -> None:
        """Stage the boards' marks, then mark the campaign not comparable."""
        await real_mark(session, ds_id, groups)
        await _mark_task(race_sessions, campaign_id, last_failure=NOT_COMPARABLE)

    with monkeypatch.context() as patch:
        patch.setattr(campaign_reconcile, "mark_dataset_boards", mark_then_block)
        async with race_sessions() as s1:
            assert await _publish(s1, first_at) == 0
    async with race_sessions() as verify:
        campaign = await _fresh_campaign(verify, started)
        assert (campaign.published_at, campaign.publish_error) == (None, None)
        assert await _community(verify, dataset_id) is None
        await _only_the_header_is_marked(verify, dataset_id)
    await _mark_task(race_sessions, campaign_id, last_failure=None)
    async with race_sessions() as s2:
        assert await _publish(s2, second_at) == 1
    async with race_sessions() as verify:
        campaign = await _fresh_campaign(verify, started)
        assert (campaign.published_at, campaign.publish_error) == (second_at, None)
        assert await _community(verify, dataset_id) is not None


async def test_a_setup_changed_after_staging_rolls_back_and_the_next_sweep_publishes_it(
    race_sessions, api_app, fake_catalogs, monkeypatch
) -> None:
    """Every trial moved to another harness version after the group is staged, before
    the campaign lock, rolls the group back; the next sweep publishes the new one."""
    started, dataset_id, _ = await _race_library(race_sessions, api_app, fake_catalogs)
    campaign_id = UUID(started["campaign_id"])
    first_at = datetime(2026, 11, 19, 18, 0, tzinfo=UTC)
    second_at = datetime(2026, 11, 19, 18, 5, tzinfo=UTC)
    real_mark = campaign_reconcile.mark_dataset_boards

    async def mark_then_rekey(session, ds_id, groups) -> None:
        """Stage the boards' marks, then move every trial to another harness version."""
        await real_mark(session, ds_id, groups)
        await _set_version(race_sessions, campaign_id, EARLIER_VERSION)

    with monkeypatch.context() as patch:
        patch.setattr(campaign_reconcile, "mark_dataset_boards", mark_then_rekey)
        async with race_sessions() as s1:
            assert await _publish(s1, first_at) == 0
    async with race_sessions() as verify:
        campaign = await _fresh_campaign(verify, started)
        assert (campaign.published_at, campaign.publish_error) == (None, None)
        assert await _community(verify, dataset_id) is None
        await _only_the_header_is_marked(verify, dataset_id)
    async with race_sessions() as s2:
        assert await _publish(s2, second_at) == 1
    async with race_sessions() as verify:
        campaign = await _fresh_campaign(verify, started)
        assert campaign.published_at == second_at
        group = await _community(verify, dataset_id)
        assert group is not None
        assert group.definition["harness_versions"] == {"codex": [EARLIER_VERSION]}


async def test_a_campaign_ready_only_under_the_lock_waits_for_the_next_sweep(
    race_sessions, api_app, fake_catalogs, monkeypatch
) -> None:
    """A campaign sorted ready, blocked at its first read and clear under the lock has
    no group staged, so it ends unpublished and the next sweep publishes it."""
    started, dataset_id, _ = await _race_library(race_sessions, api_app, fake_catalogs)
    campaign_id = UUID(started["campaign_id"])
    first_at = datetime(2026, 11, 19, 17, 0, tzinfo=UTC)
    second_at = datetime(2026, 11, 19, 17, 5, tzinfo=UTC)
    real_read = campaign_reconcile._read
    reads: list[str] = []

    async def mark_it() -> None:
        """Mark the first task not comparable once the sweep has sorted it ready."""
        await _mark_task(race_sessions, campaign_id, last_failure=NOT_COMPARABLE)

    async def clear_after_first_read(session, cid):
        """Clear the mark right after the first read says the campaign is blocked."""
        result = await real_read(session, cid)
        reads.append(result[1])
        if len(reads) == 1:
            await _mark_task(race_sessions, campaign_id, last_failure=None)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(campaign_reconcile, "_read", clear_after_first_read)
        async with race_sessions() as s1:
            _after_sorting(s1, mark_it)
            assert await _publish(s1, first_at) == 0
    assert reads == ["blocked", "ready"]
    async with race_sessions() as verify:
        campaign = await _fresh_campaign(verify, started)
        assert (campaign.published_at, campaign.publish_error) == (None, None)
        assert await _community(verify, dataset_id) is None
    async with race_sessions() as s2:
        assert await _publish(s2, second_at) == 1
    async with race_sessions() as verify:
        campaign = await _fresh_campaign(verify, started)
        assert (campaign.published_at, campaign.publish_error) == (second_at, None)
        assert await _community(verify, dataset_id) is not None
