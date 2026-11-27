"""Converting an incomplete leaderboard round into a campaign: the round's scored tasks
start as finished tiles, and the converter pledges the rest on the round's setup."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from httpx import Response
from leaderboard_groups_support import store_groups
from run_groups_api_support import USER, _children
from test_campaign_cells import _grading, _land, _plain_job
from test_campaigns_api import _cells, _range
from test_campaigns_custom_api import _publish
from test_custom_benchmark_publishing import _awaiting_review
from test_private_round_completion_api import (
    _model_group,
    _newer_version,
    _private_source,
    _save_model_group,
    _standard_url,
)
from test_round_completion_api import (
    OTHER,
    ROUND_DIGEST,
    _completion_url,
    _held_by_campaign,
    _long_horizon,
    _own_api_key,
    _round_source,
    _score,
)

from ge_api.db.tables import (
    Campaign,
    CampaignFollowAsk,
    CampaignTask,
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    CustomBenchmarkTask,
    Dataset,
    JobSubmission,
    RunGroup,
    RunGroupJob,
    Task,
    Trial,
    User,
)
from ge_api.services import campaign_cells, campaigns
from ge_api.services.campaign_reconcile import (
    ABANDONED_AFTER,
    _free_abandoned,
    reconcile_campaigns,
)
from ge_api.services.dataset_leaderboard import contributor_label
from ge_api.services.effective_effort import record_observed_efforts
from ge_api.services.evaluation_config import round_identity_digest
from ge_api.services.jobs import ModelAdmission
from ge_api.services.score_projection import project_family
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility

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
    starter = await session.scalar(
        sa.select(User.display_name).where(User.user_id == USER)
    )
    assert carried.contributor_label == contributor_label(starter, attributed=True)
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
    # The carried tile counts as held, so the pledge of the last open task fires it.
    assert (campaign.status, campaign.fired_at is not None) == ("open", True)


async def test_a_round_conversion_carries_a_score_landed_during_pricing(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """A score saved during price preparation is carried into the campaign."""
    dataset_id, children, _ = await _round_source(
        client, session, fake_catalogs, count=3
    )
    scored_task, missing_task = children[1].task_id, children[2].task_id
    await _own_api_key(client, session, OTHER)
    run = await _plan_run(client, _completion_url(dataset_id))
    prime = ModelAdmission.prime

    async def score_during_prime(self, *args, **kwargs):
        """Complete one task at the price-preparation boundary."""
        result = await prime(self, *args, **kwargs)
        await _score(session, children[1], harness_version="0.155.0")
        return result

    monkeypatch.setattr(ModelAdmission, "prime", score_during_prime)
    converted = await client.post(
        "/campaigns",
        json=_range(
            run, 0, 2, "convert", dataset_id=str(dataset_id), round=LIBRARY_ROUND
        ),
        headers=as_user(OTHER),
    )

    assert converted.status_code == 202, converted.text
    tiles = {
        tile.task_id: tile
        for tile in await _cells(session, converted.json()["campaign_id"])
    }
    assert tiles[scored_task].state == "finished"
    assert tiles[missing_task].state == "claimed"
    assert converted.json()["claimed"] == 1


async def test_a_conversion_cannot_switch_library_rounds_during_pricing(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """Completing the selected round during pricing requires a fresh user choice."""
    dataset_id, children, request = await _round_source(client, session, fake_catalogs)
    next_round = await client.post(
        "/run-groups",
        json=request(
            "next-library-round",
            selection={"mode": "subset", "task_ids": [str(children[0].task_id)]},
            run={"harness_versions": {"codex": "0.155.0"}},
        ),
        headers=as_user(USER),
    )
    assert next_round.status_code == 202, next_round.text
    [next_job] = await _children(session, next_round)
    await _score(session, next_job, harness_version="0.155.0")
    await _own_api_key(client, session, OTHER)
    run = await _plan_run(client, _completion_url(dataset_id))
    prime = ModelAdmission.prime

    async def finish_round_during_prime(self, *args, **kwargs):
        """Make the visible first round complete before the second read."""
        result = await prime(self, *args, **kwargs)
        await _score(session, children[1], harness_version="0.155.0")
        return result

    monkeypatch.setattr(ModelAdmission, "prime", finish_round_during_prime)
    refused = await client.post(
        "/campaigns",
        json=_range(
            run, 0, 1, "convert", dataset_id=str(dataset_id), round=LIBRARY_ROUND
        ),
        headers=as_user(OTHER),
    )

    assert refused.status_code == 409, refused.text
    assert "refresh" in refused.json()["detail"]
    assert await session.scalar(sa.select(sa.func.count()).select_from(Campaign)) == 0


@pytest.mark.parametrize("action", ["completion", "conversion"])
async def test_a_library_action_refuses_a_same_config_round_that_replaced_its_panel(
    client, session, users, fake_catalogs, action: str
) -> None:
    """Completing round one moves round two to the same offset and digest; a panel
    still naming round one must refuse it."""
    dataset_id, children, request = await _round_source(client, session, fake_catalogs)
    next_round = await client.post(
        "/run-groups",
        json=request(
            "next-library-round",
            selection={"mode": "subset", "task_ids": [str(children[0].task_id)]},
            run={"harness_versions": {"codex": "0.155.0"}},
        ),
        headers=as_user(USER),
    )
    assert next_round.status_code == 202, next_round.text
    [next_job] = await _children(session, next_round)
    next_job_id = next_job.job_id
    await _score(
        session,
        next_job,
        harness_version="0.155.0",
        finished=datetime(2026, 10, 1, tzinfo=UTC),
    )
    await _own_api_key(client, session, OTHER)
    leaderboard = f"/datasets/{dataset_id}/leaderboard"
    completion = f"{leaderboard}/completion"
    headers = as_user(OTHER)
    before = await client.get(
        leaderboard, params={"section": "progress"}, headers=headers
    )
    assert before.status_code == 200, before.text
    shown = before.json()["nearest_incomplete_round"]
    assert shown["round_number"] == 1
    assert shown["configuration"]["digest"] == ROUND_DIGEST
    key = {
        "config_digest": ROUND_DIGEST,
        "round_pool": "community",
        "round_number": shown["round_number"],
    }
    run = await _plan_run(client, _completion_url(dataset_id))

    await _score(session, children[1], harness_version="0.155.0")
    after = await client.get(
        leaderboard, params={"section": "progress"}, headers=headers
    )
    assert after.status_code == 200, after.text
    moved = after.json()["nearest_incomplete_round"]
    assert moved["round_number"] == 2
    assert moved["configuration"]["digest"] == shown["configuration"]["digest"]

    async def act(round_key: dict) -> Response:
        """Ask the selected route to use the round key seen on its panel."""
        if action == "completion":
            return await client.get(
                completion,
                params=round_key,
                headers=headers,
            )
        return await client.post(
            "/campaigns",
            json=_range(
                run,
                0,
                1,
                "convert",
                dataset_id=str(dataset_id),
                round={**LIBRARY_ROUND, "round_key": round_key},
            ),
            headers=headers,
        )

    refused = await act(key)
    assert refused.status_code == 409, refused.text
    assert "refresh" in refused.json()["detail"]
    assert await session.scalar(sa.select(sa.func.count()).select_from(Campaign)) == 0

    current_key = {**key, "round_number": 2}
    assert shown["round_key"] == key
    assert moved["round_key"] == current_key
    accepted = await act(current_key)
    if action == "completion":
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["progress"]["round_key"] == current_key
    else:
        assert accepted.status_code == 202, accepted.text
        tiles = await _cells(session, accepted.json()["campaign_id"])
        assert {tile.job_id for tile in tiles if tile.state == "finished"} == {
            next_job_id
        }


async def test_library_round_actions_keep_the_stored_digest_private(
    client, session, users, fake_catalogs
) -> None:
    """A public Library key names the round while Studio arguments stay masked."""
    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    scored_job_id = children[0].job_id
    missing_task_id = children[1].task_id
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == scored_job_id))
    assert trial is not None
    trial_id = trial.trial_id
    configuration = {
        **trial.evaluation_config,
        "model_load_settings": {"llama_extra_args": ["--model-alias", "studio-local"]},
    }
    stored_digest = round_identity_digest(configuration)
    assert stored_digest is not None
    trial.evaluation_config = configuration
    trial.evaluation_config_digest = stored_digest
    await session.commit()

    path = f"/datasets/{dataset_id}/leaderboard"
    board = await client.get(path, params={"section": "progress"})
    assert board.status_code == 200, board.text
    assert stored_digest not in board.text, (
        "Public Library progress exposed its stored digest"
    )
    progress = board.json()["nearest_incomplete_round"]
    key = progress["round_key"]
    assert key == {
        "config_digest": progress["configuration"]["digest"],
        "round_pool": "community",
        "round_number": 1,
    }

    await _own_api_key(client, session, OTHER)
    headers = as_user(OTHER)
    preview = await client.get(f"{path}/completion", params=key, headers=headers)
    assert preview.status_code == 200, preview.text
    assert stored_digest not in preview.text
    assert preview.json()["progress"]["round_key"] == key
    [request] = preview.json()["requests"]
    assert request["selection"]["task_ids"] == [str(missing_task_id)]

    converted = await client.post(
        "/campaigns",
        json=_range(
            request["run"],
            0,
            1,
            "convert",
            dataset_id=str(dataset_id),
            round={
                "kind": "dataset",
                "config_digest": key["config_digest"],
                "round_key": key,
            },
        ),
        headers=headers,
    )
    assert converted.status_code == 202, converted.text
    assert converted.json()["claimed"] == 1
    tiles = await _cells(session, converted.json()["campaign_id"])
    assert {tile.trial_id for tile in tiles if tile.state == "finished"} == {trial_id}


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


@pytest.mark.parametrize(
    ("logged", "shown"), [((), "default effort"), (("medium",), "medium")]
)
async def test_a_convert_refusal_names_a_default_round_in_words(
    client, session, users, fake_catalogs, monkeypatch, logged, shown
) -> None:
    """A default round is refused as the level its logs state or `default effort`,
    never the stored word."""
    # A round launched before a run had to name its level.
    monkeypatch.setattr(
        "ge_api.services.jobs._refuse_a_tiered_model_without_effort", lambda *_: None
    )
    dataset_id, _, _ = await _round_source(client, session, fake_catalogs, effort=None)
    await _own_api_key(client, session, OTHER)
    digest = await session.scalar(
        sa.select(Trial.evaluation_config_digest).where(
            Trial.evaluation_config_digest.is_not(None)
        )
    )
    await record_observed_efforts(session, digest, logged)
    await session.flush()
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
        f"this round ran gpt-5.4-mini on codex 0.155.0 at {shown}; its campaign"
        " runs the same setup"
    )


async def test_a_convert_with_other_agent_options_is_refused(
    client, session, users, fake_catalogs
) -> None:
    """Options beyond the effort are part of the round too: a run that changes one
    would leave the campaign under two digests, so it starts nothing."""
    dataset_id, _, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)
    run = await _plan_run(client, _completion_url(dataset_id))
    run["agent_options"] = {**run.get("agent_options", {}), "web_search": "live"}

    refused = await client.post(
        "/campaigns",
        json=_range(
            run, 0, 1, "convert", dataset_id=str(dataset_id), round=LIBRARY_ROUND
        ),
        headers=as_user(OTHER),
    )

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == (
        "this round ran with options reasoning_effort=high; its campaign runs the"
        " same options, skill overlay included"
    )
    assert await session.scalar(sa.select(sa.func.count()).select_from(Campaign)) == 0


async def test_a_convert_of_a_continued_exact_round_carries_its_scores(
    client, session, users, fake_catalogs, bundle_storage, tmp_path
) -> None:
    """An exact round whose digest's task continued converts when a missing task
    continues too: no start names continuation, and the continued score is carried."""
    dataset_id, children, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)
    trial = await session.scalar(
        sa.select(Trial).where(Trial.job_id == children[0].job_id)
    )
    trial.evaluation_config = {
        **trial.evaluation_config,
        "agent_options": {
            **trial.evaluation_config["agent_options"],
            "continue_until_budget": True,
        },
    }
    await _long_horizon(session, bundle_storage, tmp_path, children[1].task_id)
    await session.commit()
    run = await _plan_run(client, _completion_url(dataset_id))
    assert "continue_until_budget" not in run

    converted = await client.post(
        "/campaigns",
        json=_range(
            run, 0, 1, "convert", dataset_id=str(dataset_id), round=LIBRARY_ROUND
        ),
        headers=as_user(OTHER),
    )

    assert converted.status_code == 202, converted.text
    tiles = await _cells(session, converted.json()["campaign_id"])
    assert tiles[0].state == "finished"


async def test_a_convert_waits_for_the_converters_running_completion(
    client, session, users, fake_catalogs
) -> None:
    """A campaign claims open tasks, so while the converter's own completion still runs
    a missing task, a convert would pay for it twice and is refused."""
    dataset_id, _, _ = await _round_source(client, session, fake_catalogs, count=3)
    await _own_api_key(client, session, OTHER)
    plan = await client.get(_completion_url(dataset_id), headers=as_user(OTHER))
    assert plan.status_code == 200, plan.text
    [request] = plan.json()["requests"]
    launched = await client.post("/run-groups", json=request, headers=as_user(OTHER))
    assert launched.status_code == 202, launched.text

    refused = await client.post(
        "/campaigns",
        json=_range(
            request["run"],
            0,
            2,
            "convert",
            dataset_id=str(dataset_id),
            round=LIBRARY_ROUND,
        ),
        headers=as_user(OTHER),
    )

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"].startswith(
        "a completion of 2 of this round's missing tasks is still running"
    )


async def test_a_convert_while_a_campaign_holds_a_missing_task_names_it(
    client, session, users, fake_catalogs
) -> None:
    """A live campaign already filling the round is where the converter joins."""
    dataset_id, children, _ = await _round_source(
        client, session, fake_catalogs, count=3
    )
    held_task = children[1].task_id
    await _own_api_key(client, session, OTHER)
    run = await _plan_run(client, _completion_url(dataset_id))
    held = await _held_by_campaign(session, dataset_id, held_task)

    refused = await client.post(
        "/campaigns",
        json=_range(
            run, 0, 2, "convert", dataset_id=str(dataset_id), round=LIBRARY_ROUND
        ),
        headers=as_user(OTHER),
    )

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == {
        "reason": (
            "a campaign already holds some of this round's tasks; join it instead"
        ),
        "campaign_id": str(held),
    }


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
    """Deleting the trial nulls the tile's key, and the sweep reopens it so a pledge
    can run the task again."""
    converted, children, _, _ = await _convert_library(client, session, fake_catalogs)
    scored_task = children[0].task_id
    assert converted.status_code == 202, converted.text
    campaign_id = converted.json()["campaign_id"]
    later = datetime.now(UTC) + 2 * ABANDONED_AFTER
    assert await _free_abandoned(session, later) == set()
    [carried] = [
        t for t in await _cells(session, campaign_id) if t.task_id == scored_task
    ]
    assert carried.state == "finished"
    carried.trial_id = None
    await session.commit()

    freed = await _free_abandoned(session, datetime.now(UTC))
    await session.commit()

    assert freed == {UUID(campaign_id)}
    [reopened] = [
        t for t in await _cells(session, campaign_id) if t.task_id == scored_task
    ]
    assert (reopened.state, reopened.contributor_user_id) == ("open", None)


async def test_a_carried_tile_follows_a_regrade_of_its_trial(
    client, session, users, fake_catalogs
) -> None:
    """A regrade moves a group's tile onto its new grade, and a carried tile follows
    its trial the same way, so the campaign's score matches the round's."""
    converted, children, _, _ = await _convert_library(client, session, fake_catalogs)
    scored_task, scored_job = children[0].task_id, children[0]
    original = await session.scalar(
        sa.select(Trial).where(Trial.job_id == scored_job.job_id)
    )

    regrade = await _grading(session, scored_job, original)
    regrade_job = regrade.job_id
    regraded = (await _land(session, regrade, reward=0.75, version="0.155.0")).trial_id

    [carried] = [
        tile
        for tile in await _cells(session, converted.json()["campaign_id"])
        if tile.task_id == scored_task
    ]
    assert (carried.state, carried.trial_id, carried.job_id, carried.reward) == (
        "finished",
        regraded,
        regrade_job,
        0.75,
    )


async def test_a_carried_tile_reopens_when_a_regrade_stops_counting(
    client, session, users, fake_catalogs
) -> None:
    """A regrade the round no longer counts takes its task out of the round, so the
    carried tile reopens for a pledge instead of keeping the old score."""
    converted, children, _, _ = await _convert_library(client, session, fake_catalogs)
    scored_task, scored_job = children[0].task_id, children[0]
    original = await session.scalar(
        sa.select(Trial).where(Trial.job_id == scored_job.job_id)
    )

    regrade = await _grading(session, scored_job, original)
    await _land(session, regrade, reward=0.75, version="0.155.0", configured=False)

    [carried] = [
        tile
        for tile in await _cells(session, converted.json()["campaign_id"])
        if tile.task_id == scored_task
    ]
    assert (carried.state, carried.trial_id, carried.contributor_user_id) == (
        "open",
        None,
        None,
    )


async def _carried(session, campaign_id: str, task_id) -> object:
    """The campaign's tile for *task_id*."""
    [tile] = [t for t in await _cells(session, campaign_id) if t.task_id == task_id]
    return tile


