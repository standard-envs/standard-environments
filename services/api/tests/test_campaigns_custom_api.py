"""Campaigns on a published custom benchmark: start and join through the real launch
path, a pinned task list that follows the admin's member edits, and the close."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from run_groups_api_support import USER
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_campaign_cells import _land
from test_campaigns_api import ADMIN, _bench, _cells, _other_run, _range
from test_round_completion_api import OTHER, _own_api_key

from ge_api.db.tables import (
    Campaign,
    CanonicalDatasetTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    Task,
    User,
)
from ge_api.db.tables.catalog import EnvironmentImage
from ge_api.deps import get_session
from ge_api.services.bundles import archive_dir
from ge_api.services.campaign_reconcile import reconcile_campaigns
from ge_api.testing import SHARED_TASK_BUNDLE_DIR, as_user, write_bundle
from ge_core.models.catalog import ImageDigestSource, ImageOrigin
from ge_core.models.sandbox_images import CENTRAL_REPOSITORY
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus


async def _community(client, session, fake_catalogs, *, count: int = 6):
    """A published custom benchmark whose members are its owner's private tasks, as
    production's Community benchmark is, and the starter's launch over it."""
    dataset_id, run = await _bench(client, session, fake_catalogs, count=count)
    tasks = list(
        await session.scalars(
            sa.select(Task)
            .join(CanonicalDatasetTask, CanonicalDatasetTask.task_id == Task.task_id)
            .where(CanonicalDatasetTask.dataset_id == UUID(dataset_id))
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    benchmark = CustomBenchmark(
        owner_id=ADMIN,
        name="Community campaign",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(benchmark)
    await session.flush()
    task_ids = [task.task_id for task in tasks]
    for ordinal, task in enumerate(tasks):
        task.contributor_id = ADMIN
        task.visibility = TaskVisibility.PRIVATE
        session.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=ordinal,
                task_id=task.task_id,
                task_digest=task.digest,
            )
        )
    await session.commit()
    benchmark_id = str(benchmark.benchmark_id)
    await _publish(client, benchmark_id)
    return benchmark_id, run, task_ids


async def _publish(client, benchmark_id: str, *, published: bool = True) -> None:
    """Publish or unpublish as an admin."""
    action = "publish" if published else "unpublish"
    response = await client.post(
        f"/custom-benchmarks/{benchmark_id}/{action}", headers=as_user(ADMIN)
    )
    assert response.status_code == 200, response.text


async def _start(client, benchmark_id, run, *, first=0, last=1) -> dict:
    """Start a campaign on the custom benchmark as the starter."""
    started = await client.post(
        "/campaigns",
        json=_range(run, first, last, "start", custom_benchmark_id=benchmark_id),
        headers=as_user(USER),
    )
    assert started.status_code == 202, started.text
    return started.json()


async def test_a_published_benchmark_with_private_members_starts_and_pins_them(
    client, session, users, fake_catalogs
) -> None:
    """A non-owner starts it; every member becomes a tile in order, the starter's
    range claimed and the rest open, and the group launches over the benchmark."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)

    started = await _start(client, benchmark_id, run)

    session.expire_all()
    campaign_id = UUID(started["campaign_id"])
    campaign = await session.get(Campaign, campaign_id)
    assert (campaign.dataset_id, str(campaign.custom_benchmark_id)) == (
        None,
        benchmark_id,
    )
    assert (campaign.status, campaign.task_total) == ("filling", 6)
    cells = await _cells(session, campaign_id)
    assert [(c.ordinal, c.task_id) for c in cells] == [
        (ordinal, task_id) for ordinal, task_id in enumerate(tasks)
    ]
    assert [c.state for c in cells] == ["claimed"] * 2 + ["open"] * 4
    group = await session.get(RunGroup, UUID(started["group_id"]))
    assert (group.campaign_id, str(group.custom_benchmark_id)) == (
        campaign_id,
        benchmark_id,
    )
    read = await client.get(f"/campaigns/{campaign_id}", headers=as_user(OTHER))
    assert read.status_code == 200, read.text
    assert read.json()["custom_benchmark_id"] == benchmark_id
    assert (read.json()["benchmark"], read.json()["benchmark_org"]) == (
        "Community campaign",
        None,
    )


