"""A benchmark grant that decides what the owner's board counts reaches the board."""

from uuid import uuid4

import sqlalchemy as sa
from test_custom_benchmark_leaderboard import _launch
from test_custom_benchmark_rounds_api import (
    OWNER,
    STRANGER,
    _benchmark,
    _digest,
    _trial,
)
from test_share_grant_owner_board import _means, _reads
from test_stored_leaderboard_page import _body

from ge_api.db.tables import CustomBenchmark, CustomBenchmarkTask, Task, User
from ge_api.testing import as_user, build_benchmark_boards, drain_score_queue
from ge_core.models.task import TaskVisibility

#: The grantee's address, which a grant by email resolves.
EMAIL = "grantee@example.com"


class SetupStop(AssertionError):
    """The scene never reached its crossing, so no grant was tested."""


async def _lend(session, owner, task):
    """A benchmark of *owner* whose one member is *task*, so a grant on it is the only
    way its grantee reads *task*."""
    lender = CustomBenchmark(
        owner_id=owner,
        name=f"lender-{uuid4().hex}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(lender)
    await session.flush()
    session.add(
        CustomBenchmarkTask(
            benchmark_id=lender.benchmark_id,
            ordinal=0,
            task_id=task.task_id,
            task_digest=task.digest,
        )
    )
    await session.flush()
    return lender


async def _grant(client, lender, sharer, grantee, *, grant):
    """Grant *grantee* (who holds EMAIL) a View share of *lender* through its route, or
    revoke it, as *sharer*; a refusal is a setup stop."""
    path = f"/custom-benchmarks/{lender.benchmark_id}/shares"
    if grant:
        response = await client.put(
            path, headers=as_user(sharer), json={"email": EMAIL, "can_edit": False}
        )
    else:
        response = await client.delete(f"{path}/{grantee}", headers=as_user(sharer))
    if response.status_code != 204:
        raise SetupStop(
            f"the share route refused: {response.status_code} {response.text}"
        )


async def _regrade_on_a_lent_version(session):
    """OWNER's benchmark whose regrade ran on a private successor version that only a
    grant on STRANGER's other benchmark lets them read: the benchmark and that other."""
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
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(successor)
    await session.flush()
    old.visibility = TaskVisibility.PRIVATE
    old.superseded_by_task_id = successor.task_id
    lender = await _lend(session, STRANGER, successor)
    group = await _launch(session, benchmark, tasks, tasks)
    source, graded = await _trial(session, group, old, reward=0.25)
    regrade, _ = await _trial(session, group, successor, member=False, reward=0.75)
    regrade.retry_of_trial_id = graded.trial_id
    regrade.source_agent_job_id = source.job_id
    await session.flush()
    return benchmark, lender


async def test_a_benchmark_grant_reaches_the_owners_stored_legacy_board(
    client, session, users, monkeypatch
):
    """The owner's regrade on a version only another benchmark's grant lets them read
    does not count until it is granted; the grant, a revoke and a re-grant must each
    leave the stored board equal to the live computation."""
    benchmark, lender = await _regrade_on_a_lent_version(session)
    await session.execute(
        sa.update(User).where(User.user_id == OWNER).values(email=EMAIL)
    )
    await drain_score_queue(session)
    await build_benchmark_boards(session, benchmark)
    stored, live = await _reads(client, monkeypatch, benchmark)
    if stored.status_code != 200 or stored.json()["computed_at"] is None:
        raise SetupStop(f"no stored page before the grant: {stored.text[:200]}")
    if _means(stored) != [] or _means(live) != []:
        raise SetupStop(f"the regrade counts before any grant: {_means(live)}")
    await _grant(client, lender, STRANGER, OWNER, grant=True)
    await drain_score_queue(session)
    stored, live = await _reads(client, monkeypatch, benchmark)
    if _means(live) != [0.75]:
        raise SetupStop(f"the grant does not make the regrade count: {_means(live)}")
    assert _body(stored) == _body(live) and _means(stored) == [0.75], (
        f"RED-WITNESS benchmark share grant: stored {_means(stored)} "
        f"live {_means(live)}"
    )
    assert stored.json()["computed_at"] is not None
    await _grant(client, lender, STRANGER, OWNER, grant=False)
    stored, live = await _reads(client, monkeypatch, benchmark)
    assert _body(stored) == _body(live) and _means(stored) == []
    await drain_score_queue(session)
    stored, live = await _reads(client, monkeypatch, benchmark)
    assert stored.json()["computed_at"] is not None and _means(stored) == []
    await _grant(client, lender, STRANGER, OWNER, grant=True)
    await drain_score_queue(session)
    stored, live = await _reads(client, monkeypatch, benchmark)
    assert _body(stored) == _body(live)
    assert stored.json()["computed_at"] is not None and _means(stored) == [0.75]