def _copy(row, **changes):
    """A new row of *row*'s table holding its column values with *changes* applied."""
    values = {a.key: getattr(row, a.key) for a in sa.inspect(row).mapper.column_attrs}
    values.pop("created_at", None)
    return type(row)(**{**values, **changes})


async def _convert_older_version(client, session, fake_catalogs, *, count=2) -> tuple:
    """A later publication pins version 2 of the scored task, so converting its round
    carries the trial run on version 1, which stays public until its author hides it."""
    dataset_id, children, _ = await _round_source(
        client, session, fake_catalogs, count=count
    )
    dataset = await session.get(Dataset, dataset_id)
    later = _copy(dataset, dataset_id=uuid4(), version="1.1.0")
    session.add(later)
    await session.flush()
    publication = await session.get(CanonicalDatasetPublication, dataset_id)
    session.add(
        _copy(
            publication,
            dataset_id=later.dataset_id,
            version="1.1.0",
            manifest_digest="sha256:" + "9" * 64,
        )
    )
    members = await session.scalars(
        sa.select(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.dataset_id == dataset_id)
        .order_by(CanonicalDatasetTask.ordinal)
    )
    older = await session.get(Task, children[0].task_id)
    newer = _newer_version(older)
    session.add(newer)
    await session.flush()
    for member in list(members):
        pin = member.task_id == older.task_id
        session.add(
            _copy(
                member,
                dataset_id=later.dataset_id,
                task_id=newer.task_id if pin else member.task_id,
                task_digest=newer.digest if pin else member.task_digest,
            )
        )
    ids = (later.dataset_id, older.task_id, newer.task_id, children[0].job_id)
    await session.commit()
    later_id, older_id, newer_id, job_id = ids
    await _own_api_key(client, session, OTHER)
    await session.commit()
    run = await _plan_run(client, _completion_url(later_id))
    converted = await client.post(
        "/campaigns",
        json=_range(
            run,
            0,
            1,
            "convert",
            dataset_id=str(later_id),
            round=LIBRARY_ROUND,
            max_tasks=1,
        ),
        headers=as_user(OTHER),
    )
    assert converted.status_code == 202, converted.text
    campaign_id = converted.json()["campaign_id"]
    tile = await _carried(session, campaign_id, newer_id)
    assert (tile.state, tile.job_id) == ("finished", job_id)
    return campaign_id, older_id, newer_id, job_id


