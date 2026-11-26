"""A published benchmark's delete and a run purge in its task family both commit."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from typing import NamedTuple
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from test_campaign_follow_asks import _committed
from test_custom_benchmark_rounds_api import ADMIN, OWNER, _group, _trial
from test_transaction_lock_order import _deadlocks, _waits_on_a_lock

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    JobSubmission,
    RunPurgeJobOutcome,
)
from ge_api.services import owned_run_deletion
from ge_api.services.benchmark_publishing import set_published
from ge_api.services.bundles import ingest_bundle
from ge_api.testing import as_user, write_bundle
from ge_core.ports.identity import Principal, Role

#: A second contributor, whose own benchmark holds the same task family.
PURGER = "dev-reviewer"
_ACTOR: ContextVar[str | None] = ContextVar("delete_purge_actor", default=None)
#: Both confirms answer, both runs are purged with a success audit, and no 40P01.
EXPECTED = {
    "delete": 200,
    "purge": 200,
    "purged": [True, True],
    "audits": [True, True],
    "40P01": 0,
}


class SetupStop(AssertionError):
    """The scene never reached its crossing, so no lock order was tested."""


class Scene(NamedTuple):
    """Published A and the purger's B, each with one deletable run of one family."""

    published: UUID
    published_job: UUID
    purger_job: UUID
    delete_token: str
    purge_token: str


@pytest.fixture(autouse=True)
def no_files(monkeypatch):
    """Keep run-file cleanup hermetic; the database purge still runs."""

    async def none(*_args):
        """No bucket or local file to remove."""
        return 0

    monkeypatch.setattr(owned_run_deletion, "_purge_bucket", none)
    monkeypatch.setattr(owned_run_deletion, "_purge_local", none)


