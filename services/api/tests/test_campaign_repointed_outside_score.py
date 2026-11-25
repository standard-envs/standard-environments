"""A Community score follows the current tile when a refused join gives it back."""

from __future__ import annotations

import asyncio
from uuid import UUID

import pytest
import sqlalchemy as sa
from test_campaign_cells import _fresh_campaign, _land
from test_campaign_outside_score_events import _score_kept
from test_campaign_outside_scores import _outside
from test_campaign_returned_scores import _committed_sessions
from test_campaigns_api import _other_run, _range
from test_campaigns_custom_api import _community, _push_fix, _start
from test_round_completion_api import OTHER

from ge_api.db.tables import CampaignTask, CustomBenchmarkTask, JobSubmission
from ge_api.routers import campaigns as campaign_routes
from ge_api.services import campaigns
from ge_api.testing import as_user


async def test_a_score_follows_the_version_a_refused_join_gives_back(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch, tmp_path
) -> None:
    """A refused real join moves the tile between the score's read and its lock."""
    factory = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    ordinal = 2
    async with factory() as seed:
        benchmark, run, tasks = await _community(client, seed, fake_catalogs)
        started = await _start(client, benchmark, run)
        campaign_id = UUID(started["campaign_id"])
        original_task = tasks[ordinal]
        [job] = await _outside(
            client, seed, {"custom_benchmark_id": benchmark}, run, [original_task]
        )
        job_id = job.job_id
        join_run = await _other_run(client, seed, run)
        await seed.commit()

    claimed, launch_allowed = asyncio.Event(), asyncio.Event()
    candidates_read, score_allowed = asyncio.Event(), asyncio.Event()
    submit_group = campaign_routes.submit_group
    read_candidates = campaigns.follow_score_candidates

    async def wait_before_launch(*args, **kwargs):
        """Pause after the claim commits and before the real submit entry point."""
        claimed.set()
        await launch_allowed.wait()
        return await submit_group(*args, **kwargs)

    monkeypatch.setattr(campaign_routes, "submit_group", wait_before_launch)

    async def join():
        """Claim with a usable credential before revoking it at launch."""
        return await client.post(
            f"/campaigns/{campaign_id}/joins",
            json=_range(join_run, ordinal, ordinal, "refuse"),
            headers=as_user(OTHER),
        )

    async with factory() as score, factory() as push:
        scoring = None
        joining = asyncio.create_task(join())
        claim_seen = asyncio.create_task(claimed.wait())
        try:
            done, _ = await asyncio.wait(
                {claim_seen, joining}, timeout=20, return_when=asyncio.FIRST_COMPLETED
            )
            if joining in done:
                response = joining.result()
                pytest.fail(
                    f"join returned {response.status_code} before launch: "
                    f"{response.text}"
                )
            assert claim_seen in done, "join never reached launch"
            pushed = await _push_fix(client, push, tmp_path, original_task)
            async with factory() as check:
                latest = await check.scalar(
                    sa.select(CustomBenchmarkTask.task_id).where(
                        CustomBenchmarkTask.benchmark_id == UUID(benchmark),
                        CustomBenchmarkTask.ordinal == ordinal,
                    )
                )
                assert latest == pushed, "the push did not move the benchmark member"
                tile = await check.get_one(CampaignTask, (campaign_id, original_task))
                assert (tile.state, tile.group_id) == ("claimed", None)

            revoked = await client.delete(
                f"/settings/credentials/{join_run['credential_id']}",
                headers=as_user(OTHER),
            )
            assert revoked.status_code == 200, revoked.text
            assert revoked.json()["revoked_at"] is not None

            selected = []

            async def wait_after_candidates(session, *args, **kwargs):
                """Pause the real score follow with the old Community key selected."""
                result = await read_candidates(session, *args, **kwargs)
                if session is score:
                    selected.append((campaign_id, original_task) in result[1])
                    candidates_read.set()
                    await score_allowed.wait()
                return result

            monkeypatch.setattr(
                campaigns, "follow_score_candidates", wait_after_candidates
            )
            outside_job = await score.get_one(JobSubmission, job_id)
            scoring = asyncio.create_task(_land(score, outside_job, reward=0.5))
            await asyncio.wait_for(candidates_read.wait(), 20)
            assert selected == [True], "score did not select the claimed old key"

            launch_allowed.set()
            refused = await asyncio.wait_for(joining, 20)
            assert refused.status_code == 409, refused.text
            assert "revoked" in refused.json()["detail"].lower(), refused.text
            async with factory() as check:
                tile = await check.get_one(CampaignTask, (campaign_id, pushed))
                assert (tile.ordinal, tile.state, tile.group_id) == (
                    ordinal,
                    "open",
                    None,
                )

            score_allowed.set()
            trial = await asyncio.wait_for(scoring, 20)
        finally:
            launch_allowed.set()
            score_allowed.set()
            pending = [
                task for task in (joining, scoring, claim_seen) if task is not None
            ]
            for task in pending:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    async with factory() as check:
        await _score_kept(check, trial.trial_id)
        tile = await check.get_one(CampaignTask, (campaign_id, pushed))
        assert (tile.state, tile.trial_id) == ("finished", trial.trial_id)
        assert (await _fresh_campaign(check, started)).finished_count == 1
