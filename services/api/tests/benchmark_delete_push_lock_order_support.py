"""A benchmark delete and a version push take the task identity before the benchmark."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import OWNER, _group, _trial

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    RunPurge,
    RunPurgePreviewToken,
    Task,
    Trial,
)
from ge_api.services import (
    bundles,
    owned_run_deletion,
)
from ge_api.services.bundles import archive_dir, ingest_bundle
from ge_api.testing import SetupStop, as_user, write_bundle
from ge_core.models.market import CredentialSource
from ge_core.ports.identity import Principal, Role

_ACTOR: ContextVar[str | None] = ContextVar("delete_push_actor", default=None)


@dataclass(frozen=True, slots=True)
class Scene:
    """One private benchmark on V1 with one deletable run, and V2's upload."""

    benchmark_id: UUID
    job_id: UUID
    org: str
    name: str
    token: str
    payload: bytes


@pytest.fixture(autouse=True)
def no_files(monkeypatch):
    """Keep run-file cleanup hermetic; the database purge still runs."""

    async def none(*_args):
        """No bucket or local file to remove."""
        return 0

    monkeypatch.setattr(owned_run_deletion, "_purge_bucket", none)
    monkeypatch.setattr(owned_run_deletion, "_purge_local", none)


async def _scene(http, factory, bundle_storage, tmp_path) -> Scene:
    """Seed V1 in an owned benchmark with a terminal run, preview its delete."""
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    root = write_bundle(tmp_path / uuid4().hex, name=f"acme/lock-{uuid4().hex}")
    async with factory() as seed:
        old = (
            await ingest_bundle(seed, bundle_storage, principal, root, layered=True)
        ).task
        benchmark = CustomBenchmark(
            owner_id=OWNER,
            name=f"delete-push-{uuid4().hex}",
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
                task_id=old.task_id,
                task_digest=old.digest,
            )
        )
        group = await _group(seed, benchmark, [old])
        job, _ = await _trial(seed, group, old)
        scene_ids = (benchmark.benchmark_id, job.job_id, old.org, old.name)
        await seed.commit()
    preview = await http.post(
        f"/custom-benchmarks/{scene_ids[0]}/delete/preview", headers=as_user(OWNER)
    )
    if preview.status_code != 200 or preview.json()["deletable"] != 1:
        raise SetupStop(f"preview did not bind the run: {preview.text}")
    (root / "instruction.md").write_text("Run the changed task.\n")
    return Scene(*scene_ids, preview.json()["preview_token"], archive_dir(root))


async def _push(http, scene: Scene) -> httpx.Response:
    """Upload V2 through the real bundle route as V1's contributor."""
    token = _ACTOR.set("push")
    try:
        return await http.post(
            "/bundles",
            files={"bundle": ("task.tar.gz", scene.payload, "application/gzip")},
            headers=as_user(OWNER),
        )
    finally:
        _ACTOR.reset(token)


async def _confirm(http, scene: Scene) -> httpx.Response:
    """Confirm the real, previously bound delete preview."""
    token = _ACTOR.set("delete")
    try:
        return await http.post(
            f"/custom-benchmarks/{scene.benchmark_id}/delete",
            json={"preview_token": scene.token},
            headers=as_user(OWNER),
        )
    finally:
        _ACTOR.reset(token)


async def _backend(session) -> int:
    """The PostgreSQL backend pid serving `session`'s transaction."""
    return await session.scalar(sa.text("SELECT pg_backend_pid()"))


def _pause(monkeypatch, order: str) -> tuple[asyncio.Event, asyncio.Event, list[int]]:
    """Hold the first request where it has its first lock and not yet the other;
    the list gets the held request's backend pid."""
    reached, release = asyncio.Event(), asyncio.Event()
    holder: list[int] = []
    if order == "push_first":
        # Review finding shown invalid: helper callers reach this patch too, but only
        # the push actor pauses, and its first identity lock is still the ingest one
        # (`bundles.index_prepared_bundle`); the delete's run locks fail the _ACTOR
        # check and never pause, so both orders still race the same two locks.
        lock_keys = bundles.lock_keys

        async def after_identity(session, keys, **named):
            """The push holds its task identity and has not asked for a benchmark."""
            await lock_keys(session, keys, **named)
            if _ACTOR.get() == "push" and not reached.is_set():
                holder.append(await _backend(session))
                reached.set()
                await release.wait()

        monkeypatch.setattr(bundles, "lock_keys", after_identity)
    else:
        eligible = owned_run_deletion._eligible

        async def before_identity(session, owner_id, ids, *, lock=False, **named):
            """The delete holds its benchmark row and is about to lock its runs."""
            if lock and _ACTOR.get() == "delete" and not reached.is_set():
                holder.append(await _backend(session))
                reached.set()
                await release.wait()
            return await eligible(session, owner_id, ids, lock=lock, **named)

        monkeypatch.setattr(owned_run_deletion, "_eligible", before_identity)
    return reached, release, holder


async def _loser_absent(check, scene: Scene, loser: str) -> bool:
    """The deadlock victim left nothing committed: no V2, or no purge at all."""
    if loser == "push":
        v2 = await check.scalar(
            sa.select(sa.func.count())
            .select_from(Task)
            .where(Task.org == scene.org, Task.name == scene.name, Task.version == 2)
        )
        return v2 == 0
    benchmark = await check.get(CustomBenchmark, scene.benchmark_id)
    token = await check.scalar(
        sa.select(sa.func.count())
        .select_from(RunPurgePreviewToken)
        .where(RunPurgePreviewToken.job_ids.contains([scene.job_id]))
    )
    purges = await check.scalar(
        sa.select(sa.func.count())
        .select_from(RunPurge)
        .where(RunPurge.job_ids.contains([scene.job_id]))
    )
    return (
        benchmark is not None
        and benchmark.deletion_started_at is None
        and token == 1
        and purges == 0
    )


async def _late_trial(factory, scene: Scene, bundle_storage, tmp_path):
    """Ingest another task now; the call returned adds its trial to the run."""
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    root = write_bundle(tmp_path / uuid4().hex, name=f"acme/late-{uuid4().hex}")
    async with factory() as seed:
        late = (
            await ingest_bundle(seed, bundle_storage, principal, root, layered=True)
        ).task
        await seed.commit()

    async def land() -> None:
        """Commit a trial on the late task to the previewed run."""
        async with factory() as ingest:
            ingest.add(
                Trial(
                    trial_id=uuid4(),
                    job_id=scene.job_id,
                    trial_name=f"trial-{uuid4().hex[:8]}",
                    task_id=late.task_id,
                    task_name=late.name,
                    task_digest=late.digest,
                    agent_name="codex",
                    model_name="model-a",
                    model_provider="openai",
                    submitted_by=OWNER,
                    credential_source=CredentialSource.UNKNOWN,
                    harbor_payload={},
                )
            )
            await ingest.commit()

    return land


async def _delete_runs(http, scene: Scene) -> httpx.Response:
    """Spend the same benchmark preview through the owner's run-delete route."""
    token = _ACTOR.set("runs")
    try:
        return await http.post(
            "/runs/delete",
            json={"preview_token": scene.token},
            headers=as_user(OWNER),
        )
    finally:
        _ACTOR.reset(token)
