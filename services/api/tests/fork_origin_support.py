"""A fork's task read names its origin version and the origin's newer accepted one."""

from __future__ import annotations

from pathlib import Path

from ge_api.db.tables import Task
from ge_api.services.bundles import ingest_bundle
from ge_api.testing import as_user, write_bundle
from ge_core.models.review import ReviewState
from ge_core.ports.identity import Principal, Role

OWNER = "dev-reviewer"
FORKER = "dev-contributor"
ADMIN = "dev-admin"
NEW_BENCHMARK = {
    "name": "Tuning set",
    "domain_keys": ["software_computing"],
    "capability_keys": ["coding_software_maintenance"],
}


async def _origin_version(
    session,
    storage,
    root: Path,
    *,
    text: str | None = None,
    state: ReviewState = ReviewState.ACCEPTED,
    name: str = "acme/widget",
    pusher: str = OWNER,
) -> Task:
    """One version of *name* pushed by *pusher*, in the review state given."""
    write_bundle(root, name=name)
    if text is not None:
        (root / "instruction.md").write_text(f"{text}\n")
    task = (
        await ingest_bundle(
            session,
            storage,
            Principal(user_id=pusher, role=Role.CONTRIBUTOR),
            root,
            layered=True,
        )
    ).task
    task.state = state
    await session.flush()
    return task


async def _fork_into_benchmark(
    client, origin: Task, name: str = "Tuning set", user: str = FORKER
) -> tuple[str, str]:
    """*user* forks *origin* into a new benchmark *name*; returns the fork's and the
    benchmark's ids."""
    response = await client.post(
        "/forks",
        json={
            "task_ids": [str(origin.task_id)],
            "new_benchmark": {**NEW_BENCHMARK, "name": name},
        },
        headers=as_user(user),
    )
    assert response.status_code == 201, response.text
    body = response.json()
    return body["forks"][0]["task_id"], body["benchmark"]["benchmark_id"]


async def _read(client, path: str, user: str = FORKER, **params) -> dict:
    """GET *path* as *user* and return the JSON body."""
    response = await client.get(path, params=params, headers=as_user(user))
    assert response.status_code == 200, response.text
    return response.json()


async def _origin_everywhere(client, fork_id: str, benchmark_id: str) -> list:
    """`fork_origin` as the task page, task detail, benchmark and Forks list read it."""
    page = await _read(client, f"/tasks/{fork_id}/workspace")
    detail = await _read(client, f"/tasks/{fork_id}")
    members = await _read(client, f"/custom-benchmarks/{benchmark_id}/tasks")
    forks = await _read(client, "/tasks", contributor_id=FORKER, forked="true")
    return [
        page["task"]["fork_origin"],
        detail["fork_origin"],
        members["items"][0]["task"]["fork_origin"],
        forks["items"][0]["fork_origin"],
    ]


async def _fork_all(client, origins: list[Task]) -> tuple[list[dict], str]:
    """FORKER forks every origin into one new benchmark; returns the forks' reads, in
    *origins* order, and the benchmark's id."""
    response = await client.post(
        "/forks",
        json={
            "task_ids": [str(origin.task_id) for origin in origins],
            "new_benchmark": NEW_BENCHMARK,
        },
        headers=as_user(FORKER),
    )
    assert response.status_code == 201, response.text
    body = response.json()
    return body["forks"], body["benchmark"]["benchmark_id"]


def _behind(fork: dict) -> dict:
    """The row behind-forks lists for *fork*, behind its origin's v1 by v2."""
    return {
        "task_id": fork["task_id"],
        "org": fork["org"],
        "name": fork["name"],
        "from_version": 1,
        "to_version": 2,
    }
