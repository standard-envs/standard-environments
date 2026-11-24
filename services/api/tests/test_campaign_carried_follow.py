"""A carried tile follows a change to its own trial's evidence in that change's commit,
with no campaign sweep."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from run_groups_api_support import USER
from test_campaign_cells import _land
from test_campaign_outside_scores import _outside
from test_campaigns_api import ADMIN, _bench, _cells
from test_campaigns_api import _start as _start_library
from test_campaigns_convert_api import (
    _carried,
    _convert_older_version,
    _convert_private_member,
    _hide,
)
from test_campaigns_custom_api import _publish
from test_dataset_reads_api import CURATOR
from test_fork_origin import _fork_into_benchmark
from test_private_round_completion_api import _newer_version
from test_round_completion_api import _declares

from ge_api.db.tables import (
    Campaign,
    CanonicalDatasetTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    Task,
    TaskRunReturn,
    Trial,
)
from ge_api.services import campaign_cells, score_projection
from ge_api.services.campaign_reconcile import reconcile_campaigns
from ge_api.services.custom_benchmarks import append_owned_tasks, repoint_members
from ge_api.services.fork_run_returns import undo_return
from ge_api.testing import as_user, drain_score_queue, worker_sessions
from ge_core.ports.identity import Principal, Role


async def _finished(session, campaign_id) -> int:
    """The campaign's stored finished count, read fresh."""
    session.expire_all()
    return await session.scalar(
        sa.select(Campaign.finished_count).where(
            Campaign.campaign_id == UUID(str(campaign_id))
        )
    )


async def _members(session, campaign_id) -> tuple[UUID, list[UUID]]:
    """The Community campaign's benchmark and its members in order."""
    benchmark_id = await session.scalar(
        sa.select(Campaign.custom_benchmark_id).where(
            Campaign.campaign_id == UUID(str(campaign_id))
        )
    )
    members = list(
        await session.scalars(
            sa.select(CustomBenchmarkTask.task_id)
            .where(CustomBenchmarkTask.benchmark_id == benchmark_id)
            .order_by(CustomBenchmarkTask.ordinal)
        )
    )
    return benchmark_id, members


async def _drop_member(client, benchmark_id: UUID, members, member: UUID) -> None:
    """An admin removes *member* from the benchmark's task list by its route."""
    left = [str(task) for task in members if task != member]
    dropped = await client.put(
        f"/custom-benchmarks/{benchmark_id}/tasks",
        json={"task_ids": left, "expected_task_ids": [str(t) for t in members]},
        headers=as_user(ADMIN),
    )
    assert dropped.status_code == 200, dropped.text


async def test_a_carried_tile_reopens_when_its_older_version_turns_private(
    client, session, users, fake_catalogs
) -> None:
    """Hiding the version a carried trial ran on reopens that tile and drops it from
    the tally in the hide's commit, and the campaign's other tile stays as it was."""
    campaign_id, older, newer, _ = await _convert_older_version(
        client, session, fake_catalogs
    )
    [other] = [t for t in await _cells(session, campaign_id) if t.task_id != newer]
    other_task, kept = other.task_id, (other.state, other.trial_id, other.updated_at)
    finished = await _finished(session, campaign_id)

    await _hide(client, older)
    # The suite's routes flush without committing, so the hide's queued row projects
    # here as its commit's drain would, with no sweep or board rebuild.
    await drain_score_queue(session, rebuild=False)

    tile = await _carried(session, campaign_id, newer)
    assert (tile.state, tile.trial_id, tile.contributor_user_id) == ("open", None, None)
    assert await _finished(session, campaign_id) == finished - 1
    other = await _carried(session, campaign_id, other_task)
    assert (other.state, other.trial_id, other.updated_at) == kept


