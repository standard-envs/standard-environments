"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

from ge_api.db.tables import CustomBenchmark, Task
from ge_api.services.custom_benchmarks import append_forks
from ge_api.services.lock_order import forget_for_harness
from ge_api.services.score_projection import project_before_locks
from ge_api.testing import as_user
from ge_core.models.review import ReviewState

#: The taxonomy route's body as the web tests serve it.
WEB_TAXONOMY = (
    Path(__file__).parents[3] / "web/src/data/__fixtures__/benchmark-taxonomy.json"
)

OWNER = "dev-contributor"
STRANGER = "dev-reviewer"
ADMIN = "dev-admin"

BODY = {
    "name": "My agents benchmark",
    "description": "Forks I am tuning",
    "domain_keys": ["software_computing", "business_operations"],
    "capability_keys": ["coding_software_maintenance"],
    "environment_keys": ["terminal_shell"],
    "tags": ["tuning", " tuning ", ""],
}


async def _create(client, body=None, user=OWNER):
    """Create a benchmark over the API and return its body; anything but 201 fails."""
    response = await client.post(
        "/custom-benchmarks", json=body or BODY, headers=as_user(user)
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _forks(session, owner: str, count: int) -> list[Task]:
    """Add `count` forks of one parent under `owner`, as the fork service does; each
    batch is its own request and commit, which this session stands in for."""
    forget_for_harness(session)
    parent = Task(
        org="acme",
        name=f"parent-{uuid4().hex[:8]}",
        version=1,
        digest="sha256:" + uuid4().hex + uuid4().hex,
        contributor_id=owner,
        title="Parent",
    )
    session.add(parent)
    await session.flush()
    forks = [
        Task(
            org=owner,
            name=f"{parent.name}-fork-{index}",
            version=1,
            digest="sha256:" + uuid4().hex + uuid4().hex,
            contributor_id=owner,
            title=f"Fork {index}",
            forked_from_digest=parent.digest,
        )
        for index in range(count)
    ]
    session.add_all(forks)
    await session.flush()
    return forks


async def _appended(session, benchmark, forks) -> None:
    """`append_forks` as the fork batch calls it: the forks' queued scores project, the
    benchmark's owners locked first, then it marks in a savepoint."""
    await session.flush()
    await project_before_locks(session, [benchmark.benchmark_id])
    async with session.begin_nested():
        await append_forks(session, benchmark, forks)


async def _benchmark_with_forks(session, client, count: int):
    """Create a benchmark holding `count` fresh forks; returns its id and the forks."""
    created = await _create(client)
    benchmark = await session.get(CustomBenchmark, created["benchmark_id"])
    forks = await _forks(session, OWNER, count)
    await _appended(session, benchmark, forks)
    return created["benchmark_id"], forks


def _versions(tasks) -> list[dict]:
    """The exact versions of *tasks* as a create or append body names them."""
    return [{"task_id": str(task.task_id), "digest": task.digest} for task in tasks]


def _runnable(tasks: list[Task]) -> list[Task]:
    """Give *tasks* a stored bundle and an accepted review, so each reads runnable."""
    for task in tasks:
        task.archive_digest = "sha256:" + uuid4().hex + uuid4().hex
        task.state = ReviewState.ACCEPTED
    return tasks


async def _ask_match(client, tasks: list[Task], user: str = OWNER):
    """POST the exact versions of *tasks* to the match route as *user*."""
    return await client.post(
        "/custom-benchmarks/match",
        json={
            "tasks": [
                {"task_id": str(task.task_id), "digest": task.digest} for task in tasks
            ]
        },
        headers=as_user(user),
    )


async def _match(client, tasks: list[Task], user: str = OWNER):
    """The benchmark the match route names for *tasks*; anything but 200 fails."""
    response = await _ask_match(client, tasks, user)
    assert response.status_code == 200, response.text
    return response.json()["benchmark"]