async def _hide(client, task_id) -> None:
    """The fixture tasks' author, `dev-admin`, makes *task_id* private as the task
    page does."""
    hidden = await client.patch(
        f"/tasks/{task_id}/visibility",
        json={"visibility": "private"},
        headers=as_user("dev-admin"),
    )
    assert hidden.status_code == 200, hidden.text


async def test_a_carried_job_closes_when_its_older_version_turns_private(
    client, session, users, fake_catalogs
) -> None:
    """The campaign opens a carried job to every signed-in user only while its trial's
    own version reads for them; the board's dataset check sees only pinned versions."""
    _, older, _, job_id = await _convert_older_version(client, session, fake_catalogs)
    shown = await client.get(f"/jobs/{job_id}", headers=as_user(OTHER))
    assert shown.status_code == 200, shown.text

    await _hide(client, older)

    hidden = await client.get(f"/jobs/{job_id}", headers=as_user(OTHER))
    assert hidden.status_code == 404, hidden.text


async def test_the_sweep_reopens_a_carried_tile_whose_older_version_turns_private(
    client, session, users, fake_catalogs
) -> None:
    """A hidden version stops counting in the round, so the sweep puts its task back in
    the pool as it does for a purge."""
    campaign_id, older, newer, _ = await _convert_older_version(
        client, session, fake_catalogs
    )
    await _hide(client, older)

    await reconcile_campaigns(session)

    tile = await _carried(session, campaign_id, newer)
    assert (tile.state, tile.trial_id, tile.contributor_user_id) == ("open", None, None)


