"""Live campaigns on a published custom benchmark follow its member edits: tiles open,
leave, renumber and pair by version, and an emptied benchmark's campaign ends."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from run_groups_api_support import USER
from test_campaign_cells import _fresh_campaign, _land
from test_campaigns_api import ADMIN, _cells, _other_run, _range
from test_campaigns_custom_api import _community, _push_fix, _start
from test_round_completion_api import OTHER

from ge_api.db.tables import (
    CanonicalDatasetTask,
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    Task,
)
from ge_api.testing import as_user
from ge_core.ports.runner import RunStatus


async def _order(client, benchmark_id: str, keep, expected) -> None:
    """Save *keep* as the member list, read as *expected*, as the admin owner."""
    edited = await client.put(
        f"/custom-benchmarks/{benchmark_id}/tasks",
        json={
            "task_ids": [str(task_id) for task_id in keep],
            "expected_task_ids": [str(task_id) for task_id in expected],
        },
        headers=as_user(ADMIN),
    )
    assert edited.status_code == 200, edited.text


async def _tiles(session, campaign_id) -> list[tuple[int, UUID, str]]:
    """Each tile's ordinal, task and state, in order, read fresh."""
    return [(c.ordinal, c.task_id, c.state) for c in await _cells(session, campaign_id)]


async def test_a_join_replayed_after_its_tasks_left_reports_its_launch(
    client, session, users, fake_catalogs
) -> None:
    """A join repeated under its key after an admin dropped every task it claimed
    replays its group: the count it launched, and a range resuming at its start."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, run)
    url = f"/campaigns/{started['campaign_id']}/joins"
    body = _range(await _other_run(client, session, run), 2, 3, "join")
    joined = await client.post(url, json=body, headers=as_user(OTHER))
    assert joined.status_code == 202, joined.text
    await _order(client, benchmark_id, tasks[:2] + tasks[4:], tasks)

    replayed = await client.post(url, json=body, headers=as_user(OTHER))

    assert replayed.status_code == 202, replayed.text
    assert replayed.json() == {**joined.json(), "claimed": 2, "last_ordinal": 1}


async def test_an_admin_edit_reaches_the_tiles_a_join_claims(
    client, session, users, fake_catalogs
) -> None:
    """An admin drops and reorders members mid-campaign; the tiles follow the new list,
    and a join claims what is open in that order over the new membership."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, run)
    kept = list(reversed(tasks[:5]))

    await _order(client, benchmark_id, kept, tasks)

    assert await _tiles(session, started["campaign_id"]) == [
        (ordinal, task_id, "claimed" if task_id in tasks[:2] else "open")
        for ordinal, task_id in enumerate(kept)
    ]
    assert (await _fresh_campaign(session, started)).task_total == 5
    joined = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(await _other_run(client, session, run), 0, 4, "join"),
        headers=as_user(OTHER),
    )
    assert joined.status_code == 202, joined.text
    assert (joined.json()["claimed"], joined.json()["last_ordinal"]) == (3, 2)
    assert {state for *_, state in await _tiles(session, started["campaign_id"])} == {
        "claimed"
    }
    groups = [
        await session.get(RunGroup, UUID(started["group_id"])),
        await session.get(RunGroup, UUID(joined.json()["group_id"])),
    ]
    assert groups[0].dataset_manifest_digest != groups[1].dataset_manifest_digest
    removed = await client.get(f"/tasks/{tasks[5]}", headers=as_user(OTHER))
    assert removed.status_code == 404, removed.text


