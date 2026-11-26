"""A version added to a benchmark others read reaches the boards that count it."""

from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_benchmark_share_grant_owner_board import (
    EMAIL,
    SetupStop,
    _grant,
    _lend,
)
from test_custom_benchmark_leaderboard import _launch
from test_custom_benchmark_rounds_api import (
    ADMIN,
    OWNER,
    STRANGER,
    _benchmark,
    _digest,
    _trial,
)
from test_share_grant_owner_board import _means, _reads
from test_stored_leaderboard_page import _body

from ge_api.db.tables import CustomBenchmarkTask, ScoreRefreshQueue, Task, User
from ge_api.services.analyze_rebuild import rebuild_all_marked
from ge_api.services.lock_order import forget_for_harness
from ge_api.services.score_drain import set_score_drain_starter
from ge_api.services.score_projection import project_queued
from ge_api.testing import (
    as_user,
    build_benchmark_boards,
    drain_score_queue,
    worker_sessions,
)
from ge_core.models.task import TaskVisibility


async def _version(session, author, org, name, version):
    """One private version of org/name that *author* wrote."""
    task = Task(
        org=org,
        name=name,
        version=version,
        digest=_digest(f"{name}-{version}-{uuid4()}"),
        archive_digest=_digest(f"archive-{uuid4()}"),
        contributor_id=author,
        title=f"{name} v{version}",
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(task)
    await session.flush()
    return task


async def _scene(session, author, count=1):
    """OWNER's benchmark with a regrade on a private successor *author* wrote, so it
    counts only where a benchmark holding that successor is readable: it and them."""
    benchmark, tasks = await _benchmark(session, count)
    benchmark.leaderboard_ignore_task_versions = True  # a regrade matches by org/name
    successors = []
    for old in tasks:
        successor = await _version(session, author, old.org, old.name, 2)
        old.visibility = TaskVisibility.PRIVATE
        old.superseded_by_task_id = successor.task_id
        successors.append(successor)
    group = await _launch(session, benchmark, tasks, tasks)
    for old, successor in zip(tasks, successors, strict=True):
        source, graded = await _trial(session, group, old, reward=0.25)
        regrade, _ = await _trial(session, group, successor, member=False, reward=0.75)
        regrade.retry_of_trial_id = graded.trial_id
        regrade.source_agent_job_id = source.job_id
    await session.flush()
    return benchmark, successors


async def _holder(session, owner):
    """A benchmark of *owner* with one spare member, which holds no version a scene's
    board counts."""
    spare = await _version(session, owner, owner, f"spare-{uuid4().hex}", 1)
    return await _lend(session, owner, spare)


async def _append(client, benchmark, author, versions):
    """Append *versions* to *benchmark* through its route as *author*; a refusal is a
    setup stop."""
    response = await client.post(
        f"/custom-benchmarks/{benchmark.benchmark_id}/tasks/append",
        json={
            "tasks": [{"task_id": str(v.task_id), "digest": v.digest} for v in versions]
        },
        headers=as_user(author),
    )
    if response.status_code != 200:
        raise SetupStop(
            f"the append route refused: {response.status_code} {response.text}"
        )


async def _built(client, session, monkeypatch, benchmark):
    """Build OWNER's boards after a drain, then read stored and live; both must be
    empty, as the scene counts no regrade yet."""
    await drain_score_queue(session)
    await build_benchmark_boards(session, benchmark)
    stored, live = await _reads(client, monkeypatch, benchmark)
    if stored.status_code != 200 or stored.json()["computed_at"] is None:
        raise SetupStop(f"no stored page before the add: {stored.text[:200]}")
    if _means(stored) != [] or _means(live) != []:
        raise SetupStop(f"a regrade counts before the add: {_means(live)}")
    return stored


async def _after_add(client, session, monkeypatch, benchmark, label):
    """Drain, then compare the stored page with live."""
    await drain_score_queue(session)
    await _stored_is_live(client, monkeypatch, benchmark, label)


async def _stored_is_live(client, monkeypatch, benchmark, label):
    """Read stored and live; live must now count a regrade, and the stored page must
    equal it."""
    stored, live = await _reads(client, monkeypatch, benchmark)
    if not _means(live):
        raise SetupStop(f"the add does not make a regrade count: {_means(live)}")
    assert _body(stored) == _body(live) and _means(stored) == _means(live), (
        f"RED-WITNESS {label}: stored {_means(stored)} live {_means(live)}"
    )
    assert stored.json()["computed_at"] is not None


async def _share_with_owner(client, session, lender):
    """Give OWNER the address a grant by email resolves, and grant a View share."""
    await session.execute(
        sa.update(User).where(User.user_id == OWNER).values(email=EMAIL)
    )
    await _grant(client, lender, STRANGER, OWNER, grant=True)


async def test_an_append_to_a_shared_benchmark_reaches_the_grantees_stored_board(
    client, session, users, monkeypatch
):
    """A regrade on a version OWNER cannot read counts once it joins a benchmark shared
    with them; their stored board must equal the live computation."""
    benchmark, [successor] = await _scene(session, STRANGER)
    lender = await _holder(session, STRANGER)
    await _share_with_owner(client, session, lender)
    await _built(client, session, monkeypatch, benchmark)
    await _append(client, lender, STRANGER, [successor])
    await _after_add(client, session, monkeypatch, benchmark, "shared add")


@pytest.fixture
async def drain_starter():
    """Name a drain starter, as the app does, so a bulk add leaves its rows queued."""

    async def start() -> None:
        """Start nothing; the test drains the queue itself."""

    set_score_drain_starter(start)
    yield
    set_score_drain_starter(None)


async def test_one_append_of_two_families_reaches_the_stored_board(
    client, session, users, monkeypatch, drain_starter
):
    """The same, with two added families and a drain starter named, as in the app: their
    rows wait for the drain, which marks the board."""
    benchmark, successors = await _scene(session, STRANGER, count=2)
    lender = await _holder(session, STRANGER)
    await _share_with_owner(client, session, lender)
    await _built(client, session, monkeypatch, benchmark)
    await _append(client, lender, STRANGER, successors)
    waiting = await session.scalar(
        sa.select(sa.func.count()).where(
            sa.tuple_(ScoreRefreshQueue.task_org, ScoreRefreshQueue.task_name).in_(
                [(version.org, version.name) for version in successors]
            )
        )
    )
    await _after_add(client, session, monkeypatch, benchmark, "two-family add")
    assert waiting == len(successors), (
        f"DEFERRED two-family add: {waiting} of {len(successors)} rows queued"
    )


async def test_an_append_to_a_published_benchmark_reaches_every_stored_board(
    client, session, users, monkeypatch
):
    """An admin publishes a benchmark, then appends a version OWNER's regrade ran on:
    every signed-in account now reads it, so OWNER's stored board must equal live."""
    benchmark, [successor] = await _scene(session, ADMIN)
    lender = await _holder(session, ADMIN)
    published = await client.post(
        f"/custom-benchmarks/{lender.benchmark_id}/publish", headers=as_user(ADMIN)
    )
    if published.status_code != 200:
        raise SetupStop(f"the publish route refused: {published.status_code}")
    await _built(client, session, monkeypatch, benchmark)
    await _append(client, lender, ADMIN, [successor])
    await _after_add(client, session, monkeypatch, benchmark, "public add")


_HELD_KEY = "contended-add-held"


async def _ask_held(session):
    """Ask the advisory key `_HELD_KEY` names, which waits while another holds it."""
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtext(:key))").bindparams(
            key=_HELD_KEY
        )
    )


