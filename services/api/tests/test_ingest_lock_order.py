"""A legacy dataset ingest takes its locks in an order no run delete or bundle upload
can cross."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from test_benchmark_delete_push_lock_order import (
    SetupStop,
    _backend,
    _some_lock_waits,
    no_files,  # noqa: F401  (autouse: keeps the run purge off real files)
)
from test_campaign_follow_asks import _committed
from test_corpus_ingest import write_dataset
from test_custom_benchmark_rounds_api import ADMIN, OWNER, _group, _trial
from test_transaction_lock_order import _deadlocks

from ge_api.db.tables import CustomBenchmark, CustomBenchmarkTask, JobSubmission, Task
from ge_api.services import bundles
from ge_api.services.bundles import archive_dir, ingest_bundle
from ge_api.services.ingest import DatasetIngestReport, ingest_dataset
from ge_api.testing import as_user, write_bundle
from ge_core.ports.identity import Principal, Role

_ACTOR: ContextVar[str | None] = ContextVar("ingest_delete_actor", default=None)
ORG = "apex-agents"
PRINCIPAL = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
ADMIN_PRINCIPAL = Principal(user_id=ADMIN, role=Role.ADMIN)


@dataclass(frozen=True, slots=True)
class Scene:
    """Tasks A < B with a deletable run each, and a dataset adding a version of
    each that lists B before A."""

    benchmark_id: UUID
    job_ids: tuple[UUID, UUID]
    names: tuple[str, str]
    token: str
    dataset: Path


def _changed(task_dir: Path) -> None:
    """Give the dataset's copy new content, so it indexes as version 2."""
    (task_dir / "instruction.md").write_text("Run the changed task.\n")


async def _scene(http, factory, bundle_storage, tmp_path) -> Scene:
    """Seed A and B version 1 in one benchmark with a run on each, preview its
    delete, and write the dataset that brings their version 2."""
    tag = uuid4().hex[:12]
    names = (f"lock-a-{tag}", f"lock-b-{tag}")
    async with factory() as seed:
        old = [
            (
                await ingest_bundle(
                    seed,
                    bundle_storage,
                    PRINCIPAL,
                    write_bundle(tmp_path / f"v1-{name}", name=f"{ORG}/{name}"),
                    layered=True,
                )
            ).task
            for name in names
        ]
        benchmark = CustomBenchmark(
            owner_id=OWNER,
            name=f"ingest-delete-{tag}",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        seed.add(benchmark)
        await seed.flush()
        seed.add_all(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=ordinal,
                task_id=task.task_id,
                task_digest=task.digest,
            )
            for ordinal, task in enumerate(old)
        )
        group = await _group(seed, benchmark, old)
        jobs = [(await _trial(seed, group, task))[0].job_id for task in old]
        benchmark_id = benchmark.benchmark_id
        await seed.commit()
    preview = await http.post(
        f"/custom-benchmarks/{benchmark_id}/delete/preview", headers=as_user(OWNER)
    )
    if preview.status_code != 200 or preview.json()["deletable"] != 2:
        raise SetupStop(f"preview did not bind both runs: {preview.text}")
    dataset = write_dataset(
        tmp_path / f"ds-{tag}", [names[1], names[0]], prepare=_changed
    )
    return Scene(
        benchmark_id,
        (jobs[0], jobs[1]),
        names,
        preview.json()["preview_token"],
        dataset,
    )


async def _ingest(
    factory, bundle_storage, dataset: Path, principal: Principal = PRINCIPAL
) -> DatasetIngestReport:
    """Import the dataset as `ge-api dataset` does, batched and then committed."""
    token = _ACTOR.set("ingest")
    try:
        async with factory() as session:
            report = await ingest_dataset(
                session,
                bundle_storage,
                principal,
                dataset,
                commit_every=25,
                record_images=False,
            )
            await session.commit()
            return report
    finally:
        _ACTOR.reset(token)