@pytest.mark.parametrize("starter", [USER, ADMIN], ids=["user", "admin-owner"])
async def test_an_unpublish_during_a_start_leaves_no_live_campaign(
    client, session, users, fake_catalogs, monkeypatch, starter
) -> None:
    """The start's reservation commits before its launch; an unpublish landing between
    them refuses the launch, even for an admin who may run a private benchmark."""
    from ge_api.services import campaigns

    benchmark_id, run, _ = await _community(client, session, fake_catalogs)
    if starter != USER:
        run = {**run, "credential_id": await _own_api_key(client, session, starter)}
    reserve = campaigns._reserve

    async def reserve_then_unpublish(*args: object, **kwargs: object) -> UUID:
        """Commit the reservation, then close the benchmark before the launch."""
        reserved = await reserve(*args, **kwargs)
        await _publish(client, benchmark_id, published=False)
        return reserved

    monkeypatch.setattr(campaigns, "_reserve", reserve_then_unpublish)

    refused = await client.post(
        "/campaigns",
        json=_range(run, 0, 1, "start", custom_benchmark_id=benchmark_id),
        headers=as_user(starter),
    )

    assert refused.status_code == 404, refused.text
    assert refused.json()["detail"] == f"no custom benchmark {benchmark_id}"
    left = await session.scalars(
        sa.select(Campaign.status).where(
            Campaign.custom_benchmark_id == UUID(benchmark_id)
        )
    )
    assert list(left) == []


async def test_a_second_start_on_the_same_setup_lands_on_the_live_campaign(
    client, session, users, fake_catalogs
) -> None:
    """One live campaign per Community benchmark, harness version and model: another
    user's start on that setup is told which campaign holds it, and none is added."""
    benchmark_id, run, _ = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, run)

    duplicate = await client.post(
        "/campaigns",
        json=_range(
            await _other_run(client, session, run),
            2,
            3,
            "second",
            custom_benchmark_id=benchmark_id,
        ),
        headers=as_user(OTHER),
    )

    assert duplicate.status_code == 409, duplicate.text
    assert duplicate.json()["detail"]["campaign_id"] == started["campaign_id"]
    live = await session.scalar(
        sa.select(sa.func.count())
        .select_from(Campaign)
        .where(Campaign.custom_benchmark_id == UUID(benchmark_id))
    )
    assert live == 1


@pytest.mark.parametrize("which", ["private", "unknown"])
async def test_a_private_or_unknown_custom_benchmark_gets_one_refusal(
    client, session, users, fake_catalogs, which
) -> None:
    """An unpublished benchmark answers as one that does not exist, so a start learns
    nothing about it."""
    benchmark_id, run, _ = await _community(client, session, fake_catalogs)
    if which == "private":
        await _publish(client, benchmark_id, published=False)
    else:
        benchmark_id = str(uuid4())

    refused = await client.post(
        "/campaigns",
        json=_range(run, 0, 1, "start", custom_benchmark_id=benchmark_id),
        headers=as_user(USER),
    )

    assert refused.status_code == 404, refused.text
    assert refused.json()["detail"] == f"no Community benchmark {benchmark_id}"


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


async def _campaign(session, campaign_id) -> Campaign:
    """The campaign row as committed."""
    session.expire_all()
    campaign = await session.get(Campaign, UUID(str(campaign_id)))
    assert campaign is not None
    return campaign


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
    assert (await _campaign(session, started["campaign_id"])).task_total == 5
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
    campaign = await _campaign(session, started["campaign_id"])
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

    campaign = await _campaign(session, started["campaign_id"])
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
    campaign = await _campaign(session, started["campaign_id"])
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
    campaign = await _campaign(session, started["campaign_id"])
    assert (campaign.status, campaign.ended_at is not None) == ("ended", True)
    group = await session.get(RunGroup, UUID(started["group_id"]))
    job = await session.get(JobSubmission, job_id)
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
    campaign = await _campaign(session, started["campaign_id"])
    assert (campaign.task_total, campaign.finished_count) == (2, 0)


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
    assert (await _campaign(session, started["campaign_id"])).task_total == 4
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
    campaign = await _campaign(session, started["campaign_id"])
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
    assert (await _campaign(session, started["campaign_id"])).task_total == 2


