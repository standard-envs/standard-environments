"""A task share that decides what the owner's board counts reaches the stored board."""

from pathlib import Path
from runpy import run_path
from uuid import uuid4

import sqlalchemy as sa
from custom_benchmark_leaderboard_support import _launch, _read
from custom_benchmark_rounds_api_support import (
    OWNER,
    STRANGER,
    _benchmark,
    _digest,
    _trial,
)
from test_stored_leaderboard_page import _body, _live

from ge_api.db.tables import ScoreRefreshQueue, Task
from ge_api.services.leaderboard_groups import LEGACY_GROUP_ID
from ge_api.testing import as_user, build_benchmark_boards, drain_score_queue
from ge_core.models.task import TaskVisibility

#: The statements of the migration that queues the family of each share already stored.
SHARE_MIGRATION = run_path(
    str(
        Path(__file__).parents[1]
        / "migrations/versions/20261126_task_share_marks_boards.py"
    )
)


async def _share(client, task, *, grant):
    """Grant the benchmark owner a share on *task*, or revoke it, as its author."""
    # Review (2026-11-26, STRANGER is not the author) does not hold: every caller passes
    # `successor`, which the fixture creates with `contributor_id=STRANGER`.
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


async def _regrade_on_a_successor(session):
    """A benchmark whose owner's regrade ran on a successor version that only a share
    lets them read: the benchmark and that successor task."""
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
    return benchmark, successor


async def _reads(client, monkeypatch, benchmark):
    """The owner's read of the legacy board, and the same read with the stored page
    switched off."""
    params = {"group_id": str(LEGACY_GROUP_ID)}
    stored = await _read(client, benchmark, **params)
    return stored, await _live(client, monkeypatch, benchmark, **params)


async def test_a_regranted_share_reaches_the_owners_stored_legacy_board(
    client, session, users, monkeypatch
):
    """The owner's regrade on a version they cannot read does not count; after revoke,
    a rebuild and a re-grant, the stored board must equal the live computation."""
    benchmark, successor = await _regrade_on_a_successor(session)
    await _share(client, successor, grant=True)
    await drain_score_queue(session)
    await build_benchmark_boards(session, benchmark)
    stored, live = await _reads(client, monkeypatch, benchmark)
    assert stored.json()["computed_at"] is not None
    assert _body(stored) == _body(live) and _means(stored) == [0.75]
    await _share(client, successor, grant=False)
    stored, live = await _reads(client, monkeypatch, benchmark)
    assert _body(stored) == _body(live) and _means(stored) == []
    await drain_score_queue(session)
    stored, live = await _reads(client, monkeypatch, benchmark)
    assert stored.json()["computed_at"] is not None and _means(stored) == []
    await _share(client, successor, grant=True)
    await drain_score_queue(session)
    stored, live = await _reads(client, monkeypatch, benchmark)
    assert _body(stored) == _body(live)
    assert stored.json()["computed_at"] is not None and _means(stored) == [0.75]


async def test_the_backfill_rebuilds_a_board_built_before_its_share(
    client, session, users, monkeypatch
):
    """A share stored before the triggers leaves the owner's board without its regrade;
    the drain of the backfill's queue row rebuilds it to the live computation."""
    benchmark, successor = await _regrade_on_a_successor(session)
    await drain_score_queue(session)
    await build_benchmark_boards(session, benchmark)
    stored, live = await _reads(client, monkeypatch, benchmark)
    assert stored.json()["computed_at"] is not None and _means(stored) == []
    # As before the triggers: the share exists and no queue row records it.
    await _share(client, successor, grant=True)
    await session.execute(sa.delete(ScoreRefreshQueue))
    stored, live = await _reads(client, monkeypatch, benchmark)
    assert _means(stored) == [] and _means(live) == [0.75]
    await session.execute(sa.text(SHARE_MIGRATION["QUEUE_SHARED"]))
    await drain_score_queue(session)
    stored, live = await _reads(client, monkeypatch, benchmark)
    assert _body(stored) == _body(live)
    assert stored.json()["computed_at"] is not None and _means(stored) == [0.75]
