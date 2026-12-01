"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

from uuid import UUID

import sqlalchemy as sa
from campaigns_api_support import ADMIN, _bench, _range
from run_groups_api_support import USER

from ge_api.db.tables import (
    CanonicalDatasetTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    Task,
)
from ge_api.services.bundles import archive_dir
from ge_api.testing import as_user, write_bundle
from ge_core.models.task import TaskVisibility


async def _community(client, session, fake_catalogs, *, count: int = 6):
    """A published custom benchmark whose members are its owner's private tasks, as
    production's Community benchmark is, and the starter's launch over it."""
    dataset_id, run = await _bench(client, session, fake_catalogs, count=count)
    tasks = list(
        await session.scalars(
            sa.select(Task)
            .join(CanonicalDatasetTask, CanonicalDatasetTask.task_id == Task.task_id)
            .where(CanonicalDatasetTask.dataset_id == UUID(dataset_id))
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    benchmark = CustomBenchmark(
        owner_id=ADMIN,
        name="Community campaign",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(benchmark)
    await session.flush()
    task_ids = [task.task_id for task in tasks]
    for ordinal, task in enumerate(tasks):
        task.contributor_id = ADMIN
        task.visibility = TaskVisibility.PRIVATE
        session.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=ordinal,
                task_id=task.task_id,
                task_digest=task.digest,
            )
        )
    await session.commit()
    benchmark_id = str(benchmark.benchmark_id)
    await _publish(client, benchmark_id)
    return benchmark_id, run, task_ids


async def _publish(client, benchmark_id: str, *, published: bool = True) -> None:
    """Publish or unpublish as an admin."""
    action = "publish" if published else "unpublish"
    response = await client.post(
        f"/custom-benchmarks/{benchmark_id}/{action}", headers=as_user(ADMIN)
    )
    assert response.status_code == 200, response.text


async def _start(client, benchmark_id, run, *, first=0, last=1) -> dict:
    """Start a campaign on the custom benchmark as the starter."""
    started = await client.post(
        "/campaigns",
        json=_range(run, first, last, "start", custom_benchmark_id=benchmark_id),
        headers=as_user(USER),
    )
    assert started.status_code == 202, started.text
    return started.json()


async def _push_fix(client, session, tmp_path, task_id: UUID) -> UUID:
    """Push a fixed version of the member *task_id* as its admin owner does from
    `se push`; the new version's id."""
    old = await session.get(Task, task_id)
    assert old is not None
    root = write_bundle(tmp_path / f"fix-{task_id}", name=f"{old.org}/{old.name}")
    (root / "instruction.md").write_text(f"A fixed version of {old.name}.\n")
    response = await client.post(
        "/bundles",
        files={"bundle": ("b.tar.gz", archive_dir(root), "application/gzip")},
        headers=as_user(ADMIN),
    )
    assert response.status_code == 201, response.text
    return UUID(response.json()["task"]["task_id"])


async def _newer_ids(client, group_id: str) -> list[str]:
    """The failed tasks of the starter's group that have a newer version to run."""
    state = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    assert state.status_code == 200, state.text
    return state.json()["newer_version_task_ids"]