async def _wait_lost(session, families):
    """The family wait, asked on a key another connection holds, past its timeout."""
    await session.execute(sa.text("SET LOCAL lock_timeout = '250ms'"))
    await _ask_held(session)


async def test_a_contended_append_still_reaches_the_stored_board(
    client, session, users, engine, monkeypatch
):
    """After an append's projection loses its family wait, the start pass retakes its
    rows and the stored board equals live; the real wait is the guard's."""
    benchmark, [successor] = await _scene(session, STRANGER)
    lender = await _holder(session, STRANGER)
    await _share_with_owner(client, session, lender)
    await _built(client, session, monkeypatch, benchmark)
    # This session holds the family's own key, so the wait is lost on another key.
    async with async_sessionmaker(engine)() as holding:
        await _ask_held(holding)
        with monkeypatch.context() as lost:
            lost.setattr("ge_api.services.score_projection.lock_families", _wait_lost)
            await _append(client, lender, STRANGER, [successor])
    stamped = await session.scalar(
        sa.select(sa.func.count()).where(
            ScoreRefreshQueue.task_org == successor.org,
            ScoreRefreshQueue.task_name == successor.name,
            ScoreRefreshQueue.failed_at.is_not(None),
        )
    )
    forget_for_harness(session)  # stands in for the route's commit
    await project_queued(worker_sessions(session))  # the start pass
    await session.flush()
    await rebuild_all_marked(worker_sessions(session))
    await _stored_is_live(client, monkeypatch, benchmark, "contended add")
    assert stamped, "FAILURE-PATH contended add: no row was stamped before the retake"