@pytest.mark.parametrize("hide", [True, False], ids=["stale", "counted"])
async def test_sweep_repairs_a_stale_carry_before_completing_on_an_expired_claim(
    hide, client, api_app, isolated_engine, fake_catalogs, monkeypatch
) -> None:
    """Repair a stale carry before expiry can complete its campaign."""
    from run_groups_api_support import _versioned_codex_launch
    from test_campaign_follow_asks import _fail_once
    from test_campaign_reconcile import _stray_claim
    from test_campaign_returned_scores import _committed_sessions

    async def committed_launch(client, session, catalogs, **kwargs):
        """Publish the launch's catalog rows to the route's separate session."""
        request = await _versioned_codex_launch(client, session, catalogs, **kwargs)
        await session.commit()
        return request

    monkeypatch.setattr(
        "test_round_completion_api._versioned_codex_launch", committed_launch
    )
    factory = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    async with factory() as seed:
        campaign_id, older, newer, _ = await _convert_older_version(
            client, seed, fake_catalogs, count=3
        )
        carried, bound = await _cells(seed, campaign_id)
        assert carried.task_id == newer and carried.state == "finished"
        assert bound.state == "claimed"
        group = await seed.get_one(RunGroup, bound.group_id)
        assert group.launch_request is not None
        run = group.launch_request["run"]
        bound_job = await seed.get_one(JobSubmission, bound.job_id)
        await _land(seed, bound_job, version="0.155.0")
        ordinal = await _stray_claim(
            seed, {"campaign_id": campaign_id}, age=timedelta(minutes=16)
        )
        expired = await seed.scalar(
            sa.select(CampaignTask).where(
                CampaignTask.campaign_id == UUID(campaign_id),
                CampaignTask.ordinal == ordinal,
            )
        )
        assert expired is not None
        trial = await _land(
            seed, await _plain_job(seed, expired.task_id), version="0.155.0"
        )
        expired_task, outside_trial = expired.task_id, trial.trial_id

    if hide:
        # The hide's commit follows its carry, so only a failed follow leaves it stale.
        with monkeypatch.context() as failing:
            _fail_once(failing, campaign_cells, "follow_jobs")
            await _hide(client, older)
    async with factory() as sweep:
        if hide:
            hidden = await sweep.get_one(Task, older)
            asks = await sweep.scalars(sa.select(CampaignFollowAsk.family_names))
            assert [hidden.name] in list(asks)
        assert (await _carried(sweep, campaign_id, newer)).state == "finished"
        assert (await sweep.get_one(Campaign, UUID(campaign_id))).status in (
            campaign_cells.LIVE_STATUSES
        )
        await reconcile_campaigns(sweep)

    async with factory() as check:
        carried = await _carried(check, campaign_id, newer)
        score = await _carried(check, campaign_id, expired_task)
        campaign = await check.get_one(Campaign, UUID(campaign_id))
        assert (score.state, score.trial_id) == ("finished", outside_trial)
        if hide:
            joined = await client.post(
                f"/campaigns/{campaign_id}/joins",
                json=_range(run, carried.ordinal, carried.ordinal, "join-after-sweep"),
                headers=as_user(OTHER),
            )
            assert (
                carried.state,
                campaign.status in campaign_cells.LIVE_STATUSES,
                joined.status_code,
            ) == ("open", True, 202), joined.text
        else:
            assert (carried.state, campaign.status, campaign.finished_count) == (
                "finished",
                "complete",
                3,
            )


async def test_a_carried_tile_whose_run_is_purged_goes_back_to_the_pool(
    client, session, users, fake_catalogs
) -> None:
    """A purge keeps the trial but its outcome stops counting, so the sweep reopens
    the carried tile for a pledge instead of keeping a score the round dropped."""
    converted, children, _, _ = await _convert_library(client, session, fake_catalogs)
    campaign_id = converted.json()["campaign_id"]
    scored_task, scored_job = children[0].task_id, children[0].job_id
    task = await session.get(Task, scored_task)
    org, name = task.org, task.name
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == scored_job)
        .values(purged_at=sa.func.now())
    )
    await project_family(session, org, name)
    await session.commit()

    await reconcile_campaigns(session)

    tile = await _carried(session, campaign_id, scored_task)
    assert (tile.state, tile.trial_id, tile.contributor_user_id) == ("open", None, None)


async def test_a_carried_tile_reopens_when_its_regrade_lands_in_another_round(
    client, session, users, fake_catalogs
) -> None:
    """A regrade on another lane lands in another round; following it would split the
    campaign's publish, so the carried tile reopens instead."""
    converted, children, _, _ = await _convert_library(client, session, fake_catalogs)
    campaign_id = converted.json()["campaign_id"]
    scored_task, scored_job = children[0].task_id, children[0]
    original = await session.scalar(
        sa.select(Trial).where(Trial.job_id == scored_job.job_id)
    )

    regrade = await _grading(session, scored_job, original)
    await _land(
        session, regrade, reward=0.75, version="0.155.0", digest="sha256:" + "6" * 64
    )

    tile = await _carried(session, campaign_id, scored_task)
    assert (tile.state, tile.trial_id) == ("open", None)


