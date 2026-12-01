"""Campaigns on a published custom benchmark: start and join on the real launch, a pin
a drop or reorder never moves (adds: `test_campaigns_custom_added.py`), and close."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from run_groups_api_support import USER
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_campaigns_api import ADMIN, _bench, _cells, _range

from ge_api.db.tables import (
    CanonicalDatasetTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    Task,
    User,
)
from ge_api.db.tables.catalog import EnvironmentImage
from ge_api.deps import get_session
from ge_api.services.bundles import archive_dir
from ge_api.services.campaign_reconcile import reconcile_campaigns
from ge_api.testing import SHARED_TASK_BUNDLE_DIR, as_user, write_bundle
from ge_core.models.catalog import ImageDigestSource, ImageOrigin
from ge_core.models.sandbox_images import CENTRAL_REPOSITORY
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus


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


async def _fail_and_return(session, group_id: UUID) -> None:
    """Fail every job of *group_id* with its retries spent, and let the reconcile give
    its tasks back, as a broken version's runs come back."""
    for job in await session.scalars(
        sa.select(JobSubmission)
        .join(
            RunGroupAttemptExecution,
            RunGroupAttemptExecution.job_id == JobSubmission.job_id,
        )
        .where(RunGroupAttemptExecution.group_id == group_id)
    ):
        job.status = job.terminal_status = RunStatus.FAILED
        job.failure_stage = "agent"
        job.failure_reason = "runner_transport"
        job.failure_retryable = True
    await session.execute(
        sa.update(RunGroupAttemptExecution)
        .where(RunGroupAttemptExecution.group_id == group_id)
        .values(
            automatic_retry_decision="retry_count_exhausted",
            automatic_retry_evaluated_at=datetime.now(UTC),
        )
    )
    await session.commit()
    await reconcile_campaigns(session)


async def _newer_ids(client, group_id: str) -> list[str]:
    """The failed tasks of the starter's group that have a newer version to run."""
    state = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    assert state.status_code == 200, state.text
    return state.json()["newer_version_task_ids"]


async def _use_latest(client, group_id: str, key: str):
    """POST Use latest version for the starter's group under *key*."""
    return await client.post(
        f"/run-groups/{group_id}/rerun",
        json={"idempotency_key": key, "scope": "newer_versions"},
        headers=as_user(USER),
    )


async def _use_latest_task(client, group_id: str, key: str, task_id):
    """POST Use latest version for one moved task of the starter's group."""
    return await client.post(
        f"/run-groups/{group_id}/rerun",
        json={
            "idempotency_key": key,
            "scope": "newer_versions",
            "newer_task_id": str(task_id),
        },
        headers=as_user(USER),
    )


async def _seed_committed(seed) -> None:
    """The starter and admin rows, and the published image the pushed fix's bundle
    names, which the shared session's fixtures write for the other tests."""
    base = (SHARED_TASK_BUNDLE_DIR / "environment" / "Dockerfile").read_text()
    reference = base.split("FROM ", 1)[1].split()[0]
    name, tag = reference.rsplit(":", 1)
    seed.add_all(
        [
            User(user_id=USER, role=Role.CONTRIBUTOR, display_name="Starter"),
            User(user_id=ADMIN, role=Role.ADMIN, display_name="Admin"),
            EnvironmentImage(
                reference=reference,
                repository=f"{CENTRAL_REPOSITORY}/{name.rsplit('/', 1)[-1]}",
                tag=tag,
                registry_host=CENTRAL_REPOSITORY.split("/", 1)[0],
                resolved_digest="sha256:" + "5" * 64,
                digest_source=ImageDigestSource.REGISTRY_DIGEST,
                image_origin=ImageOrigin.PLATFORM,
            ),
        ]
    )
    await seed.flush()


async def _committed_campaign(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs, tmp_path
):
    """A campaign on committed sessions whose start's failed task moved, so two presses
    run in two transactions; the session factory, the start and the newer task."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    async with factory() as seed:
        await _seed_committed(seed)
        await seed.commit()
        benchmark_id, run, tasks = await _community(client, seed, fake_catalogs)
        started = await _start(client, benchmark_id, run)
        await _fail_and_return(seed, UUID(started["group_id"]))
        pushed = await _push_fix(client, seed, tmp_path, tasks[0])
        await seed.commit()
    return factory, started, pushed, tasks


def _hold_launches(monkeypatch) -> tuple[asyncio.Queue[None], asyncio.Event]:
    """Hold every rerun's campaign launch, once its join has committed its claim, until
    the returned event is set; the queue gets one item per launch that arrived."""
    from ge_api.routers import run_group_reruns

    arrived: asyncio.Queue[None] = asyncio.Queue()
    release = asyncio.Event()
    launcher = run_group_reruns.campaign_launcher

    def held_launcher(*args, **kwargs):
        """The rerun's launch, held between the claim's commit and the launch."""
        launch = launcher(*args, **kwargs)

        async def held(*launch_args):
            """Report the arrival, then wait for the release."""
            arrived.put_nowait(None)
            await release.wait()
            return await launch(*launch_args)

        return held

    monkeypatch.setattr(run_group_reruns, "campaign_launcher", held_launcher)
    return arrived, release


async def _reruns_and_tile(factory, started: dict):
    """The start's rerun group ids and its first tile, read fresh."""
    async with factory() as check:
        reruns = (
            await check.scalars(
                sa.select(RunGroup.group_id).where(
                    RunGroup.launch_request["rerun_of"].astext == started["group_id"]
                )
            )
        ).all()
        [tile] = [
            c for c in await _cells(check, started["campaign_id"]) if c.ordinal == 0
        ]
    return [str(group_id) for group_id in reruns], tile
