"""A campaign start or join runs the same statements however many tasks it pledges."""

import gc
from uuid import UUID

import pytest
import sqlalchemy as sa
from run_groups_api_support import USER
from test_campaigns_api import OWN_JUDGE, OWN_JUDGE_ENV, _bench, _range

from ge_api.db.tables import CampaignTask, JobEnv, RunGroupSummaryAsk, ScoreRefreshQueue
from ge_api.services.score_drain import set_score_drain_starter
from ge_api.testing import as_user, statement_log


@pytest.fixture
def drain_starter():
    """Production's API names a drain starter, so a launch leaves bulk scores queued."""

    async def started() -> None:
        """Start nothing; the worker's drain is out of scope here."""

    set_score_drain_starter(started)
    yield
    set_score_drain_starter(None)


async def _counted(client, session, url: str, body: dict) -> tuple[dict, int]:
    """POST *body* to *url* and return its answer and the statements it ran."""
    # Earlier writes share this test's transaction; a production request commits its
    # own, so it never projects scores or recalculates groups queued before it.
    await session.execute(sa.delete(ScoreRefreshQueue))
    await session.execute(sa.delete(RunGroupSummaryAsk))
    # The suite drains scores before each route; production's worker does that.
    session.info["score_projector"] = False
    # A busy API runs GC often, which drops rows the session holds weakly. A threshold
    # of 1 makes GC run that often here.
    thresholds = gc.get_threshold()
    gc.set_threshold(1, 1, 1)
    try:
        with statement_log(session) as statements:
            response = await client.post(url, json=body, headers=as_user(USER))
    finally:
        gc.set_threshold(*thresholds)
    assert response.status_code == 202, response.text
    return response.json(), len([s for s in statements if "SAVEPOINT" not in s])


async def _child_envs(session, campaign_ids: list[str]) -> list[dict[str, str]]:
    """Each bound child job's environment, one mapping per child of *campaign_ids*."""
    jobs = (
        await session.scalars(
            sa.select(CampaignTask.job_id).where(
                CampaignTask.campaign_id.in_([UUID(c) for c in campaign_ids]),
                CampaignTask.job_id.is_not(None),
            )
        )
    ).all()
    envs: dict[UUID, dict[str, str]] = {job: {} for job in jobs}
    rows = await session.execute(
        sa.select(JobEnv.job_id, JobEnv.name, JobEnv.value).where(
            JobEnv.job_id.in_(jobs)
        )
    )
    for job, name, value in rows:
        envs[job][name] = value
    return list(envs.values())


async def test_a_start_runs_no_statement_per_pledged_task(
    client, session, users, fake_catalogs, drain_starter
) -> None:
    """A start inserts its pledged tasks' job, credential and env rows together, so
    eight tasks run the statements two do."""
    dataset_id, run = await _bench(client, session, fake_catalogs, count=8)
    run = {**run, "env": OWN_JUDGE}

    campaigns: list[str] = []

    async def start(last: int, key: str) -> int:
        """Start over ordinals 0 to *last*, end it, and return the statements."""
        started, count = await _counted(
            client,
            session,
            "/campaigns",
            _range(run, 0, last, key, dataset_id=dataset_id),
        )
        assert started["claimed"] == last + 1
        campaigns.append(started["campaign_id"])
        ended = await client.post(
            f"/campaigns/{started['campaign_id']}/end", headers=as_user(USER)
        )
        assert ended.status_code == 204, ended.text
        return count

    # The first start pays one-time reads a running API already holds.
    await start(0, "warm")
    two, eight = await start(1, "two"), await start(7, "eight")

    assert eight == two
    assert await _child_envs(session, campaigns) == [OWN_JUDGE_ENV] * 11


async def test_a_join_runs_no_statement_per_pledged_task(
    client, session, users, fake_catalogs, drain_starter
) -> None:
    """A join inserts its claimed tasks' rows together, so eight tasks run the
    statements two do."""
    dataset_id, run = await _bench(client, session, fake_catalogs, count=12)
    run = {**run, "env": OWN_JUDGE}
    started, _ = await _counted(
        client, session, "/campaigns", _range(run, 0, 0, "start", dataset_id=dataset_id)
    )
    url = f"/campaigns/{started['campaign_id']}/joins"

    # The first join pays one-time reads a running API already holds.
    await _counted(client, session, url, _range(run, 1, 1, "warm"))
    _, two = await _counted(client, session, url, _range(run, 2, 3, "two"))
    joined, eight = await _counted(client, session, url, _range(run, 4, 11, "eight"))

    assert joined["claimed"] == 8
    assert eight == two
    bound = await session.scalar(
        sa.select(sa.func.count())
        .select_from(CampaignTask)
        .where(
            CampaignTask.campaign_id == UUID(started["campaign_id"]),
            CampaignTask.job_id.is_not(None),
        )
    )
    assert bound == 12
    assert await _child_envs(session, [started["campaign_id"]]) == [OWN_JUDGE_ENV] * 12