async def test_removing_a_member_from_a_shared_benchmark_leaves_the_stored_board_live(
    client, session, users, monkeypatch
):
    """The remove direction needs no queue row: a viewer who loses a version a stored
    page covered is sent to the live computation, so stored equals live."""
    benchmark, [successor] = await _scene(session, STRANGER)
    lender = await _holder(session, STRANGER)
    session.add(
        CustomBenchmarkTask(
            benchmark_id=lender.benchmark_id,
            ordinal=1,
            task_id=successor.task_id,
            task_digest=successor.digest,
        )
    )
    await session.flush()
    await _share_with_owner(client, session, lender)
    await drain_score_queue(session)
    await build_benchmark_boards(session, benchmark)
    stored, live = await _reads(client, monkeypatch, benchmark)
    if _means(stored) != [0.75] or _means(live) != [0.75]:
        raise SetupStop(f"the share does not make it count: {_means(live)}")
    members = list(
        await session.scalars(
            sa.select(CustomBenchmarkTask.task_id)
            .where(CustomBenchmarkTask.benchmark_id == lender.benchmark_id)
            .order_by(CustomBenchmarkTask.ordinal)
        )
    )
    kept = [task_id for task_id in members if task_id != successor.task_id]
    removed = await client.put(
        f"/custom-benchmarks/{lender.benchmark_id}/tasks",
        json={
            "task_ids": [str(task_id) for task_id in kept],
            "expected_task_ids": [str(task_id) for task_id in members],
        },
        headers=as_user(STRANGER),
    )
    if removed.status_code != 200:
        raise SetupStop(
            f"the order route refused: {removed.status_code} {removed.text}"
        )
    stored, live = await _reads(client, monkeypatch, benchmark)
    assert _body(stored) == _body(live) and _means(stored) == [], (
        f"RED-WITNESS remove: stored {_means(stored)} live {_means(live)}"
    )


async def test_an_append_to_a_private_unshared_benchmark_marks_no_other_board(
    client, session, users, monkeypatch
):
    """With no share and no publication, no account beyond the owner reads the new
    member, so OWNER's stored board is neither marked nor rebuilt."""
    benchmark, [successor] = await _scene(session, STRANGER)
    lender = await _holder(session, STRANGER)
    before = (await _built(client, session, monkeypatch, benchmark)).json()
    await _append(client, lender, STRANGER, [successor])
    marked, _ = await _reads(client, monkeypatch, benchmark)
    assert marked.json()["scores_updating"] is False, "RED-WITNESS narrow: board marked"
    await drain_score_queue(session)
    stored, live = await _reads(client, monkeypatch, benchmark)
    assert stored.json()["computed_at"] == before["computed_at"], (
        "RED-WITNESS narrow: board rebuilt"
    )
    assert _body(stored) == _body(live) and _means(stored) == []