async def _confirm(http, scene: Scene) -> httpx.Response:
    """Confirm the real, previously bound benchmark delete."""
    token = _ACTOR.set("delete")
    try:
        return await http.post(
            f"/custom-benchmarks/{scene.benchmark_id}/delete",
            json={"preview_token": scene.token},
            headers=as_user(OWNER),
        )
    finally:
        _ACTOR.reset(token)


def _pause(monkeypatch, actor: str) -> tuple[asyncio.Event, asyncio.Event, list[int]]:
    """Hold `actor` once it has its first task identity and not yet its second;
    the list gets the held session's backend pid."""
    reached, release = asyncio.Event(), asyncio.Event()
    holder: list[int] = []
    lock_identity = bundles.lock_task_identity

    async def after_first(session, org, name):
        """Take the identity, then wait for the other session to queue behind it."""
        await lock_identity(session, org, name)
        if _ACTOR.get() == actor and not reached.is_set():
            holder.append(await _backend(session))
            reached.set()
            await release.wait()

    monkeypatch.setattr(bundles, "lock_task_identity", after_first)
    return reached, release, holder


async def _consequence(factory, scene: Scene, ingested, deleted) -> dict[str, object]:
    """What both sides left committed: two version-2 rows, both runs purged, and
    the benchmark gone."""
    async with factory() as check:
        versions = await check.scalar(
            sa.select(sa.func.count())
            .select_from(Task)
            .where(Task.org == ORG, Task.name.in_(scene.names), Task.version == 2)
        )
        purged = await check.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(
                JobSubmission.job_id.in_(scene.job_ids),
                JobSubmission.purged_at.is_not(None),
            )
        )
        benchmark = await check.get(CustomBenchmark, scene.benchmark_id)
    return {
        "ingest": (
            sorted(outcome.status for outcome in ingested.outcomes)
            if isinstance(ingested, DatasetIngestReport)
            else type(ingested).__name__
        ),
        "delete": deleted.status_code
        if isinstance(deleted, httpx.Response)
        else type(deleted).__name__,
        "version_2_rows": versions,
        "purged_runs": purged,
        "benchmark_gone": benchmark is None,
    }


EXPECTED = {
    "ingest": ["ingested", "ingested"],
    "delete": 200,
    "version_2_rows": 2,
    "purged_runs": 2,
    "benchmark_gone": True,
}


@pytest.mark.parametrize("order", ["ingest_first", "delete_first"])
async def test_a_dataset_ingest_and_a_run_delete_both_commit(
    api_app, isolated_engine, bundle_storage, tmp_path, monkeypatch, order
):
    """Either side may take its first identity first; both commit what they asked."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    transport = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http:
        # Control: on a twin scene, the two are admitted one after the other.
        twin = await _scene(http, factory, bundle_storage, tmp_path)
        alone = await _consequence(
            factory,
            twin,
            await _ingest(factory, bundle_storage, twin.dataset),
            await _confirm(http, twin),
        )
        if alone != EXPECTED:
            raise SetupStop(f"control did not admit both: {alone}")
        scene = await _scene(http, factory, bundle_storage, tmp_path)
        ingest = _ingest(factory, bundle_storage, scene.dataset)
        delete = _confirm(http, scene)
        first, second = (
            (ingest, delete) if order == "ingest_first" else (delete, ingest)
        )
        reached, release, holder = _pause(
            monkeypatch, "ingest" if order == "ingest_first" else "delete"
        )
        tasks: list[asyncio.Task] = []
        with _deadlocks(isolated_engine) as deadlocks:
            try:
                tasks.append(asyncio.create_task(first))
                try:
                    await asyncio.wait_for(reached.wait(), 20)
                except TimeoutError as exc:
                    raise SetupStop("the first side never reached its pause") from exc
                tasks.append(asyncio.create_task(second))
                async with factory() as observer:
                    await _some_lock_waits(observer, tasks[1], holder[0])
                release.set()
                done = await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True), 60
                )
            finally:
                release.set()
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    ingested, deleted = done if order == "ingest_first" else done[::-1]
    found = await _consequence(factory, scene, ingested, deleted)
    assert found == EXPECTED, f"order={order} 40P01={len(deadlocks)}"


@dataclass(frozen=True, slots=True)
class UploadScene:
    """Tasks A < B in one org, a dataset adding a version of each in that order,
    and an upload of another new version of B."""

    names: tuple[str, str]
    dataset: Path
    payload: bytes


async def _upload_scene(factory, bundle_storage, tmp_path) -> UploadScene:
    """Seed A and B version 1, then write the dataset and B's upload."""
    tag = uuid4().hex[:12]
    names = (f"org-a-{tag}", f"org-b-{tag}")
    async with factory() as seed:
        for name in names:
            source = write_bundle(tmp_path / f"v1-{name}", name=f"{ORG}/{name}")
            await ingest_bundle(seed, bundle_storage, PRINCIPAL, source, layered=True)
        await seed.commit()
    dataset = write_dataset(tmp_path / f"ds-{tag}", list(names), prepare=_changed)
    upload = write_bundle(tmp_path / f"up-{tag}", name=f"{ORG}/{names[1]}")
    (upload / "instruction.md").write_text("Run the uploaded task.\n")
    return UploadScene(names, dataset, archive_dir(upload))


