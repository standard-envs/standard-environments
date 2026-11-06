"""Converting an incomplete leaderboard round into a campaign: the round's scored tasks
start as finished tiles, and the converter pledges the rest on the round's setup."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from run_groups_api_support import USER
from test_campaigns_api import _cells, _range
from test_campaigns_custom_api import _publish
from test_private_round_completion_api import _private_source, _standard_url
from test_round_completion_api import (
    OTHER,
    ROUND_DIGEST,
    _completion_url,
    _own_api_key,
    _round_source,
)

from ge_api.db.tables import Campaign, RunGroup, Trial
from ge_api.services.campaign_reconcile import _free_abandoned
from ge_api.testing import as_user

LIBRARY_ROUND = {"kind": "dataset", "config_digest": ROUND_DIGEST}


async def _plan_run(client, url: str, params: dict | None = None) -> dict:
    """The run the round's completion plan launches for the converter, as the panel
    posts it."""
    plan = await client.get(url, params=params, headers=as_user(OTHER))
    assert plan.status_code == 200, plan.text
    return plan.json()["requests"][0]["run"]


async def _convert_library(client, session, fake_catalogs, **top: object) -> tuple:
    """A Library round whose first task the starter scored, converted by another user
    over both tasks."""
    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)
    run = await _plan_run(client, _completion_url(dataset_id))
    converted = await client.post(
        "/campaigns",
        json=_range(
            run,
            0,
            1,
            "convert",
            dataset_id=str(dataset_id),
            round=LIBRARY_ROUND,
            **top,
        ),
        headers=as_user(OTHER),
    )
    return converted, children, run, dataset_id


async def test_a_converted_round_carries_its_scored_task_and_pledges_the_rest(
    client, session, users, fake_catalogs
) -> None:
    """The scored task starts finished on its trial, credited to whoever ran it, and
    the converter's range claims only the task the round misses."""
    converted, children, _, _ = await _convert_library(client, session, fake_catalogs)
    scored_task, missing_task = children[0].task_id, children[1].task_id
    scored_job = children[0].job_id

    assert converted.status_code == 202, converted.text
    assert converted.json()["claimed"] == 1
    tiles = {
        tile.task_id: tile
        for tile in await _cells(session, converted.json()["campaign_id"])
    }
    scored = await session.scalar(sa.select(Trial).where(Trial.job_id == scored_job))
    carried = tiles[scored_task]
    assert (carried.state, carried.contributor_user_id) == ("finished", USER)
    assert (carried.trial_id, carried.claimed_at, carried.group_id) == (
        scored.trial_id,
        None,
        None,
    )
    assert carried.reward is not None
    pledged = tiles[missing_task]
    assert (pledged.state, pledged.contributor_user_id) == ("claimed", OTHER)
    campaign = await session.get(Campaign, UUID(converted.json()["campaign_id"]))
    await session.refresh(campaign)
    assert (campaign.finished_count, campaign.claimed_count) == (1, 1)
    assert campaign.config_digest == ROUND_DIGEST


async def test_a_convert_on_another_setup_is_refused(
    client, session, users, fake_catalogs
) -> None:
    """A run that would not fill the round names its setup and starts nothing."""
    dataset_id, _, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)
    run = await _plan_run(client, _completion_url(dataset_id))
    run["agent_options"] = {**run.get("agent_options", {}), "reasoning_effort": "low"}

    refused = await client.post(
        "/campaigns",
        json=_range(
            run, 0, 1, "convert", dataset_id=str(dataset_id), round=LIBRARY_ROUND
        ),
        headers=as_user(OTHER),
    )

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == (
        "this round ran gpt-5.4-mini on codex 0.155.0 at high; its campaign runs the"
        " same setup"
    )
    assert await session.scalar(sa.select(sa.func.count()).select_from(Campaign)) == 0


async def test_a_converter_alone_may_end_a_campaign_that_runs(
    client, session, users, fake_catalogs
) -> None:
    """Whoever ran the round's tasks never joined, so a converter with no joiner may
    end the campaign after it fires."""
    converted, _, _, _ = await _convert_library(
        client, session, fake_catalogs, run_immediately=True
    )
    assert converted.status_code == 202, converted.text

    ended = await client.post(
        f"/campaigns/{converted.json()['campaign_id']}/end", headers=as_user(OTHER)
    )

    assert ended.status_code == 204, ended.text