async def _benchmark(seed, task, owner: str) -> tuple[UUID, UUID]:
    """A benchmark of *owner* holding *task*, with one scored terminal run in it."""
    benchmark = CustomBenchmark(
        owner_id=owner,
        name=f"delete-purge-{uuid4().hex}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    seed.add(benchmark)
    await seed.flush()
    seed.add(
        CustomBenchmarkTask(
            benchmark_id=benchmark.benchmark_id,
            ordinal=0,
            task_id=task.task_id,
            task_digest=task.digest,
        )
    )
    group = await _group(seed, benchmark, [task], submitted_by=owner)
    job, _ = await _trial(seed, group, task, submitted_by=owner)
    return benchmark.benchmark_id, job.job_id


async def _scene(http, factory, bundle_storage, tmp_path) -> Scene:
    """Publish A, seed B on A's task family, then preview both real deletes."""
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    root = write_bundle(tmp_path / uuid4().hex, name=f"acme/purge-{uuid4().hex}")
    async with factory() as seed:
        task = (
            await ingest_bundle(seed, bundle_storage, principal, root, layered=True)
        ).task
        published, published_job = await _benchmark(seed, task, OWNER)
        _, purger_job = await _benchmark(seed, task, PURGER)
        await seed.commit()
        admin = Principal(user_id=ADMIN, role=Role.ADMIN)
        benchmark = await set_published(seed, admin, published, published=True)
        if benchmark.visibility != "public":
            raise SetupStop("A did not publish")
        await seed.commit()
    delete = await http.post(
        f"/custom-benchmarks/{published}/delete/preview", headers=as_user(ADMIN)
    )
    if delete.status_code != 200 or delete.json()["deletable"] != 1:
        raise SetupStop(f"A's preview did not bind its run: {delete.text}")
    purge = await http.post(
        "/runs/delete/preview",
        json={"job_ids": [str(purger_job)]},
        headers=as_user(PURGER),
    )
    if purge.status_code != 200 or purge.json()["job_ids"] != [str(purger_job)]:
        raise SetupStop(f"B's preview did not bind its run: {purge.text}")
    return Scene(
        published,
        published_job,
        purger_job,
        delete.json()["preview_token"],
        purge.json()["preview_token"],
    )


async def _confirm(http, scene: Scene) -> httpx.Response:
    """The admin confirms published A's delete through the real route."""
    token = _ACTOR.set("delete")
    try:
        return await http.post(
            f"/custom-benchmarks/{scene.published}/delete",
            json={"preview_token": scene.delete_token},
            headers=as_user(ADMIN),
        )
    finally:
        _ACTOR.reset(token)


async def _purge(http, scene: Scene) -> httpx.Response:
    """B's contributor confirms its own run delete through the real route."""
    token = _ACTOR.set("purge")
    try:
        return await http.post(
            "/runs/delete",
            json={"preview_token": scene.purge_token},
            headers=as_user(PURGER),
        )
    finally:
        _ACTOR.reset(token)


def _pause_purge(monkeypatch) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold the purge's per-run pass once it holds the family's task identity and
    before its commit projects the removal into the family's owners."""
    reached, release = asyncio.Event(), asyncio.Event()
    calls: list[int] = []
    eligible = owned_run_deletion._eligible

    async def per_run(session, owner_id, ids, *, lock=False, **named):
        """The second locking call is the per-run one; the first commits early."""
        jobs = await eligible(session, owner_id, ids, lock=lock, **named)
        if lock and _ACTOR.get() == "purge":
            calls.append(1)
            if len(calls) == 2:
                reached.set()
                await release.wait()
        return jobs

    monkeypatch.setattr(owned_run_deletion, "_eligible", per_run)
    return reached, release


async def _consequence(factory, scene: Scene, delete, purge, deadlocks) -> dict:
    """What both confirms left: statuses, purge stamps, success audits, 40P01s."""
    jobs = (scene.published_job, scene.purger_job)
    async with factory() as check:
        stamps = [await check.get(JobSubmission, job) for job in jobs]
        audits = [
            await check.scalar(
                sa.select(sa.func.count())
                .select_from(RunPurgeJobOutcome)
                .where(RunPurgeJobOutcome.job_id == job, RunPurgeJobOutcome.purged)
            )
            for job in jobs
        ]
    return {
        "delete": delete.status_code,
        "purge": purge.status_code,
        "purged": [job is not None and job.purged_at is not None for job in stamps],
        "audits": [count == 1 for count in audits],
        "40P01": len(deadlocks),
    }


async def test_a_published_delete_waits_for_a_family_purge_and_both_commit(
    api_app, isolated_engine, bundle_storage, tmp_path, monkeypatch
):
    """B holds the family's identity first; A's delete waits on it and both commit."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    transport = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http:
        # Control: on a twin scene, the two confirms succeed one after the other.
        twin = await _scene(http, factory, bundle_storage, tmp_path)
        serial = [await _purge(http, twin), await _confirm(http, twin)]
        if [response.status_code for response in serial] != [200, 200]:
            raise SetupStop(f"control refused: {[r.text for r in serial]}")
        scene = await _scene(http, factory, bundle_storage, tmp_path)
        reached, release = _pause_purge(monkeypatch)
        tasks: list[asyncio.Task] = []
        with _deadlocks(isolated_engine) as deadlocks:
            try:
                tasks.append(asyncio.create_task(_purge(http, scene)))
                try:
                    await asyncio.wait_for(reached.wait(), 20)
                except TimeoutError as exc:
                    raise SetupStop("the purge never reached its pause") from exc
                tasks.append(asyncio.create_task(_confirm(http, scene)))
                async with factory() as observer:
                    await _waits_on_a_lock(observer, tasks[1])
                release.set()
                purge, delete = await asyncio.wait_for(asyncio.gather(*tasks), 30)
            finally:
                release.set()
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    found = await _consequence(factory, scene, delete, purge, deadlocks)
    bodies = f"delete={delete.text[:300]} purge={purge.text[:300]}"
    assert found == EXPECTED, f"found={found} {bodies}"