async def _push_fix(client, session, tmp_path, task_id: UUID) -> UUID:
    """Push a fixed version of the member *task_id* as its admin owner does from
    `se push`; the new version's id."""
    old = await session.get(Task, task_id)
    assert old is not None
    root = write_bundle(tmp_path / f"fix-{task_id}", name=f"{old.org}/{old.name}")
    (root / "instruction.md").write_text(f"A fixed version of {old.name}.\n")
    response = await client.post(
        "/bundles",
        files={"bundle": ("b.tar.gz", archive_dir(root), "application/gzip")},
        headers=as_user(ADMIN),
    )
    assert response.status_code == 201, response.text
    return UUID(response.json()["task"]["task_id"])


async def _fail_and_return(session, group_id: UUID) -> None:
    """Fail every job of *group_id* with its retries spent, and let the reconcile give
    its tasks back, as a broken version's runs come back."""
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
    await reconcile_campaigns(session)


async def test_a_new_version_moves_open_tiles_and_leaves_claimed_ones(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """An admin's pushed fix of two members moves the campaign's unclaimed tile to the
    new version; the tile a start already claimed keeps the version it launched on."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, run)
    pushed = {
        ordinal: await _push_fix(client, session, tmp_path, tasks[ordinal])
        for ordinal in (0, 3)
    }

    cells = {c.ordinal: c for c in await _cells(session, started["campaign_id"])}
    assert (cells[0].state, cells[0].task_id) == ("claimed", tasks[0])
    assert (cells[3].state, cells[3].task_id) == ("open", pushed[3])
    assert [c.task_id for o, c in sorted(cells.items()) if o not in (0, 3)] == [
        task_id for o, task_id in enumerate(tasks) if o not in (0, 3)
    ]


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
    assert (await _campaign(session, started["campaign_id"])).task_total == 5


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
    assert (await _campaign(session, started["campaign_id"])).task_total == 4

    await _order(client, benchmark_id, listed, [*listed, tasks[2]])

    assert await _tiles(session, started["campaign_id"]) == [
        (0, tasks[0], "claimed"),
        (1, tasks[1], "claimed"),
        (2, pushed, "open"),
    ]
    assert (await _campaign(session, started["campaign_id"])).task_total == 3


async def test_a_starting_campaigns_open_tiles_follow_a_new_version(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """A start has committed its pin and claims but is not live until its launch binds;
    a fix pushed in between still moves its open tiles."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, run)
    # The status a start holds from its claim commit to its launch's commit.
    await session.execute(
        sa.update(Campaign)
        .where(Campaign.campaign_id == UUID(started["campaign_id"]))
        .values(status="starting")
    )
    await session.commit()

    pushed = await _push_fix(client, session, tmp_path, tasks[3])

    cells = {c.ordinal: c for c in await _cells(session, started["campaign_id"])}
    assert (cells[3].state, cells[3].task_id) == ("open", pushed)


async def test_a_moved_tile_drops_the_returns_of_the_version_it_left(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """A task given back after its run failed moves to the pushed fix with no return
    count or failure, since those were the old version's."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, run)
    await _fail_and_return(session, UUID(started["group_id"]))
    [returned] = [
        c for c in await _cells(session, started["campaign_id"]) if c.ordinal == 0
    ]
    assert (returned.state, returned.return_count) == ("open", 1)
    assert returned.last_failure is not None

    pushed = await _push_fix(client, session, tmp_path, tasks[0])

    [moved] = [
        c for c in await _cells(session, started["campaign_id"]) if c.ordinal == 0
    ]
    assert (moved.state, moved.task_id, moved.return_count, moved.last_failure) == (
        "open",
        pushed,
        0,
        None,
    )


async def test_a_task_given_back_after_a_fix_runs_the_fix(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """A tile claimed when the fix is pushed keeps its version while it runs; when that
    run fails and the task comes back, the open tile holds the fix."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, run)
    pushed = await _push_fix(client, session, tmp_path, tasks[0])
    [claimed] = [
        c for c in await _cells(session, started["campaign_id"]) if c.ordinal == 0
    ]
    assert (claimed.state, claimed.task_id) == ("claimed", tasks[0])

    await _fail_and_return(session, UUID(started["group_id"]))

    [returned] = [
        c for c in await _cells(session, started["campaign_id"]) if c.ordinal == 0
    ]
    assert (returned.state, returned.task_id, returned.return_count) == (
        "open",
        pushed,
        0,
    )


async def _newer_ids(client, group_id: str) -> list[str]:
    """The failed tasks of the starter's group that have a newer version to run."""
    state = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    assert state.status_code == 200, state.text
    return state.json()["newer_version_task_ids"]


async def test_use_latest_version_rejoins_the_campaign_on_the_moved_tile(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """A contribution's failed task whose tile followed a fix runs again on the fix: the
    new run claims that open tile, binds to the campaign and is the old one's rerun."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, run)
    await _fail_and_return(session, UUID(started["group_id"]))
    pushed = await _push_fix(client, session, tmp_path, tasks[0])

    before = await _newer_ids(client, started["group_id"])
    rerun = await client.post(
        f"/run-groups/{started['group_id']}/rerun",
        json={"idempotency_key": "latest", "scope": "newer_versions"},
        headers=as_user(USER),
    )
    replayed = await client.post(
        f"/run-groups/{started['group_id']}/rerun",
        json={"idempotency_key": "latest", "scope": "newer_versions"},
        headers=as_user(USER),
    )

    assert before == [str(pushed)]
    assert rerun.status_code == 202, rerun.text
    assert [child["task_id"] for child in rerun.json()["children"]] == [str(pushed)]
    assert replayed.status_code == 202, replayed.text
    assert replayed.json()["group_id"] == rerun.json()["group_id"]
    session.expire_all()
    group = await session.get(RunGroup, UUID(rerun.json()["group_id"]))
    assert group is not None and group.launch_request is not None
    assert (str(group.campaign_id), group.launch_request["rerun_of"]) == (
        started["campaign_id"],
        started["group_id"],
    )
    [tile] = [
        c for c in await _cells(session, started["campaign_id"]) if c.ordinal == 0
    ]
    assert (tile.state, tile.task_id, str(tile.group_id)) == (
        "claimed",
        pushed,
        rerun.json()["group_id"],
    )
    assert await _newer_ids(client, started["group_id"]) == []


async def test_a_moved_tile_someone_else_took_is_not_offered_again(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """Once another contributor claims the fixed version's tile, the old run has no
    open tile to move to, so it offers no newer version."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, run)
    await _fail_and_return(session, UUID(started["group_id"]))
    pushed = await _push_fix(client, session, tmp_path, tasks[0])
    assert await _newer_ids(client, started["group_id"]) == [str(pushed)]

    taken = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(await _other_run(client, session, run), 0, 0, "take"),
        headers=as_user(OTHER),
    )

    assert taken.status_code == 202, taken.text
    assert await _newer_ids(client, started["group_id"]) == []


async def test_an_ended_campaign_offers_no_newer_version_on_its_open_tile(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """Ending a campaign leaves its benchmark published and the moved task's tile open;
    its runs' cancel and its ended status each stop the failed run's newer version."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, run)
    await _fail_and_return(session, UUID(started["group_id"]))
    pushed = await _push_fix(client, session, tmp_path, tasks[0])
    offered = await _newer_ids(client, started["group_id"])

    ended = await client.post(
        f"/campaigns/{started['campaign_id']}/end", headers=as_user(ADMIN)
    )

    assert offered == [str(pushed)]
    assert ended.status_code == 204, ended.text
    [tile] = [
        c for c in await _cells(session, started["campaign_id"]) if c.ordinal == 0
    ]
    assert (tile.state, tile.task_id) == ("open", pushed)
    assert await _newer_ids(client, started["group_id"]) == []


async def _use_latest(client, group_id: str, key: str):
    """POST Use latest version for the starter's group under *key*."""
    return await client.post(
        f"/run-groups/{group_id}/rerun",
        json={"idempotency_key": key, "scope": "newer_versions"},
        headers=as_user(USER),
    )


async def _use_latest_task(client, group_id: str, key: str, task_id):
    """POST Use latest version for one moved task of the starter's group."""
    return await client.post(
        f"/run-groups/{group_id}/rerun",
        json={
            "idempotency_key": key,
            "scope": "newer_versions",
            "newer_task_id": str(task_id),
        },
        headers=as_user(USER),
    )


async def _seed_committed(seed) -> None:
    """The starter and admin rows, and the published image the pushed fix's bundle
    names, which the shared session's fixtures write for the other tests."""
    base = (SHARED_TASK_BUNDLE_DIR / "environment" / "Dockerfile").read_text()
    reference = base.split("FROM ", 1)[1].split()[0]
    name, tag = reference.rsplit(":", 1)
    seed.add_all(
        [
            User(user_id=USER, role=Role.CONTRIBUTOR, display_name="Starter"),
            User(user_id=ADMIN, role=Role.ADMIN, display_name="Admin"),
            EnvironmentImage(
                reference=reference,
                repository=f"{CENTRAL_REPOSITORY}/{name.rsplit('/', 1)[-1]}",
                tag=tag,
                registry_host=CENTRAL_REPOSITORY.split("/", 1)[0],
                resolved_digest="sha256:" + "5" * 64,
                digest_source=ImageDigestSource.REGISTRY_DIGEST,
                image_origin=ImageOrigin.PLATFORM,
            ),
        ]
    )
    await seed.flush()


async def _committed_campaign(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs, tmp_path
):
    """A campaign on committed sessions whose start's failed task moved, so two presses
    run in two transactions; the session factory, the start and the newer task."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    async with factory() as seed:
        await _seed_committed(seed)
        await seed.commit()
        benchmark_id, run, tasks = await _community(client, seed, fake_catalogs)
        started = await _start(client, benchmark_id, run)
        await _fail_and_return(seed, UUID(started["group_id"]))
        pushed = await _push_fix(client, seed, tmp_path, tasks[0])
        await seed.commit()
    return factory, started, pushed, tasks


def _hold_launches(monkeypatch) -> tuple[asyncio.Queue[None], asyncio.Event]:
    """Hold every rerun's campaign launch, once its join has committed its claim, until
    the returned event is set; the queue gets one item per launch that arrived."""
    from ge_api.routers import run_group_reruns

    arrived: asyncio.Queue[None] = asyncio.Queue()
    release = asyncio.Event()
    launcher = run_group_reruns.campaign_launcher

    def held_launcher(*args, **kwargs):
        """The rerun's launch, held between the claim's commit and the launch."""
        launch = launcher(*args, **kwargs)

        async def held(*launch_args):
            """Report the arrival, then wait for the release."""
            arrived.put_nowait(None)
            await release.wait()
            return await launch(*launch_args)

        return held

    monkeypatch.setattr(run_group_reruns, "campaign_launcher", held_launcher)
    return arrived, release


async def _reruns_and_tile(factory, started: dict):
    """The start's rerun group ids and its first tile, read fresh."""
    async with factory() as check:
        reruns = (
            await check.scalars(
                sa.select(RunGroup.group_id).where(
                    RunGroup.launch_request["rerun_of"].astext == started["group_id"]
                )
            )
        ).all()
        [tile] = [
            c for c in await _cells(check, started["campaign_id"]) if c.ordinal == 0
        ]
    return [str(group_id) for group_id in reruns], tile


async def test_two_use_latest_presses_in_a_campaign_launch_one_rerun(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs, tmp_path
) -> None:
    """The first press commits its tile claim before its launch, ending the source's
    lock; a second press then finds the tile claimed and is refused, then and later."""
    factory, started, pushed, tasks = await _committed_campaign(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs, tmp_path
    )
    arrived, release = _hold_launches(monkeypatch)

    first = asyncio.create_task(_use_latest(client, started["group_id"], "tab-1"))
    await asyncio.wait_for(arrived.get(), 30)
    second = await asyncio.wait_for(
        _use_latest(client, started["group_id"], "tab-2"), 30
    )
    release.set()
    landed = await asyncio.wait_for(first, 60)
    later = await _use_latest(client, started["group_id"], "tab-3")

    assert landed.status_code == 202, landed.text
    assert [child["task_id"] for child in landed.json()["children"]] == [str(pushed)]
    refusal = "no failed task of this run has a newer version in its benchmark"
    for refused in (second, later):
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"] == refusal
    assert arrived.empty()
    reruns, tile = await _reruns_and_tile(factory, started)
    assert reruns == [landed.json()["group_id"]]
    assert (tile.state, tile.task_id, str(tile.group_id)) == (
        "claimed",
        pushed,
        landed.json()["group_id"],
    )


async def test_a_repeat_of_a_launching_campaign_press_answers_its_run(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs, tmp_path
) -> None:
    """A press claimed its tile and is still launching when its request is repeated
    under the same key; the repeat goes on to the join, which answers the same run."""
    factory, started, pushed, tasks = await _committed_campaign(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs, tmp_path
    )
    arrived, release = _hold_launches(monkeypatch)

    first = asyncio.create_task(_use_latest(client, started["group_id"], "tab-1"))
    await asyncio.wait_for(arrived.get(), 30)
    repeat = asyncio.create_task(_use_latest(client, started["group_id"], "tab-1"))
    reached = asyncio.create_task(arrived.get())
    await asyncio.wait({repeat, reached}, timeout=30, return_when="FIRST_COMPLETED")
    release.set()
    landed, again = await asyncio.wait_for(asyncio.gather(first, repeat), 60)
    reached.cancel()

    assert landed.status_code == 202, landed.text
    assert again.status_code == 202, again.text
    assert again.json()["group_id"] == landed.json()["group_id"]
    reruns, tile = await _reruns_and_tile(factory, started)
    assert reruns == [landed.json()["group_id"]]
    assert (tile.state, tile.task_id, str(tile.group_id)) == (
        "claimed",
        pushed,
        landed.json()["group_id"],
    )


async def test_a_repeat_of_a_launching_one_task_press_answers_its_run(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs, tmp_path
) -> None:
    """A one-task press claims its tile, another task stays open, and its repeat under
    the same key must answer that run rather than refuse the claimed task."""
    factory, started, pushed, tasks = await _committed_campaign(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs, tmp_path
    )
    async with factory() as seed:
        await _push_fix(client, seed, tmp_path, tasks[1])
        await seed.commit()
    arrived, release = _hold_launches(monkeypatch)

    first = asyncio.create_task(
        _use_latest_task(client, started["group_id"], "tab-1", pushed)
    )
    await asyncio.wait_for(arrived.get(), 30)
    repeat = asyncio.create_task(
        _use_latest_task(client, started["group_id"], "tab-1", pushed)
    )
    # The repeat must reach the held launch: a replay of the finished run would
    # pass the equality below without ever testing the in-flight window.
    reached = asyncio.create_task(arrived.get())
    try:
        done, _ = await asyncio.wait(
            {repeat, reached}, timeout=30, return_when="FIRST_COMPLETED"
        )
    finally:
        release.set()
    reached.cancel()
    landed, again = await asyncio.wait_for(asyncio.gather(first, repeat), 60)
    assert reached in done, "the repeat did not reach the held launch"

    assert landed.status_code == 202, landed.text
    assert again.status_code == 202, again.text
    assert again.json()["group_id"] == landed.json()["group_id"]
    assert [child["task_id"] for child in landed.json()["children"]] == [str(pushed)]
    async with factory() as check:
        cells = {c.ordinal: c for c in await _cells(check, started["campaign_id"])}
    assert cells[1].state == "open"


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


@pytest.mark.parametrize("close", ["unpublish", "archive", "delete"])
async def test_closing_the_benchmark_ends_its_campaign_and_hides_it(
    client, session, users, fake_catalogs, close
) -> None:
    """Unpublish, archive and delete each end a live campaign, cancel its waiting
    groups and hide it from every reader of the list, the board and its tiles."""
    benchmark_id, run, _ = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, run)
    campaign_id = started["campaign_id"]
    if close == "delete":
        preview = await client.post(
            f"/custom-benchmarks/{benchmark_id}/delete/preview",
            headers=as_user(ADMIN),
        )
        assert preview.status_code == 200, preview.text
        closed = await client.post(
            f"/custom-benchmarks/{benchmark_id}/delete",
            json={"preview_token": preview.json()["preview_token"]},
            headers=as_user(ADMIN),
        )
    else:
        closed = await client.post(
            f"/custom-benchmarks/{benchmark_id}/{close}", headers=as_user(ADMIN)
        )
    assert closed.status_code == 200, closed.text

    session.expire_all()
    campaign = await session.get(Campaign, UUID(campaign_id))
    assert campaign.status == "ended"
    group = await session.get(RunGroup, UUID(started["group_id"]))
    assert group.cancel_requested_at is not None
    listed = await client.get("/campaigns", headers=as_user(OTHER))
    assert campaign_id not in [row["campaign_id"] for row in listed.json()["items"]]
    for path in (f"/campaigns/{campaign_id}", f"/campaigns/{campaign_id}/tasks"):
        assert (await client.get(path, headers=as_user(OTHER))).status_code == 404


async def test_republishing_shows_the_ended_campaign_again(
    client, session, users, fake_catalogs
) -> None:
    """A campaign is hidden only while its benchmark is closed."""
    benchmark_id, run, _ = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, run)
    await _publish(client, benchmark_id, published=False)

    await _publish(client, benchmark_id)

    read = await client.get(
        f"/campaigns/{started['campaign_id']}", headers=as_user(OTHER)
    )
    assert read.status_code == 200, read.text
    assert read.json()["status"] == "ended"


async def test_the_comparison_reads_the_custom_benchmarks_own_pool(
    client, session, users, fake_catalogs
) -> None:
    """A board on a custom benchmark compares against its run groups, not a dataset's
    community pool, which it does not have."""
    benchmark_id, run, _ = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, run)

    compared = await client.get(
        f"/campaigns/{started['campaign_id']}/comparison", headers=as_user(OTHER)
    )

    assert compared.status_code == 200, compared.text
    assert compared.json() == {"rows": [], "outside_trials": 0}


