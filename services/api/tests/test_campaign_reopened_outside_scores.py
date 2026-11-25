"""A campaign follows a counted outside score when its own attempt gives a tile back."""

from uuid import UUID

import pytest
from run_groups_api_support import USER
from test_campaign_cells import _finish, _land
from test_campaign_outside_score_events import _score_kept
from test_campaign_outside_scores import _outside
from test_campaign_returned_scores import _committed_sessions
from test_campaigns_custom_api import _community, _push_fix, _start

from ge_api.db.tables import JobSubmission
from ge_api.testing import as_user
from ge_core.ports.runner import RunStatus


@pytest.mark.parametrize(
    "push_fix", [False, True], ids=["same-version", "pushed-version"]
)
async def test_a_cancelled_campaign_attempt_adopts_an_already_counted_outside_score(
    push_fix, client, api_app, isolated_engine, fake_catalogs, monkeypatch, tmp_path
) -> None:
    """The terminal commit carries the score at the tile's reopened task version."""
    sessions = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    async with sessions() as seed:
        benchmark, run, tasks = await _community(client, seed, fake_catalogs, count=3)
        started = await _start(client, benchmark, run, last=0)
        original_task = tasks[0]
        scored_task = (
            await _push_fix(client, seed, tmp_path, original_task)
            if push_fix
            else original_task
        )
        [outside] = await _outside(
            client, seed, {"custom_benchmark_id": benchmark}, run, [scored_task]
        )
        outside_job_id = str(outside.job_id)
        trial = await _land(seed, outside, reward=0.75)
        await _score_kept(seed, trial.trial_id)
        outside_trial_id = str(trial.trial_id)

    viewer = as_user(USER)
    campaign_url = f"/campaigns/{started['campaign_id']}"
    before = await client.get(f"{campaign_url}/tasks", headers=viewer)
    assert before.status_code == 200, before.text
    held = before.json()["items"][0]
    assert (held["ordinal"], held["task_id"], held["state"], held["trial_id"]) == (
        0,
        str(original_task),
        "claimed",
        None,
    )

    cancel = await client.post(
        f"/run-groups/{started['group_id']}/cancel", headers=viewer
    )
    assert cancel.status_code == 202, cancel.text
    async with sessions() as worker:
        job = await worker.get_one(JobSubmission, UUID(held["job_id"]))
        assert job.cancel_requested_at is not None
        await _finish(worker, job, RunStatus.CANCELLED)

    after = await client.get(f"{campaign_url}/tasks", headers=viewer)
    assert after.status_code == 200, after.text
    tiles = after.json()["items"]
    reopened = tiles[0]
    assert (reopened["ordinal"], reopened["task_id"]) == (0, str(scored_task))
    if push_fix:
        assert str(original_task) not in {tile["task_id"] for tile in tiles}
    assert (
        reopened["state"],
        reopened["trial_id"],
        reopened["job_id"],
        reopened["reward"],
    ) == ("finished", outside_trial_id, outside_job_id, 0.75), (
        "the terminal commit did not adopt the outside score"
    )
    campaign = await client.get(campaign_url, headers=viewer)
    assert campaign.status_code == 200, campaign.text
    assert campaign.json()["finished_count"] == 1