async def test_the_sweep_follows_a_carried_regrade_whose_event_failed(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """A failed campaign hook still commits the regrade's score, so the reconcile moves
    the carried tile onto it as the event would have."""
    converted, children, _, _ = await _convert_library(client, session, fake_catalogs)
    campaign_id = converted.json()["campaign_id"]
    scored_task, scored_job = children[0].task_id, children[0]
    original = await session.scalar(
        sa.select(Trial).where(Trial.job_id == scored_job.job_id)
    )
    original_trial = original.trial_id
    follow = campaign_cells.follow_jobs

    async def failing(*_args, **_kwargs) -> set:
        """The campaign hook raising, which `follow_queued_jobs` logs and swallows."""
        raise RuntimeError("campaign hook failed")

    monkeypatch.setattr(campaign_cells, "follow_jobs", failing)
    regrade = await _grading(session, scored_job, original)
    regrade_job = regrade.job_id
    regraded = (await _land(session, regrade, reward=0.75, version="0.155.0")).trial_id
    monkeypatch.setattr(campaign_cells, "follow_jobs", follow)
    assert (
        await _carried(session, campaign_id, scored_task)
    ).trial_id == original_trial

    await reconcile_campaigns(session)

    tile = await _carried(session, campaign_id, scored_task)
    assert (tile.state, tile.trial_id, tile.job_id, tile.reward) == (
        "finished",
        regraded,
        regrade_job,
        0.75,
    )


async def _unreviewed_successor(session, task: Task, job: JobSubmission) -> UUID:
    """A newer version of *task*'s family generated by *job* and still awaiting its
    security review, so no trial on it is public."""
    newer = _newer_version(task)
    session.add(newer)
    await session.flush()
    task.superseded_by_task_id = newer.task_id
    await _awaiting_review(session, newer, job)
    return newer.task_id


async def test_a_convert_carries_no_regrade_on_an_unreviewed_successor(
    client, session, users, fake_catalogs
) -> None:
    """A row can count a regrade on a newer version not every reader may see, but
    every signed-in user reads a campaign tile's job, so that task stays open."""
    benchmark, tasks, children, _ = await _private_source(
        client, session, fake_catalogs
    )
    scored = tasks[0].task_id
    original = await session.scalar(
        sa.select(Trial).where(Trial.job_id == children[0].job_id)
    )
    regrade = await _grading(session, children[0], original)
    regrade.task_id = await _unreviewed_successor(session, tasks[0], regrade)
    regrade_job = regrade.job_id
    await _score(session, regrade, harness_version="0.155.0")
    await session.commit()
    regraded = await session.scalar(
        sa.select(Trial.trial_id).where(Trial.job_id == regrade_job)
    )
    group_id = str(uuid4())
    await store_groups(
        session,
        benchmark,
        [
            {
                "group_id": group_id,
                "name": "Both versions",
                "legacy": False,
                "task_ids": [str(task.task_id) for task in tasks],
                "run_group_ids": None,
                "task_version_from": 1,
                "task_version_to": 2,
                "harness_versions": {"codex": ["0.155.0"]},
                "task_versions": "combine",
                "harnesses": "combine",
                "harness_version_mode": "combine",
                "task_families": {
                    str(task.task_id): [task.org, task.name] for task in tasks
                },
            }
        ],
    )
    await session.commit()
    await _publish(client, str(benchmark.benchmark_id))
    page = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard",
        params={"group_id": group_id},
        headers=as_user(USER),
    )
    [row] = [*page.json()["items"], *page.json()["incomplete"]]
    # The row counts the regrade on version 2, which only its reader may see.
    assert [e["trial_id"] for e in row["evidence"]] == [str(regraded)]
    url, params = _standard_url(
        benchmark, configuration_id=row["configuration_id"], group_id=group_id
    )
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
            round=_standard_round(params, group_id),
        ),
        headers=as_user(USER),
    )

    assert converted.status_code == 202, converted.text
    tile = await _carried(session, converted.json()["campaign_id"], scored)
    assert tile.trial_id != regraded
    assert tile.state == "claimed"


async def test_a_converted_carry_on_a_newer_version_survives_the_sweep(
    client, session, users, fake_catalogs
) -> None:
    """A model group admitting versions 1 to 2 counts a regrade on version 2, so the
    converted Community tile keeps that run when the reconcile weighs every carry."""
    benchmark, tasks, children, _ = await _private_source(
        client, session, fake_catalogs
    )
    scored = tasks[0].task_id
    original = await session.scalar(
        sa.select(Trial).where(Trial.job_id == children[0].job_id)
    )
    regrade = await _grading(session, children[0], original)
    newer = _newer_version(tasks[0])
    session.add(newer)
    await session.flush()
    tasks[0].superseded_by_task_id = newer.task_id
    regrade.task_id = newer.task_id
    regrade_job = regrade.job_id
    await _score(session, regrade, harness_version="0.155.0")
    await session.commit()
    regraded = await session.scalar(
        sa.select(Trial.trial_id).where(Trial.job_id == regrade_job)
    )
    group_id = str(uuid4())
    await store_groups(
        session,
        benchmark,
        [
            {
                "group_id": group_id,
                "name": "Both versions",
                "legacy": False,
                "task_ids": [str(task.task_id) for task in tasks],
                "run_group_ids": None,
                "task_version_from": 1,
                "task_version_to": 2,
                "harness_versions": {"codex": ["0.155.0"]},
                "task_versions": "combine",
                "harnesses": "combine",
                "harness_version_mode": "combine",
                "task_families": {
                    str(task.task_id): [task.org, task.name] for task in tasks
                },
            }
        ],
    )
    await session.commit()
    await _publish(client, str(benchmark.benchmark_id))
    page = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard",
        params={"group_id": group_id},
        headers=as_user(USER),
    )
    [row] = [*page.json()["items"], *page.json()["incomplete"]]
    assert [e["trial_id"] for e in row["evidence"]] == [str(regraded)]
    url, params = _standard_url(
        benchmark, configuration_id=row["configuration_id"], group_id=group_id
    )
    plan = await client.get(url, params=params, headers=as_user(USER))
    assert plan.status_code == 200, plan.text
    converted = await client.post(
        "/campaigns",
        json=_range(
            plan.json()["requests"][0]["run"],
            0,
            1,
            "convert",
            custom_benchmark_id=str(benchmark.benchmark_id),
            round=_standard_round(params, group_id),
        ),
        headers=as_user(USER),
    )
    assert converted.status_code == 202, converted.text
    campaign_id = converted.json()["campaign_id"]
    tile = await _carried(session, campaign_id, scored)
    # A reopen would be re-adopted in the same pass, so its write time is what shows it.
    held = (tile.state, tile.trial_id, tile.updated_at)
    assert held[:2] == ("finished", regraded)

    await reconcile_campaigns(session)

    tile = await _carried(session, campaign_id, scored)
    assert (tile.state, tile.trial_id, tile.updated_at) == held


