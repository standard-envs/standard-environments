"""A benchmark delete and a version push take the task identity before the benchmark."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from test_campaign_follow_asks import _committed
from test_custom_benchmark_rounds_api import OWNER, _group, _trial
from test_transaction_lock_order import _deadlocks

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    JobSubmission,
    RunPurge,
    RunPurgePreviewToken,
    Task,
    Trial,
)
from ge_api.services import (
    benchmark_deletion,
    bundles,
    harbor_dataset_publish,
    owned_run_deletion,
)
from ge_api.services.bundles import archive_dir, ingest_bundle
from ge_api.testing import as_user, write_bundle
from ge_core.models.market import CredentialSource
from ge_core.ports.identity import Principal, Role

_ACTOR: ContextVar[str | None] = ContextVar("delete_push_actor", default=None)


class SetupStop(AssertionError):
    """The scene never reached its crossing, so no lock order was tested."""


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


# Review (headless Sonnet, this PR) invalid: no PostgreSQL event says a session
# began to wait on a lock; this mirrors the repo's `_wait_locked` 2 s bounded check
# (test_benchmark_sharing_authoring_locks.py), and `runtime_source` in
# `scripts/polling_guard/common.py` excludes `tests/` from the polling rule.
async def _some_lock_waits(
    observer, pending: asyncio.Task, holder: int, at_least: int = 1
) -> None:
    """Require *at_least* sessions waiting on the paused backend `holder`, directly or
    queued behind one that does, checking 200 times per session required."""
    waiting = 0
    for _ in range(200 * at_least):
        waiting = int(
            await observer.scalar(sa.text(_WAITING_ON).bindparams(holder=holder)) or 0
        )
        await observer.rollback()
        if waiting >= at_least:
            return
        if pending.done():
            break
        await asyncio.sleep(0.01)
    raise SetupStop(f"{waiting} of {at_least} requests waited on a PostgreSQL lock")


#: The sessions waiting on backend `:holder`, directly or behind one that waits on it.
_WAITING_ON = """WITH RECURSIVE waiting(pid) AS (
    SELECT pid FROM pg_stat_activity WHERE :holder = ANY(pg_blocking_pids(pid))
    UNION
    SELECT queued.pid FROM pg_stat_activity queued
    JOIN waiting ON waiting.pid = ANY(pg_blocking_pids(queued.pid))
) SELECT count(*) FROM waiting"""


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


@pytest.mark.parametrize("order", ["push_first", "delete_first"])
async def test_benchmark_delete_and_version_push_finish_without_deadlock(
    api_app, isolated_engine, bundle_storage, tmp_path, monkeypatch, order
):
    """Either request may take its first lock first; both commit with no 40P01."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    transport = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http:
        # Control: on a twin scene, both requests are admitted one after the other.
        twin = await _scene(http, factory, bundle_storage, tmp_path)
        pushed, deleted = await _push(http, twin), await _confirm(http, twin)
        if pushed.status_code != 201 or deleted.status_code != 200:
            raise SetupStop(f"control refused: {pushed.text} / {deleted.text}")
        scene = await _scene(http, factory, bundle_storage, tmp_path)
        first, second = (
            (_push, _confirm) if order == "push_first" else (_confirm, _push)
        )
        reached, release, holder = _pause(monkeypatch, order)
        tasks: list[asyncio.Task] = []
        with _deadlocks(isolated_engine) as deadlocks:
            try:
                tasks.append(asyncio.create_task(first(http, scene)))
                try:
                    await asyncio.wait_for(reached.wait(), 20)
                except TimeoutError as exc:
                    raise SetupStop(
                        "the first request never reached its pause"
                    ) from exc
                tasks.append(asyncio.create_task(second(http, scene)))
                async with factory() as observer:
                    await _some_lock_waits(observer, tasks[1], holder[0])
                release.set()
                done = await asyncio.wait_for(asyncio.gather(*tasks), 30)
            finally:
                release.set()
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    by_route = dict(zip((first.__name__, second.__name__), done, strict=True))
    pushed, deleted = by_route["_push"], by_route["_confirm"]
    async with factory() as check:
        if deadlocks:
            loser = "push" if pushed.status_code == 500 else "delete"
            absent = await _loser_absent(check, scene, loser)
            pytest.fail(
                f"RED-WITNESS order={order} 40P01={len(deadlocks)} "
                f"statuses=push:{pushed.status_code},delete:{deleted.status_code} "
                f"loser={loser} loser_absent={absent}"
            )
        assert pushed.status_code == 201, pushed.text
        assert deleted.status_code == 200, deleted.text
        assert str(scene.job_id) in deleted.json()["deleted_job_ids"]
        assert await check.get(CustomBenchmark, scene.benchmark_id) is None
        assert await check.get(Task, UUID(pushed.json()["task"]["task_id"]))
        job = await check.get(JobSubmission, scene.job_id)
        assert job is not None and job.purged_at is not None