async def test_an_open_campaign_follows_a_member_edit(
    client, session, users, fake_catalogs
) -> None:
    """A campaign already running when an admin edits its benchmark follows the list
    too: the dropped tasks' tiles leave, the rest renumber, and it stays open."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    fired = await client.post(
        "/campaigns",
        json=_range(
            run,
            0,
            1,
            "start",
            custom_benchmark_id=benchmark_id,
            run_immediately=True,
        ),
        headers=as_user(USER),
    )
    assert fired.status_code == 202, fired.text
    started = fired.json()
    assert (await _fresh_campaign(session, started)).status == "open"

    await _order(client, benchmark_id, [tasks[1], tasks[0], tasks[3]], tasks)

    assert await _tiles(session, started["campaign_id"]) == [
        (0, tasks[1], "claimed"),
        (1, tasks[0], "claimed"),
        (2, tasks[3], "open"),
    ]
    campaign = await _fresh_campaign(session, started)
    assert (campaign.status, campaign.task_total, campaign.claimed_count) == (
        "open",
        3,
        2,
    )


async def test_a_removed_finished_task_leaves_the_campaigns_score(
    client, session, users, fake_catalogs
) -> None:
    """A finished task an admin drops leaves the campaign's total, count and score, and
    the kept tiles renumber from 0 in the benchmark's new order."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    claimed = (await _cells(session, started["campaign_id"]))[:2]
    for cell, reward in zip(claimed, (1.0, 0.0), strict=True):
        job = await session.get(JobSubmission, cell.job_id)
        await _land(session, job, reward=reward)

    await _order(client, benchmark_id, tasks[1:], tasks)

    assert await _tiles(session, started["campaign_id"]) == [
        (0, tasks[1], "finished"),
        (1, tasks[2], "open"),
    ]
    campaign = await _fresh_campaign(session, started)
    assert (campaign.task_total, campaign.finished_count, campaign.score_so_far) == (
        2,
        1,
        0.0,
    )


async def test_dropping_the_last_unfinished_task_completes_the_campaign(
    client, session, users, fake_catalogs
) -> None:
    """With every kept task finished, the removal that drops the open one completes the
    campaign."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    for cell in (await _cells(session, started["campaign_id"]))[:2]:
        await _land(session, await session.get(JobSubmission, cell.job_id), reward=1.0)

    await _order(client, benchmark_id, tasks[:2], tasks)

    campaign = await _fresh_campaign(session, started)
    assert (campaign.status, campaign.task_total, campaign.finished_count) == (
        "complete",
        2,
        2,
    )


async def test_dropping_every_member_ends_the_campaign(
    client, session, users, fake_catalogs
) -> None:
    """An admin who empties the benchmark ends its live campaign as closing it would:
    its groups cancel, so no held pledge starts, and its tiles and score stay."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    cells = await _cells(session, started["campaign_id"])
    scored, waiting = cells[0].job_id, cells[1].job_id
    await _land(session, await session.get(JobSubmission, scored), reward=1.0)

    await _order(client, benchmark_id, [], tasks)

    await _assert_ended_with_groups_cancelled(session, started, waiting)
    assert await _tiles(session, started["campaign_id"]) == [
        (0, tasks[0], "finished"),
        (1, tasks[1], "claimed"),
        (2, tasks[2], "open"),
    ]
    campaign = await _fresh_campaign(session, started)
    assert (campaign.task_total, campaign.finished_count, campaign.score_so_far) == (
        3,
        1,
        1.0,
    )


async def test_deleting_the_last_member_version_ends_the_campaign(
    client, session, users, fake_catalogs
) -> None:
    """A version delete that leaves the benchmark no task ends its live campaign as an
    emptying member edit does, cancelling the pledges the edit before left waiting."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    waiting = (await _cells(session, started["campaign_id"]))[0].job_id
    await _order(client, benchmark_id, tasks[2:], tasks)
    # The fixture's Library dataset also holds it, which a delete refuses.
    await session.execute(
        sa.delete(CanonicalDatasetTask).where(CanonicalDatasetTask.task_id == tasks[2])
    )
    await session.commit()

    deleted = await client.post(
        f"/tasks/{tasks[2]}/delete", json={}, headers=as_user(ADMIN)
    )

    assert deleted.status_code == 200, deleted.text
    await _assert_ended_with_groups_cancelled(session, started, waiting)
    assert await _tiles(session, started["campaign_id"]) == [(0, tasks[2], "open")]


async def _assert_ended_with_groups_cancelled(session, started, job_id: UUID) -> None:
    """The campaign ended, and its starter's group and the unstarted *job_id* in it are
    cancelled, so the job never runs once the campaign stops filling."""
    campaign = await _fresh_campaign(session, started)
    assert (campaign.status, campaign.ended_at is not None) == ("ended", True)
    group = await session.get(
        RunGroup, UUID(started["group_id"]), populate_existing=True
    )
    job = await session.get(JobSubmission, job_id, populate_existing=True)
    assert group is not None and job is not None
    assert group.cancel_requested_at is not None
    assert job.cancel_requested_at is not None


async def test_a_removed_claimed_tasks_run_lands_without_a_tile(
    client, session, users, fake_catalogs
) -> None:
    """A claimed task's tile leaves with its member, so its run landing later finishes
    nothing on the campaign."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    job_id = (await _cells(session, started["campaign_id"]))[0].job_id
    await _order(client, benchmark_id, tasks[1:], tasks)

    await _land(session, await session.get(JobSubmission, job_id), reward=1.0)

    assert await _tiles(session, started["campaign_id"]) == [
        (0, tasks[1], "claimed"),
        (1, tasks[2], "open"),
    ]
    campaign = await _fresh_campaign(session, started)
    assert (campaign.task_total, campaign.finished_count) == (2, 0)