async def test_a_repoint_reopens_a_carried_tile_its_own_transaction_hid(
    client, session, users, fake_catalogs
) -> None:
    """A version hidden earlier in a save's transaction projects inside its repoint, and
    the repoint follows that family's carried tile with no drain after it."""
    campaign_id, older, newer, _ = await _convert_older_version(
        client, session, fake_catalogs
    )
    [other] = [t for t in await _cells(session, campaign_id) if t.task_id != newer]
    moving = await session.get(Task, other.task_id)
    owner = moving.contributor_id
    draft = CustomBenchmark(
        owner_id=owner,
        name=f"draft-{uuid4().hex[:6]}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(draft)
    await session.flush()
    session.add(
        CustomBenchmarkTask(
            benchmark_id=draft.benchmark_id,
            ordinal=0,
            task_id=moving.task_id,
            task_digest=moving.digest,
        )
    )
    await _hide(client, older)
    # The hide's route only flushes, so its family row waits in this transaction.
    tile = await _carried(session, campaign_id, newer)
    assert tile.state == "finished"

    # The route's opening commit expired the row; the save reads it again.
    await session.refresh(moving)
    fixed = _newer_version(moving)
    fixed.version = moving.version + 1
    fixed.digest = "sha256:" + uuid4().hex * 2
    fixed.archive_digest = "sha256:" + uuid4().hex * 2
    session.add(fixed)
    await repoint_members(
        session, Principal(user_id=owner, role=Role.CONTRIBUTOR), moving, fixed
    )

    tile = await _carried(session, campaign_id, newer)
    assert (tile.state, tile.trial_id) == ("open", None)


async def test_a_member_append_follows_a_carried_tile_its_own_transaction_hid(
    client, session, users, fake_catalogs
) -> None:
    """A version hidden earlier in the transaction projects inside a member append, and
    its carried tile follows after the append's marks, as a repoint's does."""
    campaign_id, older, newer, _ = await _convert_older_version(
        client, session, fake_catalogs
    )
    [other] = [t for t in await _cells(session, campaign_id) if t.task_id != newer]
    appended = await session.get(Task, other.task_id)
    owner = appended.contributor_id
    draft = CustomBenchmark(
        owner_id=owner,
        name=f"draft-{uuid4().hex[:6]}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(draft)
    await session.flush()
    draft_id, member = draft.benchmark_id, (appended.task_id, appended.digest)
    finished = await _finished(session, campaign_id)
    await _hide(client, older)
    # The hide's route only flushes, so its family row waits in this transaction.
    tile = await _carried(session, campaign_id, newer)
    assert tile.state == "finished"

    await append_owned_tasks(
        session, Principal(user_id=owner, role=Role.CONTRIBUTOR), draft_id, [member]
    )

    tile = await _carried(session, campaign_id, newer)
    assert (tile.state, tile.trial_id) == ("open", None)
    assert await _finished(session, campaign_id) == finished - 1


async def test_a_reorder_follows_its_dropped_member_once(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """Dropping a private member follows its family in the reorder's one campaign step,
    after the marks, and its carried tile reopens."""
    campaign_id, member, _ = await _convert_private_member(
        client, session, fake_catalogs
    )
    benchmark_id, members = await _members(session, campaign_id)
    task = await session.get(Task, member)
    family = (task.org, task.name)
    follows: list[set[tuple[str, str]]] = []
    withdrawals: list[bool] = []
    real = campaign_cells.follow_queued_jobs

    async def counted(
        session, job_ids, extra=(), families=(), *, withdrawing=False, adding=False
    ) -> bool:
        """Record each follow that names families, then run it."""
        if families:
            follows.append(set(families))
            withdrawals.append(withdrawing)
        return await real(
            session,
            job_ids,
            extra,
            families=families,
            withdrawing=withdrawing,
            adding=adding,
        )

    monkeypatch.setattr(campaign_cells, "follow_queued_jobs", counted)

    await _drop_member(client, benchmark_id, members, member)

    assert follows == [{family}]
    assert withdrawals == [True]
    tile = await _carried(session, campaign_id, member)
    assert (tile.state, tile.trial_id) == ("open", None)


async def test_a_carried_tile_reopens_when_its_private_member_leaves_the_benchmark(
    client, session, users, fake_catalogs
) -> None:
    """A private member reads through its benchmark's publication alone, so dropping
    it from the member list reopens its carried tile."""
    campaign_id, member, _ = await _convert_private_member(
        client, session, fake_catalogs
    )
    benchmark_id, members = await _members(session, campaign_id)
    finished = await _finished(session, campaign_id)

    await _drop_member(client, benchmark_id, members, member)

    tile = await _carried(session, campaign_id, member)
    assert (tile.state, tile.trial_id) == ("open", None)
    assert await _finished(session, campaign_id) == finished - 1


async def test_a_carried_tile_keeps_its_score_while_another_publication_holds_it(
    client, session, users, fake_catalogs
) -> None:
    """A second published benchmark still shares the private member, so dropping it
    from the first leaves the carried tile on its trial."""
    campaign_id, member, _ = await _convert_private_member(
        client, session, fake_catalogs
    )
    benchmark_id, members = await _members(session, campaign_id)
    source = await session.get(CustomBenchmark, benchmark_id)
    task = await session.get(Task, member)
    second = CustomBenchmark(
        owner_id=USER,
        name=f"second-share-{uuid4().hex[:6]}",
        domain_keys=source.domain_keys,
        capability_keys=source.capability_keys,
        taxonomy_version=source.taxonomy_version,
    )
    session.add(second)
    await session.flush()
    session.add(
        CustomBenchmarkTask(
            benchmark_id=second.benchmark_id,
            ordinal=0,
            task_id=member,
            task_digest=task.digest,
        )
    )
    second_id = second.benchmark_id
    await session.commit()
    await _publish(client, str(second_id))
    before = await _carried(session, campaign_id, member)
    held = (before.state, before.trial_id)

    await _drop_member(client, benchmark_id, members, member)

    tile = await _carried(session, campaign_id, member)
    assert (tile.state, tile.trial_id) == held


async def test_a_carried_tile_reopens_when_its_owner_deletes_the_run(
    client, session, users, fake_catalogs
) -> None:
    """The owner's deletion keeps the trial but drops its rewards, so its carried tile
    reopens in the deletion's commit."""
    campaign_id, member, job = await _convert_private_member(
        client, session, fake_catalogs
    )
    job_id = job.job_id
    finished = await _finished(session, campaign_id)

    preview = await client.post(
        "/runs/delete/preview",
        json={"job_ids": [str(job_id)]},
        headers=as_user(USER),
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["job_ids"] == [str(job_id)], preview.text
    deleted = await client.post(
        "/runs/delete",
        json={"preview_token": preview.json()["preview_token"]},
        headers=as_user(USER),
    )
    assert deleted.status_code == 200, deleted.text

    tile = await _carried(session, campaign_id, member)
    assert (tile.state, tile.trial_id) == ("open", None)
    assert await _finished(session, campaign_id) == finished - 1


@pytest.mark.parametrize(
    "drain", ["commit", "worker", "published", "published_worker", "sweep"]
)
async def test_a_carried_tile_reopens_when_its_forks_return_is_undone(
    drain, client, session, users, fake_catalogs, bundle_storage, tmp_path
) -> None:
    """Undoing a fork's return reopens the parent's tile carried on the fork's run, by
    its commit, the worker or the sweep, though the parent has no run of its own."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start_library(client, dataset_id, run)
    parent = await session.scalar(
        sa.select(Task)
        .join(CanonicalDatasetTask, CanonicalDatasetTask.task_id == Task.task_id)
        .where(
            CanonicalDatasetTask.dataset_id == UUID(dataset_id),
            CanonicalDatasetTask.ordinal == 2,
        )
    )
    parent_id = parent.task_id
    # The bench's tasks carry no stored bundle; a fork copies one, as imports store it.
    await _declares(session, bundle_storage, tmp_path, parent_id, "")
    fork_id, fork_benchmark = await _fork_into_benchmark(client, parent, user=USER)
    [job] = await _outside(
        client, session, {"custom_benchmark_id": fork_benchmark}, run, [UUID(fork_id)]
    )
    scored = (await _land(session, job, reward=0.5)).trial_id
    if drain in ("published", "published_worker", "sweep"):
        # On Community the fork's run stays readable, so only its lineage is lost.
        await _publish(client, str(fork_benchmark))
    returned = await client.post(
        f"/forks/{fork_id}/return-runs", headers=as_user(CURATOR)
    )
    assert returned.status_code == 200, returned.text
    await reconcile_campaigns(session)
    tile = await _carried(session, started["campaign_id"], parent_id)
    assert (tile.state, tile.trial_id) == ("finished", scored)
    assert not await session.scalar(
        sa.select(sa.exists().where(Trial.task_id == parent_id))
    )
    # While the return stands, the sweep leaves the carry alone; a reopen there would
    # be re-adopted in the same pass, so its write time is what shows it.
    kept = tile.updated_at
    await reconcile_campaigns(session)
    tile = await _carried(session, started["campaign_id"], parent_id)
    assert (tile.state, tile.trial_id, tile.updated_at) == ("finished", scored, kept)

    if drain in ("commit", "published"):
        undone = await client.delete(
            f"/forks/{fork_id}/return-runs", headers=as_user(CURATOR)
        )
        assert undone.status_code == 204, undone.text
    elif drain == "sweep":
        # A return undone before this rule shipped left its tile finished with its row
        # drained, so only the reconcile's carry read is left to reopen it.
        await session.execute(
            sa.delete(TaskRunReturn).where(TaskRunReturn.fork_task_id == UUID(fork_id))
        )
        await session.commit()
        await reconcile_campaigns(session)
    else:
        # Left uncommitted, the row waits for the worker, as a bulk commit's rows do.
        await undo_return(session, UUID(fork_id))
        await session.flush()
        await score_projection.drain_queued(worker_sessions(session))

    tile = await _carried(session, started["campaign_id"], parent_id)
    assert (tile.state, tile.trial_id) == ("open", None)


async def test_a_tile_carried_on_its_tasks_older_version_survives_the_sweep(
    client, session, users, fake_catalogs
) -> None:
    """A tile carried on an earlier version of its own task keeps that run when the
    reconcile weighs every carry, as the leaderboard still counts it there."""
    campaign_id, older, newer, _ = await _convert_older_version(
        client, session, fake_catalogs
    )
    ran = await session.scalar(sa.select(Task.version).where(Task.task_id == older))
    pinned = await session.scalar(sa.select(Task.version).where(Task.task_id == newer))
    assert ran < pinned
    tile = await _carried(session, campaign_id, newer)
    # A reopen would be re-adopted in the same pass, so its write time is what shows it.
    held = (tile.state, tile.trial_id, tile.updated_at)
    assert held[0] == "finished"

    await reconcile_campaigns(session)

    tile = await _carried(session, campaign_id, newer)
    assert (tile.state, tile.trial_id, tile.updated_at) == held
