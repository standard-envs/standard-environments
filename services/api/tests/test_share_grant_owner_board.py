"""A task share that decides what the owner's board counts reaches the stored board."""

from uuid import uuid4

import pytest
from test_custom_benchmark_leaderboard import _launch, _read
from test_custom_benchmark_rounds_api import (
    OWNER,
    STRANGER,
    _benchmark,
    _digest,
    _trial,
)
from test_stored_leaderboard_page import _body, _live

from ge_api.db.tables import Task
from ge_api.services.leaderboard_groups import LEGACY_GROUP_ID
from ge_api.testing import as_user, build_benchmark_boards, drain_score_queue
from ge_core.models.task import TaskVisibility


async def _share(client, task, *, grant):
    """Grant the benchmark owner a share on *task*, or revoke it, as its author."""
    path = f"/tasks/{task.task_id}/shares"
    if grant:
        response = await client.post(
            path, headers=as_user(STRANGER), json={"user_id": OWNER}
        )
        assert response.status_code == 201, response.text
    else:
        response = await client.delete(f"{path}/{OWNER}", headers=as_user(STRANGER))
        assert response.status_code == 204, response.text


def _means(response):
    """The mean score of each ranked row of a leaderboard read."""
    assert response.status_code == 200, response.text
    return [row["mean_score"] for row in response.json()["items"]]


async def test_a_regranted_share_reaches_the_owners_stored_legacy_board(
    client, session, users, monkeypatch
):
    """The owner's regrade on a version they cannot read does not count; after revoke,
    a rebuild and a re-grant, the stored board must equal the live computation."""
    benchmark, tasks = await _benchmark(session, 1)
    old = tasks[0]
    benchmark.leaderboard_ignore_task_versions = True  # a regrade matches by org/name
    successor = Task(
        org=old.org,
        name=old.name,
        version=2,
        digest=_digest(f"successor-{uuid4()}"),
        archive_digest=_digest(f"archive-{uuid4()}"),
        contributor_id=STRANGER,
        title="Successor",
        visibility=TaskVisibility.SHARED,
    )
    session.add(successor)
    await session.flush()
    old.visibility = TaskVisibility.PRIVATE
    old.superseded_by_task_id = successor.task_id
    group = await _launch(session, benchmark, tasks, tasks)
    source, graded = await _trial(session, group, old, reward=0.25)
    regrade, _ = await _trial(session, group, successor, member=False, reward=0.75)
    regrade.retry_of_trial_id = graded.trial_id
    regrade.source_agent_job_id = source.job_id
    await session.flush()
    await _share(client, successor, grant=True)
    await drain_score_queue(session)
    await build_benchmark_boards(session, benchmark)
    params = {"group_id": str(LEGACY_GROUP_ID)}

    async def reads():
        """The owner's read, and the same read with the stored page switched off."""
        stored = await _read(client, benchmark, **params)
        return stored, await _live(client, monkeypatch, benchmark, **params)

    stored, live = await reads()
    assert stored.json()["computed_at"] is not None
    assert _body(stored) == _body(live) and _means(stored) == [0.75]
    await _share(client, successor, grant=False)
    stored, live = await reads()
    assert stored.json()["computed_at"] is None and _means(stored) == [0.25]
    await build_benchmark_boards(session, benchmark)
    stored, live = await reads()
    assert stored.json()["computed_at"] is not None and _means(stored) == [0.25]
    await _share(client, successor, grant=True)
    await drain_score_queue(session)
    stored, live = await reads()
    if _body(stored) != _body(live):
        pytest.fail(
            "RED-WITNESS share re-grant: owner stored mean "
            f"{_means(stored)} != live mean {_means(live)}"
        )