async def test_removing_a_claimed_task_cancels_its_pledged_job(
    client, session, users, fake_catalogs
) -> None:
    """A filling campaign's claimed task an admin removes has its held job cancelled, so
    the campaign firing never starts it; the claim that stays keeps its job."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    removed, kept = [
        cell.job_id for cell in await _cells(session, started["campaign_id"])
    ][:2]

    await _order(client, benchmark_id, tasks[1:], tasks)

    assert (await _fresh_campaign(session, started)).status == "filling"
    cancels = dict(
        (
            await session.execute(
                sa.select(JobSubmission.job_id, JobSubmission.cancel_requested_at)
                .where(JobSubmission.job_id.in_([removed, kept]))
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    assert cancels[removed] is not None
    assert cancels[kept] is None


async def test_a_member_added_mid_campaign_opens_a_tile_a_join_can_claim(
    client, session, users, fake_catalogs
) -> None:
    """An admin appends a task to a benchmark a campaign pinned without it; the campaign
    gains an open tile at its member place and counts it in its total."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=4)
    await _order(client, benchmark_id, tasks[:3], tasks)
    started = await _start(client, benchmark_id, run)
    added = await session.get(Task, tasks[3])
    assert added is not None

    appended = await client.post(
        f"/custom-benchmarks/{benchmark_id}/tasks/append",
        json={"tasks": [{"task_id": str(added.task_id), "digest": added.digest}]},
        headers=as_user(ADMIN),
    )

    assert appended.status_code == 200, appended.text
    assert await _tiles(session, started["campaign_id"]) == [
        (0, tasks[0], "claimed"),
        (1, tasks[1], "claimed"),
        (2, tasks[2], "open"),
        (3, tasks[3], "open"),
    ]
    assert (await _fresh_campaign(session, started)).task_total == 4
    joined = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(await _other_run(client, session, run), 2, 3, "join"),
        headers=as_user(OTHER),
    )
    assert joined.status_code == 202, joined.text
    assert (joined.json()["claimed"], joined.json()["last_ordinal"]) == (2, 3)


async def test_a_complete_campaign_keeps_its_tiles_when_members_change(
    client, session, users, fake_catalogs
) -> None:
    """Only a starting, filling or open campaign follows the member list; a complete
    one keeps the tasks it finished on."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=2)
    started = await _start(client, benchmark_id, run)
    for cell in await _cells(session, started["campaign_id"]):
        await _land(session, await session.get(JobSubmission, cell.job_id), reward=1.0)

    await _order(client, benchmark_id, tasks[1:], tasks)

    assert await _tiles(session, started["campaign_id"]) == [
        (0, tasks[0], "finished"),
        (1, tasks[1], "finished"),
    ]
    campaign = await _fresh_campaign(session, started)
    assert (campaign.status, campaign.task_total) == ("complete", 2)


async def test_deleting_a_member_version_drops_its_tile(
    client, session, users, fake_catalogs
) -> None:
    """A member version its owner deletes leaves every live campaign that pinned it, as
    a removal from the member list does."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    # The fixture's Library dataset also holds it, which a delete refuses.
    await session.execute(
        sa.delete(CanonicalDatasetTask).where(CanonicalDatasetTask.task_id == tasks[2])
    )
    await session.commit()

    deleted = await client.post(
        f"/tasks/{tasks[2]}/delete", json={}, headers=as_user(ADMIN)
    )

    assert deleted.status_code == 200, deleted.text
    tiles = await _tiles(session, started["campaign_id"])
    assert [(ordinal, task) for ordinal, task, _ in tiles] == [
        (0, tasks[0]),
        (1, tasks[1]),
    ]
    assert (await _fresh_campaign(session, started)).task_total == 2


