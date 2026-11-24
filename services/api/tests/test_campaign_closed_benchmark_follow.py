"""Closing a published benchmark reopens, in that write's own commit, each carried tile
whose trial counted only through its publication; no campaign sweep runs."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from run_groups_api_support import USER
from test_campaign_carried_follow import _drop_member, _finished, _members
from test_campaigns_api import ADMIN, _cells
from test_campaigns_convert_api import _carried, _convert_private_member
from test_campaigns_custom_api import _publish

from ge_api.db.tables import CustomBenchmark, CustomBenchmarkTask, Task
from ge_api.testing import as_user


async def _close(client, benchmark_id: UUID, close: str) -> None:
    """An admin unpublishes, archives or deletes the benchmark by its own route."""
    path = f"/custom-benchmarks/{benchmark_id}"
    if close == "delete":
        preview = await client.post(f"{path}/delete/preview", headers=as_user(ADMIN))
        assert preview.status_code == 200, preview.text
        closed = await client.post(
            f"{path}/delete",
            json={"preview_token": preview.json()["preview_token"]},
            headers=as_user(ADMIN),
        )
    else:
        closed = await client.post(f"{path}/{close}", headers=as_user(ADMIN))
    assert closed.status_code == 200, closed.text


async def _publish_holding(client, session, source_id: UUID, member: UUID) -> UUID:
    """A new published benchmark, on *source_id*'s taxonomy, that holds *member*."""
    source = await session.get(CustomBenchmark, source_id, populate_existing=True)
    task = await session.get(Task, member, populate_existing=True)
    holder = CustomBenchmark(
        owner_id=USER,
        name=f"holder-{uuid4().hex[:6]}",
        domain_keys=source.domain_keys,
        capability_keys=source.capability_keys,
        taxonomy_version=source.taxonomy_version,
    )
    session.add(holder)
    await session.flush()
    session.add(
        CustomBenchmarkTask(
            benchmark_id=holder.benchmark_id,
            ordinal=0,
            task_id=member,
            task_digest=task.digest,
        )
    )
    holder_id = holder.benchmark_id
    await session.commit()
    await _publish(client, str(holder_id))
    return holder_id


async def _held_by(client, session, fake_catalogs, holders: int) -> tuple:
    """A campaign whose carried tile rests on a private member's trial that only
    *holders* published benchmarks share once its own benchmark drops the member."""
    campaign_id, member, _ = await _convert_private_member(
        client, session, fake_catalogs
    )
    benchmark_id, members = await _members(session, campaign_id)
    held = [
        await _publish_holding(client, session, benchmark_id, member)
        for _ in range(holders)
    ]
    await _drop_member(client, benchmark_id, members, member)
    tile = await _carried(session, campaign_id, member)
    assert (tile.state, tile.trial_id is not None) == ("finished", True)
    return campaign_id, member, held


@pytest.mark.parametrize("close", ["unpublish", "archive", "delete"])
async def test_closing_the_only_publication_of_a_carried_trial_reopens_its_tile(
    close, client, session, users, fake_catalogs
) -> None:
    """The one benchmark that still publishes the member closes, so the carried tile
    reopens and leaves the tally in that commit, and the campaign's other tile stays."""
    campaign_id, member, [held] = await _held_by(client, session, fake_catalogs, 1)
    finished = await _finished(session, campaign_id)
    [other] = [t for t in await _cells(session, campaign_id) if t.task_id != member]
    kept = (other.task_id, other.state, other.trial_id, other.updated_at)

    await _close(client, held, close)

    tile = await _carried(session, campaign_id, member)
    assert (tile.state, tile.trial_id, tile.contributor_user_id) == ("open", None, None)
    assert await _finished(session, campaign_id) == finished - 1
    other = await _carried(session, campaign_id, kept[0])
    assert (other.task_id, other.state, other.trial_id, other.updated_at) == kept


@pytest.mark.parametrize("close", ["unpublish", "archive", "delete"])
async def test_closing_one_publication_leaves_a_tile_another_still_holds(
    close, client, session, users, fake_catalogs
) -> None:
    """A second published benchmark still shares the member, so closing the first
    leaves the campaign's rows and tally exactly as they were."""
    campaign_id, member, [first, _] = await _held_by(client, session, fake_catalogs, 2)
    finished = await _finished(session, campaign_id)
    before = [
        (t.task_id, t.state, t.trial_id, t.updated_at)
        for t in await _cells(session, campaign_id)
    ]

    await _close(client, first, close)

    after = [
        (t.task_id, t.state, t.trial_id, t.updated_at)
        for t in await _cells(session, campaign_id)
    ]
    assert after == before
    assert await _finished(session, campaign_id) == finished