async def test_a_trial_landing_after_the_identity_locks_refuses_the_delete(
    api_app, isolated_engine, bundle_storage, tmp_path, monkeypatch
):
    """A task identity the confirm did not lock before the benchmark row refuses it."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    transport = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http:
        scene = await _scene(http, factory, bundle_storage, tmp_path)
        land = await _late_trial(factory, scene, bundle_storage, tmp_path)
        eligible = owned_run_deletion._eligible

        async def late_trial(session, owner_id, ids, *, lock=False, **named):
            """A late ingest adds a trial on another task to the previewed run."""
            if lock:
                await land()
            return await eligible(session, owner_id, ids, lock=lock, **named)

        monkeypatch.setattr(owned_run_deletion, "_eligible", late_trial)
        deleted = await _confirm(http, scene)
    assert deleted.status_code == 409, deleted.text
    assert "preview again" in deleted.text
    async with factory() as check:
        benchmark = await check.get(CustomBenchmark, scene.benchmark_id)
        assert benchmark is not None and benchmark.deletion_started_at is None


async def test_a_trial_landing_before_the_benchmark_row_lock_refuses_the_delete(
    api_app, isolated_engine, bundle_storage, tmp_path, monkeypatch
):
    """An identity added between the confirm's identity locks and its benchmark row
    refuses at the run delete's read, instead of locking under the benchmark row."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    transport = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http:
        scene = await _scene(http, factory, bundle_storage, tmp_path)
        land = await _late_trial(factory, scene, bundle_storage, tmp_path)
        deletable = benchmark_deletion._deletable
        calls: list[object] = []

        async def late_trial(session, principal, benchmark_id, **named):
            """The trial lands just before the confirm's first benchmark row lock."""
            if not calls:
                await land()
            calls.append(benchmark_id)
            return await deletable(session, principal, benchmark_id, **named)

        monkeypatch.setattr(benchmark_deletion, "_deletable", late_trial)
        deleted = await _confirm(http, scene)
    assert deleted.status_code == 409, deleted.text
    assert "preview again" in deleted.text
    async with factory() as check:
        job = await check.get(JobSubmission, scene.job_id)
        assert job is not None and job.purged_at is None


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


async def test_one_preview_confirmed_on_both_delete_routes_never_deadlocks(
    api_app, isolated_engine, bundle_storage, tmp_path, monkeypatch
):
    """The run delete spends the token first; the benchmark confirm waits, no 40P01."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    transport = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)
    reached, release = asyncio.Event(), asyncio.Event()
    holder: list[int] = []
    eligible = owned_run_deletion._eligible

    async def spent_token(session, owner_id, ids, *, lock=False, **named):
        """The run delete holds the consumed token row, before its run locks."""
        if lock and _ACTOR.get() == "runs" and not reached.is_set():
            holder.append(await _backend(session))
            reached.set()
            await release.wait()
        return await eligible(session, owner_id, ids, lock=lock, **named)

    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http:
        scene = await _scene(http, factory, bundle_storage, tmp_path)
        monkeypatch.setattr(owned_run_deletion, "_eligible", spent_token)
        tasks: list[asyncio.Task] = []
        with _deadlocks(isolated_engine) as deadlocks:
            try:
                tasks.append(asyncio.create_task(_delete_runs(http, scene)))
                try:
                    await asyncio.wait_for(reached.wait(), 20)
                except TimeoutError as exc:
                    raise SetupStop("the run delete never reached its pause") from exc
                tasks.append(asyncio.create_task(_confirm(http, scene)))
                async with factory() as observer:
                    await _some_lock_waits(observer, tasks[1], holder[0])
                release.set()
                runs, confirm = await asyncio.wait_for(asyncio.gather(*tasks), 30)
            finally:
                release.set()
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    if deadlocks:
        pytest.fail(
            f"RED-WITNESS token-race 40P01={len(deadlocks)} "
            f"statuses=runs:{runs.status_code},confirm:{confirm.status_code}"
        )
    assert runs.status_code == 200, runs.text
    assert str(scene.job_id) in runs.json()["deleted_job_ids"]
    assert confirm.status_code == 409, confirm.text


async def test_run_identities_lock_in_the_org_then_name_order_lock_versions_uses(
    monkeypatch,
):
    """`acme-east/a` sorts before `acme/b` as one string, but after it by org."""
    locked: list[str] = []

    async def record(_session, keys, **_named):
        """Note the order identities are asked for."""
        locked.extend(keys)

    class Rows:
        """The (org, name) rows the identity query returns."""

        async def execute(self, _query):
            """Return the runs' identities in the order the database might."""
            return [
                type("Row", (), {"org": "acme-east", "name": "a"}),
                type("Row", (), {"org": "acme", "name": "b"}),
            ]

    monkeypatch.setattr(bundles, "lock_keys", record)
    await owned_run_deletion.lock_job_identities(Rows(), [uuid4()])  # type: ignore[arg-type]
    assert locked == ["ge:task:acme/b", "ge:task:acme-east/a"]


async def test_dataset_publication_locks_identities_in_the_order_run_deletes_use(
    monkeypatch,
):
    """A publication covering `acme/b` and `acme-east/a` asks for them by org first,
    as a run delete does, so the two never take the pair in opposite orders."""
    locked: list[str] = []

    async def record(_session, keys, **_named):
        """Note the order identities are asked for."""
        locked.extend(keys)

    async def other_lock(*_args):
        """The publication's dataset and component keys are not under test."""

    def task(name: str) -> object:
        """A validated task carrying only its Harbor name."""
        return type("Task", (), {"record": type("Record", (), {"harbor_name": name})})

    revision = type("Revision", (), {"kind": "git", "value": "abc"})
    dataset = type(
        "Dataset", (), {"name": "d", "version": "1", "source_revision": revision}
    )
    validated = type(
        "Validated",
        (),
        {
            "manifest": type("Manifest", (), {"dataset": dataset}),
            "tasks": [task("acme-east/a"), task("acme/b")],
            "components": [],
        },
    )
    monkeypatch.setattr(bundles, "lock_keys", record)
    monkeypatch.setattr(harbor_dataset_publish, "lock_publication_identity", other_lock)
    monkeypatch.setattr(harbor_dataset_publish, "_advisory_lock", other_lock)
    monkeypatch.setattr(harbor_dataset_publish, "_legacy_content_hash", lambda _v: "h")
    await harbor_dataset_publish._lock_publication_identities(None, validated)  # type: ignore[arg-type]
    assert locked == ["ge:task:acme/b", "ge:task:acme-east/a"]