async def test_a_tile_left_on_its_launch_version_survives_a_member_edit(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """A claimed tile a pushed fix left on its launch version keeps that version and
    state through a later admin edit of the member list."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, run)
    pushed = await _push_fix(client, session, tmp_path, tasks[0])
    listed = [pushed, *tasks[1:]]

    await _order(client, benchmark_id, listed[:5], listed)

    assert await _tiles(session, started["campaign_id"]) == [
        (0, tasks[0], "claimed"),
        (1, tasks[1], "claimed"),
        *((ordinal, task_id, "open") for ordinal, task_id in enumerate(tasks[2:5], 2)),
    ]
    assert (await _fresh_campaign(session, started)).task_total == 5


async def test_each_listed_version_of_a_family_holds_its_own_tile(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """A family listed at two versions holds a tile for each, as a start pins it: adding
    the older version back opens its tile, and dropping it again removes only that."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    pushed = await _push_fix(client, session, tmp_path, tasks[2])
    listed = [*tasks[:2], pushed]
    older = await session.get(Task, tasks[2])
    assert older is not None

    appended = await client.post(
        f"/custom-benchmarks/{benchmark_id}/tasks/append",
        json={"tasks": [{"task_id": str(older.task_id), "digest": older.digest}]},
        headers=as_user(ADMIN),
    )

    assert appended.status_code == 200, appended.text
    assert await _tiles(session, started["campaign_id"]) == [
        (0, tasks[0], "claimed"),
        (1, tasks[1], "claimed"),
        (2, pushed, "open"),
        (3, tasks[2], "open"),
    ]
    assert (await _fresh_campaign(session, started)).task_total == 4

    await _order(client, benchmark_id, listed, [*listed, tasks[2]])

    assert await _tiles(session, started["campaign_id"]) == [
        (0, tasks[0], "claimed"),
        (1, tasks[1], "claimed"),
        (2, pushed, "open"),
    ]
    assert (await _fresh_campaign(session, started)).task_total == 3


async def test_a_task_an_admin_removed_is_not_retried_in_its_campaign(
    client, session, users, fake_catalogs
) -> None:
    """A removed member's tile leaves the live campaign, so a retry of the group runs
    only the failed task that is still a member."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=2)
    started = await _start(client, benchmark_id, run)
    group_id = UUID(started["group_id"])
    for job in await session.scalars(
        sa.select(JobSubmission)
        .join(
            RunGroupAttemptExecution,
            RunGroupAttemptExecution.job_id == JobSubmission.job_id,
        )
        .where(RunGroupAttemptExecution.group_id == group_id)
    ):
        job.status = job.terminal_status = RunStatus.FAILED
        job.failure_stage = "agent"
        job.failure_reason = "runner_transport"
        job.failure_retryable = True
    await session.execute(
        sa.update(RunGroupAttemptExecution)
        .where(RunGroupAttemptExecution.group_id == group_id)
        .values(
            automatic_retry_decision="retry_count_exhausted",
            automatic_retry_evaluated_at=datetime.now(UTC),
        )
    )
    await session.commit()
    await _order(client, benchmark_id, tasks[1:], tasks)

    retried = await client.post(
        f"/run-groups/{group_id}/retry",
        headers=as_user(USER),
        json={"idempotency_key": "campaign-retry", "max_replacements": 2},
    )

    assert retried.status_code == 202, retried.text
    assert (retried.json()["created_count"], retried.json()["skipped_count"]) == (1, 1)