async def test_a_carried_tile_does_not_follow_a_regrade_on_an_unreviewed_successor(
    client, session, users, fake_catalogs
) -> None:
    """Every signed-in user reads a campaign tile's job, so a regrade on a version not
    every reader may see reopens the carried tile instead of showing that trial."""
    converted, children, _, _ = await _convert_library(client, session, fake_catalogs)
    campaign_id = converted.json()["campaign_id"]
    scored_task, scored_job = children[0].task_id, children[0]
    original = await session.scalar(
        sa.select(Trial).where(Trial.job_id == scored_job.job_id)
    )
    regrade = await _grading(session, scored_job, original)
    regrade.task_id = await _unreviewed_successor(
        session, await session.get(Task, scored_task), regrade
    )

    regraded = (await _land(session, regrade, reward=0.75, version="0.155.0")).trial_id

    tile = await _carried(session, campaign_id, scored_task)
    assert tile.trial_id != regraded
    assert tile.state == "open"


async def test_a_library_tile_does_not_follow_a_regrade_onto_a_readable_newer_version(
    client, session, users, fake_catalogs
) -> None:
    """A Library tile counts only its own task's version or earlier, so a readable
    regrade on version 2 reopens the version 1 tile instead of moving its score."""
    converted, children, _, _ = await _convert_library(client, session, fake_catalogs)
    campaign_id = converted.json()["campaign_id"]
    scored_task, scored_job = children[0].task_id, children[0]
    original = await session.scalar(
        sa.select(Trial).where(Trial.job_id == scored_job.job_id)
    )
    task = await session.get(Task, scored_task)
    newer = _newer_version(task)
    session.add(newer)
    await session.flush()
    task.superseded_by_task_id = newer.task_id
    regrade = await _grading(session, scored_job, original)
    regrade.task_id = newer.task_id

    regraded = (await _land(session, regrade, reward=0.75, version="0.155.0")).trial_id

    tile = await _carried(session, campaign_id, scored_task)
    assert tile.trial_id != regraded
    assert tile.state == "open"


async def _convert_private_member(client, session, fake_catalogs) -> tuple:
    """A published benchmark whose scored first member is a private task, converted
    by another signed-in user who reads it through the publication."""
    benchmark, tasks, children, _ = await _private_source(
        client, session, fake_catalogs
    )
    tasks[0].visibility = TaskVisibility.PRIVATE
    member = tasks[0].task_id
    await session.commit()
    assert (await session.get(Task, member)).visibility == TaskVisibility.PRIVATE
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
            round=_standard_round(params),
        ),
        headers=as_user(OTHER),
    )
    assert converted.status_code == 202, converted.text
    return converted.json()["campaign_id"], member, children[0]


async def test_a_convert_carries_a_private_member_of_a_published_benchmark(
    client, session, users, fake_catalogs
) -> None:
    """Publishing shares a private member's trials with every signed-in user, so the
    convert carries its score instead of running the task again."""
    campaign_id, member, job = await _convert_private_member(
        client, session, fake_catalogs
    )
    scored = await session.scalar(
        sa.select(Trial.trial_id).where(Trial.job_id == job.job_id)
    )

    tile = await _carried(session, campaign_id, member)
    assert (tile.state, tile.trial_id) == ("finished", scored)


async def test_a_carried_private_member_follows_its_regrade(
    client, session, users, fake_catalogs
) -> None:
    """A regrade on the same published private member is as readable as the trial it
    replaces, so the carried tile moves onto it instead of reopening."""
    campaign_id, member, job = await _convert_private_member(
        client, session, fake_catalogs
    )
    original = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))

    regrade = await _grading(session, job, original)
    regrade_job = regrade.job_id
    regraded = (await _land(session, regrade, reward=0.75, version="0.155.0")).trial_id

    tile = await _carried(session, campaign_id, member)
    assert (tile.state, tile.trial_id, tile.job_id) == (
        "finished",
        regraded,
        regrade_job,
    )


async def test_a_round_carries_every_scored_task_across_insert_batches(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """Carried tiles go up in batches under the bind limit, so a round with more
    scored tasks than one batch still carries each of them."""
    monkeypatch.setattr(campaigns, "_CARRY_BATCH", 1)
    dataset_id, children, _ = await _round_source(
        client, session, fake_catalogs, count=3
    )
    first, second, missing = (child.task_id for child in children)
    await _score(session, children[1], harness_version="0.155.0")
    await session.commit()
    await _own_api_key(client, session, OTHER)
    run = await _plan_run(client, _completion_url(dataset_id))

    converted = await client.post(
        "/campaigns",
        json=_range(
            run, 0, 2, "convert", dataset_id=str(dataset_id), round=LIBRARY_ROUND
        ),
        headers=as_user(OTHER),
    )

    assert converted.status_code == 202, converted.text
    states = {
        tile.task_id: tile.state
        for tile in await _cells(session, converted.json()["campaign_id"])
    }
    assert (states[first], states[second], states[missing]) == (
        "finished",
        "finished",
        "claimed",
    )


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


@pytest.mark.parametrize("pledge", [None, 1], ids=("every-task", "one-task"))
async def test_a_pooled_row_carries_only_trials_of_the_campaigns_release(
    client, session, users, fake_catalogs, pledge
) -> None:
    """A row pooling two CLI releases converts on one, and a campaign publishes one
    release, so a task scored on the other stays open; a short pledge takes the gap."""
    benchmark, tasks, _, _ = await _private_source(client, session, fake_catalogs)
    task_ids = [task.task_id for task in tasks]
    group_id = str(uuid4())
    await store_groups(
        session,
        benchmark,
        [
            {
                "group_id": group_id,
                "name": "Pooled codex",
                "legacy": False,
                "task_ids": [str(task_id) for task_id in task_ids],
                "run_group_ids": None,
                "task_version_from": 1,
                "task_version_to": 1,
                "harness_versions": {"codex": ["0.155.0", "0.156.1"]},
                "task_versions": "combine",
                "harnesses": "combine",
                "harness_version_mode": "combine",
                "task_families": {
                    str(task.task_id): [task.org, task.name] for task in tasks
                },
            }
        ],
    )
    await session.commit()
    await _publish(client, str(benchmark.benchmark_id))
    await _own_api_key(client, session, OTHER)
    page = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard",
        params={"group_id": group_id},
        headers=as_user(OTHER),
    )
    [row] = [*page.json()["items"], *page.json()["incomplete"]]
    url, params = _standard_url(
        benchmark, configuration_id=row["configuration_id"], group_id=group_id
    )
    run = await _plan_run(client, url, {**params, "harness_version": "0.156.1"})
    assert run["harness_versions"] == {"codex": "0.156.1"}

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
                "round_number": 1,
                "group_id": group_id,
            },
            **({"max_tasks": pledge} if pledge else {}),
        ),
        headers=as_user(OTHER),
    )

    assert converted.status_code == 202, converted.text
    states = {
        tile.task_id: tile.state
        for tile in await _cells(session, converted.json()["campaign_id"])
    }
    scored, missing = task_ids
    assert states[missing] == "claimed"
    assert states.get(scored, "open") == ("claimed" if pledge is None else "open")