async def test_a_converted_campaigns_round_trials_are_its_own_in_the_comparison(
    client, session, users, fake_catalogs
) -> None:
    """The carried trial counts for the campaign, so the board reports no outside
    trial of its setup."""
    converted, _, _, _ = await _convert_library(client, session, fake_catalogs)
    assert converted.status_code == 202, converted.text

    compared = await client.get(
        f"/campaigns/{converted.json()['campaign_id']}/comparison",
        headers=as_user(OTHER),
    )

    assert compared.status_code == 200, compared.text
    assert compared.json()["outside_trials"] == 0


async def test_a_carried_tile_whose_trial_was_purged_goes_back_to_the_pool(
    client, session, users, fake_catalogs
) -> None:
    """A purge clears the tile's trial; the sweep reopens it so a pledge can run it."""
    converted, children, _, _ = await _convert_library(client, session, fake_catalogs)
    scored_task = children[0].task_id
    assert converted.status_code == 202, converted.text
    campaign_id = converted.json()["campaign_id"]
    [carried] = [
        t for t in await _cells(session, campaign_id) if t.task_id == scored_task
    ]
    carried.trial_id = None
    await session.commit()

    freed = await _free_abandoned(session, datetime.now(UTC))
    await session.commit()

    assert freed == {UUID(campaign_id)}
    [reopened] = [
        t for t in await _cells(session, campaign_id) if t.task_id == scored_task
    ]
    assert (reopened.state, reopened.contributor_user_id) == ("open", None)


async def _convert_community(client, session, fake_catalogs) -> tuple:
    """A published benchmark's Standard row whose first task scored, converted by
    another user over both tasks."""
    benchmark, tasks, children, _ = await _private_source(
        client, session, fake_catalogs
    )
    await _publish(client, str(benchmark.benchmark_id))
    await _own_api_key(client, session, OTHER)
    url, params = _standard_url(benchmark)
    run = await _plan_run(client, url, params)
    converted = await client.post(
        "/campaigns",
        json=_range(
            run,
            0,
            1,
            "convert",
            custom_benchmark_id=str(benchmark.benchmark_id),
            round={
                "kind": "standard",
                "configuration_id": params["configuration_id"],
                "round_number": params["round_number"],
            },
        ),
        headers=as_user(OTHER),
    )
    return converted, tasks, children


async def test_a_converted_community_round_carries_its_shared_trial(
    client, session, users, fake_catalogs
) -> None:
    """A Community row's scored task starts finished on the pinned tile, and the
    converter claims the rest."""
    converted, tasks, _ = await _convert_community(client, session, fake_catalogs)
    scored_task, missing_task = tasks[0].task_id, tasks[1].task_id

    assert converted.status_code == 202, converted.text
    tiles = {
        tile.task_id: tile
        for tile in await _cells(session, converted.json()["campaign_id"])
    }
    assert (
        tiles[scored_task].state,
        tiles[scored_task].contributor_user_id,
    ) == (
        "finished",
        USER,
    )
    assert tiles[missing_task].state == "claimed"


async def test_a_community_round_carries_no_trial_of_a_private_group(
    client, session, users, fake_catalogs
) -> None:
    """A trial only its owner may see stays off the public board: its task is open
    for the converter to run instead."""
    benchmark, tasks, children, _ = await _private_source(
        client, session, fake_catalogs
    )
    task_ids = [task.task_id for task in tasks]
    await session.execute(
        sa.update(RunGroup)
        .where(RunGroup.custom_benchmark_id == benchmark.benchmark_id)
        .values(owner_only=True)
    )
    await session.commit()
    await _publish(client, str(benchmark.benchmark_id))
    url, params = _standard_url(benchmark)
    plan = await client.get(url, params=params, headers=as_user(USER))
    assert plan.status_code == 200, plan.text
    run = plan.json()["requests"][0]["run"]

    converted = await client.post(
        "/campaigns",
        json=_range(
            run,
            0,
            1,
            "convert",
            custom_benchmark_id=str(benchmark.benchmark_id),
            round={
                "kind": "standard",
                "configuration_id": params["configuration_id"],
                "round_number": params["round_number"],
            },
        ),
        headers=as_user(USER),
    )

    assert converted.status_code == 202, converted.text
    states = {
        tile.task_id: tile.state
        for tile in await _cells(session, converted.json()["campaign_id"])
    }
    assert states == dict.fromkeys(task_ids, "claimed")