async def test_a_complete_custom_campaign_publishes_without_a_saved_group(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """A custom benchmark's leaderboard pools its run groups by membership, so the sweep
    records the publish and never writes a dataset's Community group."""
    from ge_api.services import campaign_reconcile

    benchmark_id, run, _ = await _community(client, session, fake_catalogs, count=2)
    started = await _start(client, benchmark_id, run)
    for cell in await _cells(session, started["campaign_id"]):
        await _land(session, await session.get(JobSubmission, cell.job_id), reward=1.0)
    session.expire_all()
    assert (await session.get(Campaign, UUID(started["campaign_id"]))).status == (
        "complete"
    )

    async def refuse(*_args: object) -> None:
        """No dataset group may be written for a custom campaign."""
        raise AssertionError("a custom campaign saved a dataset group")

    monkeypatch.setattr(campaign_reconcile, "publish_campaign_group", refuse)

    assert await reconcile_campaigns(session) == 1
    session.expire_all()
    campaign = await session.get(Campaign, UUID(started["campaign_id"]))
    assert campaign.published_at is not None
    assert campaign.publish_error is None


async def test_custom_campaign_returned_scores_respect_exact_and_moved_versions(
    client, session, users, fake_catalogs, tmp_path, monkeypatch
) -> None:
    """Community campaigns reuse returned scores on exact pinned versions, ignore old
    version scores after a fix, and restore moved versions on `Use latest version`."""
    from test_campaign_cells import _trial
    from test_campaign_reconcile import _hand_back

    from ge_api.services import campaign_cells
    from ge_api.testing import drain_score_queue

    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    await session.execute(
        sa.update(Campaign)
        .where(Campaign.campaign_id == UUID(started["campaign_id"]))
        .values(status="open", fired_at=sa.func.now())
    )
    await session.commit()
    cells = await _cells(session, started["campaign_id"])
    job_0 = await session.get(JobSubmission, cells[0].job_id)
    job_1 = await session.get(JobSubmission, cells[1].job_id)
    assert job_0 is not None and job_1 is not None

    # 1. Exact pinned version on tile 0 restores before join without reconcile.
    await _trial(session, job_0, reward=0.75, configured=False)
    await drain_score_queue(session, rebuild=False)
    await session.commit()
    await _hand_back(session, started, ordinal=0, last_failure="failed")

    join_run = await _other_run(client, session, run)
    joined = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(join_run, 0, 2, "comm-join"),
        headers=as_user(OTHER),
    )
    assert joined.status_code == 202, joined.text
    assert (joined.json()["claimed"], joined.json()["last_ordinal"]) == (1, 2)
    [c0, _, _] = await _cells(session, started["campaign_id"])
    assert (c0.state, c0.reward, c0.group_id) == (
        "finished",
        0.75,
        UUID(started["group_id"]),
    )

    # 2. Tile 1 fails/returns and moves to pushed_1; old version score leaves it open.
    await session.refresh(job_1)
    job_1.status = job_1.terminal_status = RunStatus.FAILED
    job_1.failure_stage = "agent"
    job_1.failure_reason = "runner_transport"
    job_1.failure_retryable = True
    await session.execute(
        sa.update(RunGroupAttemptExecution)
        .where(RunGroupAttemptExecution.job_id == job_1.job_id)
        .values(
            automatic_retry_decision="retry_count_exhausted",
            automatic_retry_evaluated_at=datetime.now(UTC),
        )
    )
    await session.commit()
    await reconcile_campaigns(session)
    pushed_1 = await _push_fix(client, session, tmp_path, tasks[1])
    # The worker promotes no job with a failure reason (`_promote_graded_agent_errors`),
    # so a late trial on this runner-transport failure leaves the job failed.
    await _land(session, job_1, status=RunStatus.FAILED, reward=1.0, configured=False)
    [_, c1_moved, _] = await _cells(session, started["campaign_id"])
    assert (c1_moved.state, c1_moved.task_id) == ("open", pushed_1)

    # 3. OTHER runs pushed_1, hands it back and scores it; Use latest version then
    # restores the tile and answers 409.
    took_fix = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(join_run, 1, 1, "take-fix"),
        headers=as_user(OTHER),
    )
    assert took_fix.status_code == 202, took_fix.text
    [_, c1_taken, _] = await _cells(session, started["campaign_id"])
    other_fix_job = await session.get(JobSubmission, c1_taken.job_id)
    assert other_fix_job is not None
    await _hand_back(session, started, ordinal=1, last_failure="failed")
    with monkeypatch.context() as patch:
        patch.setattr(
            campaign_cells,
            "follow_jobs",
            lambda *_a, **_k: asyncio.sleep(0, result=set()),
        )
        await _trial(session, other_fix_job, reward=0.5, configured=False)
        await drain_score_queue(session, rebuild=False)
        await session.commit()

    assert await _newer_ids(client, started["group_id"]) == [str(pushed_1)]
    use_latest = await _use_latest(client, started["group_id"], "latest-restores")
    assert use_latest.status_code == 409, use_latest.text
    [_, c1_restored, _] = await _cells(session, started["campaign_id"])
    assert (c1_restored.state, c1_restored.reward, c1_restored.group_id) == (
        "finished",
        0.5,
        UUID(took_fix.json()["group_id"]),
    )
