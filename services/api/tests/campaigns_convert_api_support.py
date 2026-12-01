"""Converting an incomplete leaderboard round into a campaign: the round's scored tasks
start as finished tiles, and the converter pledges the rest on the round's setup."""

from __future__ import annotations

from uuid import UUID, uuid4

import sqlalchemy as sa
from campaigns_custom_api_support import _publish
from custom_benchmark_publishing_support import _awaiting_review
from test_campaigns_api import _cells, _range
from test_private_round_completion_api import (
    _newer_version,
    _private_source,
    _standard_url,
)
from test_round_completion_api import (
    OTHER,
    ROUND_DIGEST,
    _completion_url,
    _own_api_key,
    _round_source,
)

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
    JobSubmission,
    Task,
)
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


async def _unreviewed_successor(session, task: Task, job: JobSubmission) -> UUID:
    """A newer version of *task*'s family generated by *job* and still awaiting its
    security review, so no trial on it is public."""
    newer = _newer_version(task)
    session.add(newer)
    await session.flush()
    task.superseded_by_task_id = newer.task_id
    await _awaiting_review(session, newer, job)
    return newer.task_id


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


def _standard_round(params: dict, group_id: str | None = None) -> dict:
    """The Standard round identity the row's panel sends for `params`."""
    return {
        "kind": "standard",
        "configuration_id": params["configuration_id"],
        "round_number": params.get("round_number", 1),
        **({"group_id": group_id} if group_id else {}),
    }