async def test_a_saved_comparisons_round_pledges_its_own_missing_task(
    client, session, users, fake_catalogs
) -> None:
    """A saved comparison may hold fewer tasks than its benchmark, so the converter's
    pledge goes to the task the round misses, never a lower task outside it."""
    benchmark, tasks, _, _ = await _private_source(
        client, session, fake_catalogs, count=3
    )
    scored, outside, missing = (task.task_id for task in tasks)
    inside = [tasks[0], tasks[2]]
    group_id = str(uuid4())
    await store_groups(
        session,
        benchmark,
        [
            {
                "group_id": group_id,
                "name": "Terra",
                "legacy": False,
                "task_ids": [str(task.task_id) for task in inside],
                "run_group_ids": None,
                "task_version_from": 1,
                "task_version_to": 1,
                "harness_versions": {"codex": ["0.155.0"]},
                "task_versions": "combine",
                "harnesses": "combine",
                "harness_version_mode": "combine",
                "task_families": {
                    str(task.task_id): [task.org, task.name] for task in inside
                },
            }
        ],
    )
    await session.commit()
    await _publish(client, str(benchmark.benchmark_id))
    await _own_api_key(client, session, OTHER)
    page = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard",
        params={"group_id": group_id},
        headers=as_user(OTHER),
    )
    [row] = [*page.json()["items"], *page.json()["incomplete"]]
    url, params = _standard_url(
        benchmark, configuration_id=row["configuration_id"], group_id=group_id
    )
    plan = await client.get(url, params=params, headers=as_user(OTHER))
    assert plan.status_code == 200, plan.text
    assert (row["covered_tasks"], plan.json()["progress"]["task_count"]) == (1, 2)
    run = plan.json()["requests"][0]["run"]

    # The range the round's two tasks give, which names benchmark tasks 0 and 1.
    converted = await client.post(
        "/campaigns",
        json=_range(
            run,
            0,
            1,
            "convert",
            custom_benchmark_id=str(benchmark.benchmark_id),
            max_tasks=1,
            round={
                "kind": "standard",
                "configuration_id": params["configuration_id"],
                "round_number": 1,
                "group_id": group_id,
            },
        ),
        headers=as_user(OTHER),
    )

    assert converted.status_code == 202, converted.text
    states = {
        tile.task_id: tile.state
        for tile in await _cells(session, converted.json()["campaign_id"])
    }
    assert (states[scored], states[missing]) == ("finished", "claimed")
    assert states.get(outside, "open") == "open"


def _standard_round(params: dict, group_id: str | None = None) -> dict:
    """The Standard round identity the row's panel sends for `params`."""
    return {
        "kind": "standard",
        "configuration_id": params["configuration_id"],
        "round_number": params.get("round_number", 1),
        **({"group_id": group_id} if group_id else {}),
    }


async def test_a_pooled_row_carries_only_trials_of_the_campaigns_options(
    client, session, users, fake_catalogs
) -> None:
    """A saved comparison pools runs whose options differ, and a campaign publishes one
    setup, so only the trial run on the converter's options carries."""
    benchmark, tasks, _, request = await _private_source(
        client, session, fake_catalogs, count=3
    )
    plain, searched, missing = (task.task_id for task in tasks)
    body = request(
        "private-round-searched",
        run={
            "harness_versions": {"codex": "0.155.0"},
            "agent_options": {"reasoning_effort": "high", "web_search": "live"},
        },
    )
    del body["dataset_id"]
    body["custom_benchmark_id"] = str(benchmark.benchmark_id)
    launched = await client.post("/run-groups", json=body, headers=as_user(USER))
    assert launched.status_code == 202, launched.text
    group = UUID(launched.json()["group_id"])
    [child] = [
        job
        for job in await session.scalars(
            sa.select(JobSubmission)
            .join(RunGroupJob, RunGroupJob.job_id == JobSubmission.job_id)
            .where(RunGroupJob.group_id == group)
        )
        if job.task_id == searched
    ]
    child_job = child.job_id
    await _score(session, child, harness_version="0.155.0", digest="sha256:" + "5" * 64)
    # Ingest records the launch's options, so this trial ran web search.
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == child_job))
    trial.evaluation_config = {
        **trial.evaluation_config,
        "agent_options": {"reasoning_effort": "high", "web_search": "live"},
    }
    await session.flush()
    group_id = str(uuid4())
    await store_groups(
        session,
        benchmark,
        [
            {
                "group_id": group_id,
                "name": "Pooled options",
                "legacy": False,
                "task_ids": [str(task.task_id) for task in tasks],
                "run_group_ids": None,
                "task_version_from": 1,
                "task_version_to": 1,
                "harness_versions": {"codex": ["0.155.0"]},
                "task_versions": "combine",
                "harnesses": "combine",
                "harness_version_mode": "combine",
                "task_families": {
                    str(task.task_id): [task.org, task.name] for task in tasks
                },
            }
        ],
    )
    await session.commit()
    await _publish(client, str(benchmark.benchmark_id))
    await _own_api_key(client, session, OTHER)
    page = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard",
        params={"group_id": group_id},
        headers=as_user(OTHER),
    )
    [row] = [*page.json()["items"], *page.json()["incomplete"]]
    assert row["covered_tasks"] == 2
    url, params = _standard_url(
        benchmark, configuration_id=row["configuration_id"], group_id=group_id
    )
    run = await _plan_run(client, url, params)

    converted = await client.post(
        "/campaigns",
        json=_range(
            run,
            0,
            2,
            "convert",
            custom_benchmark_id=str(benchmark.benchmark_id),
            round=_standard_round(params, group_id),
        ),
        headers=as_user(OTHER),
    )

    assert converted.status_code == 202, converted.text
    states = {
        tile.task_id: tile.state
        for tile in await _cells(session, converted.json()["campaign_id"])
    }
    ran, other = (
        (searched, plain)
        if run.get("agent_options", {}).get("web_search") == "live"
        else (plain, searched)
    )
    assert (states[ran], states[other], states[missing]) == (
        "finished",
        "claimed",
        "claimed",
    )


