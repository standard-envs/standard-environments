"""A carried tile follows a change to its own trial's evidence in that change's commit,
with no campaign sweep."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from run_groups_api_support import USER
from test_campaigns_api import ADMIN, _cells
from test_campaigns_convert_api import (
    _carried,
    _convert_older_version,
    _convert_private_member,
    _hide,
)
from test_campaigns_custom_api import _publish

from ge_api.db.tables import (
    Campaign,
    CustomBenchmark,
    CustomBenchmarkTask,
    Task,
)
from ge_api.services.custom_benchmarks import replace_owned_tasks
from ge_api.testing import as_user, drain_score_queue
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


async def _drop_member(
    client, benchmark_id: UUID, members, member: UUID, session=None
) -> None:
    """An admin removes *member* from the benchmark's task list: by the task-list route,
    or with *session* as a repository import's sync does (`replace_owned_tasks`)."""
    if session is not None:
        # A repository import holds only its owner's versions (`_owned_versions`).
        owner = sa.select(CustomBenchmark.owner_id).where(
            CustomBenchmark.benchmark_id == benchmark_id
        )
        await session.execute(
            sa.update(Task)
            .where(Task.task_id.in_(members))
            .values(contributor_id=owner.scalar_subquery())
        )
        digests = dict(
            (
                await session.execute(
                    sa.select(
                        CustomBenchmarkTask.task_id, CustomBenchmarkTask.task_digest
                    ).where(CustomBenchmarkTask.benchmark_id == benchmark_id)
                )
            ).all()
        )
        admin = Principal(user_id=ADMIN, role=Role.ADMIN)
        kept = [(task, digests[task]) for task in members if task != member]
        await replace_owned_tasks(session, admin, benchmark_id, kept)
        await session.commit()
        return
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


@pytest.mark.parametrize("writer", ["task_list", "repo_import"])
async def test_a_carried_tile_reopens_when_its_private_member_leaves_the_benchmark(
    writer, client, session, users, fake_catalogs
) -> None:
    """A private member reads through its benchmark's publication alone, so dropping
    it from the member list, by either member writer, reopens its carried tile."""
    campaign_id, member, _ = await _convert_private_member(
        client, session, fake_catalogs
    )
    benchmark_id, members = await _members(session, campaign_id)
    finished = await _finished(session, campaign_id)

    direct = session if writer == "repo_import" else None
    await _drop_member(client, benchmark_id, members, member, direct)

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