async def _upload(http, scene: UploadScene) -> httpx.Response:
    """Upload B's new version through the real bundle route as an admin, the only
    publisher of a version after the import's canonical one."""
    token = _ACTOR.set("upload")
    try:
        return await http.post(
            "/bundles",
            files={"bundle": ("task.tar.gz", scene.payload, "application/gzip")},
            headers=as_user(ADMIN),
        )
    finally:
        _ACTOR.reset(token)


async def _upload_consequence(
    factory, scene: UploadScene, ingested, uploaded
) -> dict[str, object]:
    """What both sides left committed: the import's two versions and the upload's."""
    async with factory() as check:
        versions = await check.scalar(
            sa.select(sa.func.count())
            .select_from(Task)
            .where(Task.org == ORG, Task.name.in_(scene.names), Task.version >= 2)
        )
    return {
        "ingest": (
            sorted(outcome.status for outcome in ingested.outcomes)
            if isinstance(ingested, DatasetIngestReport)
            else type(ingested).__name__
        ),
        "upload": uploaded.status_code
        if isinstance(uploaded, httpx.Response)
        else type(uploaded).__name__,
        "new_versions": versions,
    }


UPLOAD_EXPECTED = {"ingest": ["ingested", "ingested"], "upload": 201, "new_versions": 3}


async def test_a_dataset_ingest_and_a_same_org_upload_both_commit(
    api_app, isolated_engine, bundle_storage, tmp_path, monkeypatch
):
    """An upload holding B before its org lock never meets an import holding the
    org while it waits for B; both commit."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    transport = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http:
        # Control: on a twin scene, the two are admitted one after the other.
        twin = await _upload_scene(factory, bundle_storage, tmp_path)
        alone = await _upload_consequence(
            factory,
            twin,
            await _ingest(factory, bundle_storage, twin.dataset, ADMIN_PRINCIPAL),
            await _upload(http, twin),
        )
        if alone != UPLOAD_EXPECTED:
            raise SetupStop(f"control did not admit both: {alone}")
        scene = await _upload_scene(factory, bundle_storage, tmp_path)
        reached, release, holder = _pause(monkeypatch, "upload")
        tasks: list[asyncio.Task] = []
        with _deadlocks(isolated_engine) as deadlocks:
            try:
                tasks.append(asyncio.create_task(_upload(http, scene)))
                try:
                    await asyncio.wait_for(reached.wait(), 20)
                except TimeoutError as exc:
                    raise SetupStop("the upload never reached its pause") from exc
                tasks.append(
                    asyncio.create_task(
                        _ingest(factory, bundle_storage, scene.dataset, ADMIN_PRINCIPAL)
                    )
                )
                async with factory() as observer:
                    await _some_lock_waits(observer, tasks[1], holder[0])
                release.set()
                uploaded, ingested = await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True), 60
                )
            finally:
                release.set()
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    found = await _upload_consequence(factory, scene, ingested, uploaded)
    assert found == UPLOAD_EXPECTED, f"40P01={len(deadlocks)}"
