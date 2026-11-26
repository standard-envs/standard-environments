"""An admin's publish reaches another owner's stored board through `public_member()`; an
unpublish or archive never leaves that board counting a trial the owner cannot read."""

from uuid import uuid4

from test_custom_benchmark_leaderboard import _launch, _read
from test_custom_benchmark_rounds_api import (
    ADMIN,
    STRANGER,
    _benchmark,
    _digest,
    _trial,
)
from test_stored_leaderboard_page import _body, _live

from ge_api.db.tables import CustomBenchmark, CustomBenchmarkTask, Task
from ge_api.services.leaderboard_groups import LEGACY_GROUP_ID
from ge_api.testing import as_user, build_benchmark_boards, drain_score_queue
from ge_core.models.task import TaskVisibility


def _means(response):
    """The mean score of each ranked row of a leaderboard read."""
    assert response.status_code == 200, response.text
    return [row["mean_score"] for row in response.json()["items"]]


async def _regrade_in_another_benchmark(session):
    """The owner's benchmark and STRANGER's holder; the owner's regrade ran on a version
    the owner may read only while the holder is published."""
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
    holder = CustomBenchmark(
        owner_id=STRANGER,
        name=f"holder-{uuid4().hex}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(holder)
    await session.flush()
    session.add(
        CustomBenchmarkTask(
            benchmark_id=holder.benchmark_id,
            ordinal=0,
            task_id=successor.task_id,
            task_digest=successor.digest,
        )
    )
    group = await _launch(session, benchmark, tasks, tasks)
    source, graded = await _trial(session, group, old, reward=0.25)
    regrade, _ = await _trial(session, group, successor, member=False, reward=0.75)
    regrade.retry_of_trial_id = graded.trial_id
    regrade.source_agent_job_id = source.job_id
    await session.flush()
    return benchmark, holder


async def _admin(client, holder, action):
    """Publish, unpublish or archive *holder* through its route, as an admin."""
    response = await client.post(
        f"/custom-benchmarks/{holder.benchmark_id}/{action}", headers=as_user(ADMIN)
    )
    assert response.status_code == 200, response.text


async def _reads(client, monkeypatch, benchmark):
    """The owner's read of the legacy board, and the same read with the stored page
    switched off."""
    params = {"group_id": str(LEGACY_GROUP_ID)}
    stored = await _read(client, benchmark, **params)
    return stored, await _live(client, monkeypatch, benchmark, **params)


async def test_a_publish_reaches_the_owners_stored_board(
    client, session, users, monkeypatch
):
    """Before the publish the regrade's version is unreadable and the board counts
    nothing; after it, the stored board must equal the live computation."""
    benchmark, holder = await _regrade_in_another_benchmark(session)
    await drain_score_queue(session)
    await build_benchmark_boards(session, benchmark)
    stored, live = await _reads(client, monkeypatch, benchmark)
    assert stored.json()["computed_at"] is not None
    assert _body(stored) == _body(live) and _means(stored) == []
    await _admin(client, holder, "publish")
    await drain_score_queue(session)
    stored, live = await _reads(client, monkeypatch, benchmark)
    assert _body(stored) == _body(live)
    assert stored.json()["computed_at"] is not None and _means(stored) == [0.75]


async def _built_while_published(client, session, monkeypatch):
    """The owner's board built during the holder's publish, which counts the regrade."""
    benchmark, holder = await _regrade_in_another_benchmark(session)
    await _admin(client, holder, "publish")
    await drain_score_queue(session)
    await build_benchmark_boards(session, benchmark)
    stored, live = await _reads(client, monkeypatch, benchmark)
    assert stored.json()["computed_at"] is not None
    assert _body(stored) == _body(live) and _means(stored) == [0.75]
    return benchmark, holder


async def test_an_unpublish_reaches_the_owners_stored_board(
    client, session, users, monkeypatch
):
    """After the unpublish the owner may no longer read the regrade's version, so the
    board read must stop counting it, as the live computation does."""
    benchmark, holder = await _built_while_published(client, session, monkeypatch)
    await _admin(client, holder, "unpublish")
    await drain_score_queue(session)
    stored, live = await _reads(client, monkeypatch, benchmark)
    assert _body(stored) == _body(live) and _means(stored) == []


async def test_an_archive_reaches_the_owners_stored_board(
    client, session, users, monkeypatch
):
    """Archiving the published holder closes its members as an unpublish does, so the
    board read must stop counting the regrade, as the live computation does."""
    benchmark, holder = await _built_while_published(client, session, monkeypatch)
    await _admin(client, holder, "archive")
    await drain_score_queue(session)
    stored, live = await _reads(client, monkeypatch, benchmark)
    assert _body(stored) == _body(live) and _means(stored) == []