async def test_a_pooled_row_carries_tasks_scored_with_and_without_continuation(
    client, session, users, fake_catalogs
) -> None:
    """One launch that leaves continuation to each task records it only on the trials
    whose task continued, so the campaign locks no continuation and carries both."""
    benchmark, tasks, children, _ = await _private_source(
        client, session, fake_catalogs, count=3
    )
    plain, continued, missing = (task.task_id for task in tasks)
    [child] = [job for job in children if job.task_id == continued]
    child_job = child.job_id
    await _score(session, child, harness_version="0.155.0", digest="sha256:" + "5" * 64)
    # Ingest records continuation on a trial whose task continued (2026-11-11: 2 of
    # 259 trials of one production launch that set no continuation).
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == child_job))
    trial.evaluation_config = {
        **trial.evaluation_config,
        "agent_options": {"reasoning_effort": "high", "continue_until_budget": True},
    }
    trial.finished_at = datetime(2026, 10, 1, tzinfo=UTC)
    await session.flush()
    group_id = str(uuid4())
    await store_groups(
        session,
        benchmark,
        [
            {
                "group_id": group_id,
                "name": "Pooled continuation",
                "legacy": False,
                "task_ids": [str(task.task_id) for task in tasks],
                "run_group_ids": None,
                "task_version_from": 1,
                "task_version_to": 1,
                "harness_versions": {"codex": ["0.155.0"]},
                "task_versions": "combine",
                "harnesses": "combine",
                "harness_version_mode": "combine",
                "task_families": {
                    str(task.task_id): [task.org, task.name] for task in tasks
                },
            }
        ],
    )
    await session.commit()
    await _publish(client, str(benchmark.benchmark_id))
    await _own_api_key(client, session, OTHER)
    page = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard",
        params={"group_id": group_id},
        headers=as_user(OTHER),
    )
    [row] = [*page.json()["items"], *page.json()["incomplete"]]
    assert row["covered_tasks"] == 2
    url, params = _standard_url(
        benchmark, configuration_id=row["configuration_id"], group_id=group_id
    )
    run = await _plan_run(client, url, params)
    assert "continue_until_budget" not in run

    converted = await client.post(
        "/campaigns",
        json=_range(
            run,
            0,
            2,
            "convert",
            custom_benchmark_id=str(benchmark.benchmark_id),
            round=_standard_round(params, group_id),
        ),
        headers=as_user(OTHER),
    )

    assert converted.status_code == 202, converted.text
    campaign_id = converted.json()["campaign_id"]
    states = {tile.task_id: tile.state for tile in await _cells(session, campaign_id)}
    assert (states[plain], states[continued], states[missing]) == (
        "finished",
        "finished",
        "claimed",
    )
    campaign = await session.get(Campaign, UUID(campaign_id))
    await session.refresh(campaign)
    assert "continue_until_budget" not in campaign.setup


async def test_a_group_holding_an_unreviewed_task_carries_no_trial(
    client, session, users, fake_catalogs
) -> None:
    """A group that still holds a replaced task awaiting review is withheld from other
    readers, so even its owner's convert does not put its trial on the public board."""
    benchmark, tasks, children, _ = await _private_source(
        client, session, fake_catalogs, count=3
    )
    scored, missing, replaced = (task.task_id for task in tasks)
    await _awaiting_review(session, tasks[2], children[2])
    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id,
            CustomBenchmarkTask.task_id == replaced,
        )
    )
    await session.commit()
    await _publish(client, str(benchmark.benchmark_id))
    url, params = _standard_url(benchmark)
    plan = await client.get(url, params=params, headers=as_user(USER))
    assert plan.status_code == 200, plan.text

    converted = await client.post(
        "/campaigns",
        json=_range(
            plan.json()["requests"][0]["run"],
            0,
            1,
            "convert",
            custom_benchmark_id=str(benchmark.benchmark_id),
            round=_standard_round(params),
        ),
        headers=as_user(USER),
    )

    assert converted.status_code == 202, converted.text
    states = {
        tile.task_id: tile.state
        for tile in await _cells(session, converted.json()["campaign_id"])
    }
    assert (states[scored], states[missing]) == ("claimed", "claimed")


@pytest.mark.parametrize(
    ("release", "scored_state"),
    [("0.155.0", "finished"), ("0.156.1", "open")],
    ids=("round-release", "other-release"),
)
async def test_a_model_group_round_converts_and_carries_its_releases_trial(
    client, session, users, fake_catalogs, release, scored_state
) -> None:
    """A convert locks one of the group's CLI releases: a task scored on it starts
    finished, one scored on another stays open, and the pledge takes the missing one."""
    benchmark, tasks, _, _ = await _private_source(client, session, fake_catalogs)
    scored, missing = (task.task_id for task in tasks)
    base = f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/model-groups"
    group = _model_group()
    await _save_model_group(client, base, group)
    await _publish(client, str(benchmark.benchmark_id))
    await _own_api_key(client, session, OTHER)
    round_params = {"model_group_id": group["group_id"], "round_number": 1}
    run = await _plan_run(
        client, f"{base}/completion", {**round_params, "harness_version": release}
    )
    assert run["harness_versions"] == {"codex": release}

    converted = await client.post(
        "/campaigns",
        json=_range(
            run,
            0,
            1,
            "convert",
            custom_benchmark_id=str(benchmark.benchmark_id),
            max_tasks=1,
            round={"kind": "model_group", **round_params},
        ),
        headers=as_user(OTHER),
    )

    assert converted.status_code == 202, converted.text
    tiles = {
        tile.task_id: tile
        for tile in await _cells(session, converted.json()["campaign_id"])
    }
    # A published benchmark's campaign pins every member, so the scored task has a tile.
    assert (tiles[missing].state, tiles[scored].state) == ("claimed", scored_state)
    if scored_state == "finished":
        assert tiles[scored].contributor_user_id == USER
