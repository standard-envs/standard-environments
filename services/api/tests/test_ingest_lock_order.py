"""A legacy dataset ingest takes its locks in an order no run delete or bundle upload
can cross."""

from __future__ import annotations

import asyncio
import contextlib
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from harbor_dataset_test_support import LockRecorder
from harbor_dataset_test_support import lock_recorder as lock_recorder
from test_benchmark_delete_push_lock_order import (
    SetupStop,
    _backend,
    _some_lock_waits,
    no_files,  # noqa: F401  (autouse: keeps the run purge off real files)
)
from test_campaign_follow_asks import _committed
from test_corpus_ingest import fake_resolver, write_build_context, write_dataset
from test_custom_benchmark_rounds_api import ADMIN, OWNER, _group, _trial
from test_transaction_lock_order import _deadlocks

from ge_api import cli
from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    EnvironmentImage,
    JobSubmission,
    Task,
    TaskEnvironmentImage,
)
from ge_api.services import bundles
from ge_api.services import ingest as ingest_service
from ge_api.services.bundles import archive_dir, harbor_content_digest, ingest_bundle
from ge_api.services.images import record_image
from ge_api.services.ingest import DatasetIngestReport, ingest_dataset
from ge_api.services.orgs import lock_orgs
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
    factory,
    bundle_storage,
    dataset: Path,
    principal: Principal = PRINCIPAL,
    *,
    actor: str = "ingest",
    extra_images: tuple[str, ...] | None = None,
    commit_every: int = 25,
) -> DatasetIngestReport:
    """Import the dataset as `ge-api dataset` does, in *commit_every* batches, then
    commit; *extra_images* records images, with those extra ones first."""
    token = _ACTOR.set(actor)
    try:
        async with factory() as session:
            report = await ingest_dataset(
                session,
                bundle_storage,
                principal,
                dataset,
                commit_every=commit_every,
                record_images=extra_images is not None,
                extra_images=extra_images or (),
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
    """Hold `actor`, which locks one task identity, once it holds it and before its
    next lock; the list gets the held session's backend pid."""
    reached, release = asyncio.Event(), asyncio.Event()
    holder: list[int] = []
    lock_keys = bundles.lock_keys

    async def after_first(session, keys, **named):
        """Take the identity, then wait for the other session to queue behind it."""
        await lock_keys(session, keys, **named)
        if _ACTOR.get() == actor and not reached.is_set():
            holder.append(await _backend(session))
            reached.set()
            await release.wait()

    monkeypatch.setattr(bundles, "lock_keys", after_first)
    return reached, release, holder


async def _hold_identity(session, name: str) -> int:
    """Take `ORG/name`'s identity lock in `session`'s open transaction; its backend
    pid, whose rollback releases it."""
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"ge:task:{ORG}/{name}"},
    )
    return await _backend(session)


# Review (headless Sonnet, this PR) invalid: no PostgreSQL event marks a held lock
# another session waits on; this is `_some_lock_waits`' bounded check (its note in
# test_benchmark_delete_push_lock_order.py), and `runtime_source` in
# `scripts/polling_guard/common.py` excludes `tests/` from the polling rule.
async def _holds_first(observer, blocker: int, name: str, pending) -> int:
    """The backend holding `ORG/name`'s identity lock while it waits on `blocker`: a
    side inside its one identity statement, between its first lock and its second."""
    for _ in range(200):
        pid = await observer.scalar(
            sa.text(
                "SELECT l.pid FROM pg_locks l WHERE l.locktype = 'advisory'"
                " AND l.granted AND l.objsubid = 1"
                " AND ((l.classid::bigint << 32) | l.objid::bigint)"
                " = hashtextextended(:key, 0)"
                " AND :blocker = ANY(pg_blocking_pids(l.pid))"
            ).bindparams(key=f"ge:task:{ORG}/{name}", blocker=blocker)
        )
        await observer.rollback()
        if pid is not None:
            return pid
        if pending.done():
            break
        await asyncio.sleep(0.01)
    raise SetupStop("the first side never held its first identity behind the second")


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
        tasks: list[asyncio.Task] = []
        # Both sides lock A then B in one statement; a third session holding B stops
        # the first side between the two locks, where no Python hook can run.
        with _deadlocks(isolated_engine) as deadlocks:
            async with factory() as third:
                try:
                    blocker = await _hold_identity(third, scene.names[1])
                    tasks.append(asyncio.create_task(first))
                    async with factory() as observer:
                        holder = await _holds_first(
                            observer, blocker, scene.names[0], tasks[0]
                        )
                        tasks.append(asyncio.create_task(second))
                        # Review finding (Codex P1) invalid: no PostgreSQL event marks
                        # a lock wait; see the note on `_some_lock_waits` in
                        # test_benchmark_delete_push_lock_order.py.
                        await _some_lock_waits(observer, tasks[1], holder)
                    await third.rollback()
                    done = await asyncio.wait_for(
                        asyncio.gather(*tasks, return_exceptions=True), 60
                    )
                finally:
                    await third.rollback()
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
    ingested, deleted = done if order == "ingest_first" else done[::-1]
    found = await _consequence(factory, scene, ingested, deleted)
    assert {**found, "40P01": len(deadlocks)} == {**EXPECTED, "40P01": 0}, order


@dataclass(frozen=True, slots=True)
class UploadScene:
    """Tasks A < B (< C < D) in one org, a dataset adding a version of each in that
    order, and an upload of another new version of the last."""

    names: tuple[str, ...]
    dataset: Path
    payload: bytes


async def _upload_scene(factory, bundle_storage, tmp_path, count: int) -> UploadScene:
    """Seed *count* tasks at version 1, then write the dataset and the last's upload."""
    tag = uuid4().hex[:12]
    names = tuple(f"org-{letter}-{tag}" for letter in "abcd"[:count])
    async with factory() as seed:
        for name in names:
            source = write_bundle(tmp_path / f"v1-{name}", name=f"{ORG}/{name}")
            await ingest_bundle(seed, bundle_storage, PRINCIPAL, source, layered=True)
        await seed.commit()
    dataset = write_dataset(tmp_path / f"ds-{tag}", list(names), prepare=_changed)
    upload = write_bundle(tmp_path / f"up-{tag}", name=f"{ORG}/{names[-1]}")
    (upload / "instruction.md").write_text("Run the uploaded task.\n")
    return UploadScene(names, dataset, archive_dir(upload))


async def _upload(http, scene: UploadScene) -> httpx.Response:
    """Upload the last task's new version through the real bundle route as an admin,
    the only publisher of a version after the import's canonical one."""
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
    """What both sides left committed: the import's versions and the upload's."""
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


def _upload_expected(count: int) -> dict[str, object]:
    """Both sides committed: *count* imported versions plus the upload's."""
    return {"ingest": ["ingested"] * count, "upload": 201, "new_versions": count + 1}


@pytest.mark.parametrize(
    ("commit_every", "count"), [(25, 2), (2, 4)], ids=["one-batch", "later-batch"]
)
async def test_a_dataset_ingest_and_a_same_org_upload_both_commit(
    api_app, isolated_engine, bundle_storage, tmp_path, monkeypatch, commit_every, count
):
    """An upload holding the last task before its org lock never meets an import
    holding the org from an earlier task in its batch; both commit."""
    expected = _upload_expected(count)
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    transport = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http:
        # Control: on a twin scene, the two are admitted one after the other.
        twin = await _upload_scene(factory, bundle_storage, tmp_path, count)
        alone = await _upload_consequence(
            factory,
            twin,
            await _ingest(
                factory,
                bundle_storage,
                twin.dataset,
                ADMIN_PRINCIPAL,
                commit_every=commit_every,
            ),
            await _upload(http, twin),
        )
        if alone != expected:
            raise SetupStop(f"control did not admit both: {alone}")
        scene = await _upload_scene(factory, bundle_storage, tmp_path, count)
        reached, release, _ = _pause(monkeypatch, "upload")
        ingest_reached = asyncio.Event()
        contested = f"ge:task:{ORG}/{scene.names[-1]}"
        lock_keys = bundles.lock_keys

        async def before_contested_identity(session, keys, **named):
            """Pause the import as it reaches the identity held by the upload."""
            if _ACTOR.get() == "ingest" and contested in keys:
                ingest_reached.set()
                await release.wait()
            await lock_keys(session, keys, **named)

        monkeypatch.setattr(bundles, "lock_keys", before_contested_identity)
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
                        _ingest(
                            factory,
                            bundle_storage,
                            scene.dataset,
                            ADMIN_PRINCIPAL,
                            commit_every=commit_every,
                        )
                    )
                )
                try:
                    await asyncio.wait_for(ingest_reached.wait(), 20)
                except TimeoutError as exc:
                    raise SetupStop(
                        "the import never reached the upload's identity"
                    ) from exc
                async with factory() as observer:
                    identity_free, org_free = (
                        await observer.execute(
                            sa.text(
                                "SELECT "
                                "pg_try_advisory_xact_lock(hashtextextended(:task, 0))"
                                ", pg_try_advisory_xact_lock(hashtextextended(:org, 0))"
                            ),
                            {"task": contested, "org": f"ge:org:{ORG}"},
                        )
                    ).one()
                assert not identity_free, (
                    "the upload did not hold the contested identity"
                )
                assert org_free, (
                    "the import acquired the org before the upload's identity"
                )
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
    assert {**found, "40P01": len(deadlocks)} == {**expected, "40P01": 0}, commit_every


@dataclass(frozen=True, slots=True)
class ImageScene:
    """Task T already indexed without images, and a dataset of T whose task.toml
    names an image no row records yet."""

    name: str
    image: str
    dataset: Path


# Review finding shown invalid (2026-11-26): the scene needs no build context. It is
# written after the first batch's identity locks but takes no identity or org lock
# (a RegistryComponent select and insert; catalog's create_component takes none
# either), so it adds no edge to a lock-order cycle; a rerun writes images under locks.
async def _image_scene(factory, bundle_storage, tmp_path) -> ImageScene:
    """Index T's only version with no image rows, so both later imports rerun it."""
    tag = uuid4().hex[:12]
    name, image = f"img-{tag}", f"apex-agents-env:lock-{tag}"
    dataset = write_dataset(tmp_path / f"ds-{tag}", [name], image=image)
    seeded = await _ingest(factory, bundle_storage, dataset, ADMIN_PRINCIPAL)
    if [outcome.status for outcome in seeded.outcomes] != ["ingested"]:
        raise SetupStop(f"the seed import did not index T: {seeded.outcomes}")
    return ImageScene(name, image, dataset)


def _pause_after_image(monkeypatch, image: str):
    """Hold the "extra" import once it has inserted *image* and not committed it;
    the list gets its backend pid."""
    reached, release = asyncio.Event(), asyncio.Event()
    holder: list[int] = []

    async def after_insert(session, resolved, **kwargs):
        """Record the image, then wait for the other import to queue behind it."""
        row = await record_image(session, resolved, **kwargs)
        mine = _ACTOR.get() == "extra" and resolved.reference == image
        if mine and not reached.is_set():
            holder.append(await _backend(session))
            reached.set()
            await release.wait()
        return row

    monkeypatch.setattr("ge_api.services.ingest.record_image", after_insert)
    return reached, release, holder


async def _image_consequence(
    factory, scene: ImageScene, extra, rerun
) -> dict[str, object]:
    """What both reruns left committed: one row for the image and T linked to it."""
    async with factory() as check:
        rows = await check.scalar(
            sa.select(sa.func.count())
            .select_from(EnvironmentImage)
            .where(EnvironmentImage.reference == scene.image)
        )
        links = await check.scalar(
            sa.select(sa.func.count())
            .select_from(TaskEnvironmentImage)
            .join(Task, Task.task_id == TaskEnvironmentImage.task_id)
            .join(
                EnvironmentImage,
                EnvironmentImage.image_id == TaskEnvironmentImage.image_id,
            )
            .where(
                Task.org == ORG,
                Task.name == scene.name,
                EnvironmentImage.reference == scene.image,
            )
        )

    def status(report) -> object:
        """The report's outcome statuses, or the exception's type name."""
        if isinstance(report, DatasetIngestReport):
            return [outcome.status for outcome in report.outcomes]
        return type(report).__name__

    return {
        "extra": status(extra),
        "rerun": status(rerun),
        "image_rows": rows,
        "task_links": links,
    }


IMAGE_EXPECTED = {
    "extra": ["already_indexed"],
    "rerun": ["already_indexed"],
    "image_rows": 1,
    "task_links": 1,
}


async def test_an_extra_image_import_and_a_rerun_both_commit(
    api_app, isolated_engine, bundle_storage, tmp_path, monkeypatch
):
    """An import inserting an extra image before its task identities never meets a
    rerun holding that identity while it records the same image; both commit."""
    monkeypatch.setattr("ge_api.services.ingest.resolve_image", fake_resolver())
    factory = await _committed(api_app, isolated_engine, monkeypatch)

    def extra(scene: ImageScene):
        """The import that records *image* as an extra image, as `--extra-image`."""
        return _ingest(
            factory,
            bundle_storage,
            scene.dataset,
            ADMIN_PRINCIPAL,
            actor="extra",
            extra_images=(scene.image,),
        )

    def rerun(scene: ImageScene):
        """The rerun that records only the images its task declares."""
        return _ingest(
            factory,
            bundle_storage,
            scene.dataset,
            ADMIN_PRINCIPAL,
            actor="rerun",
            extra_images=(),
        )

    # Control: on a twin scene, the two are admitted one after the other.
    twin = await _image_scene(factory, bundle_storage, tmp_path)
    alone = await _image_consequence(
        factory, twin, await extra(twin), await rerun(twin)
    )
    if alone != IMAGE_EXPECTED:
        raise SetupStop(f"control did not admit both: {alone}")
    scene = await _image_scene(factory, bundle_storage, tmp_path)
    reached, release, holder = _pause_after_image(monkeypatch, scene.image)
    tasks: list[asyncio.Task] = []
    with _deadlocks(isolated_engine) as deadlocks:
        try:
            tasks.append(asyncio.create_task(extra(scene)))
            try:
                await asyncio.wait_for(reached.wait(), 20)
            except TimeoutError as exc:
                raise SetupStop("the extra import never inserted its image") from exc
            tasks.append(asyncio.create_task(rerun(scene)))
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
    found = await _image_consequence(factory, scene, *done)
    assert {**found, "40P01": len(deadlocks)} == {**IMAGE_EXPECTED, "40P01": 0}


# Review finding shown invalid (2026-11-26): a dry run's ImageCache is disabled
# (ingest.py:651), so it never calls resolve_image and needs no fake resolver.
async def test_a_dry_run_verifies_while_another_transaction_holds_a_task(
    api_app, isolated_engine, bundle_storage, tmp_path, monkeypatch
):
    """A dry run locks no task identity, so it verifies [A, B] while an upload's
    transaction holds A and B, instead of waiting on that writer until it commits."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    tag = uuid4().hex[:12]
    names = [f"dry-a-{tag}", f"dry-b-{tag}"]
    dataset = write_dataset(tmp_path / f"ds-{tag}", names)
    async with factory() as holder, factory() as session:
        await bundles.lock_task_identities(holder, [(ORG, name) for name in names])
        try:
            report = await asyncio.wait_for(
                ingest_dataset(
                    session, bundle_storage, ADMIN_PRINCIPAL, dataset, dry_run=True
                ),
                20,
            )
            verified: object = report.verified_only
        except TimeoutError:
            verified = "still waiting on a held identity lock"
            # Review finding shown invalid (2026-11-26): 20 s is a one-shot deadline
            # (Code rule 11), as spotting the blocked wait would poll pg_locks; this
            # frees A and B, drops the cancelled connection, so teardown can't hide it.
            await holder.rollback()
            with contextlib.suppress(Exception):
                await session.invalidate()
        await holder.rollback()
    assert verified == 2


async def test_a_batch_takes_its_org_locks_in_name_order_before_any_task(
    session, users, bundle_storage, tmp_path, lock_recorder: LockRecorder
):
    """A batch that lists org-b's task first still locks both task identities, then
    org-a before org-b, in a canonical publish's order, so the two cannot deadlock."""
    root = tmp_path / "ds"
    lines = ["[dataset]", 'name = "org-a/mixed"', 'version = "1.0.0"', ""]
    for org, name in (("org-b", "first"), ("org-a", "second")):
        digest = harbor_content_digest(write_bundle(root / name, name=f"{org}/{name}"))
        lines += ["[[tasks]]", f'name = "{org}/{name}"', f'digest = "{digest}"', ""]
    (root / "dataset.toml").write_text("\n".join(lines))
    principal = Principal(user_id=users["admin"], role=Role.ADMIN)

    report = await ingest_dataset(
        session, bundle_storage, principal, root, record_images=False
    )

    keys = lock_recorder.keys
    orgs = [key for key in keys if key.startswith("ge:org:")]
    assert [outcome.status for outcome in report.outcomes] == ["ingested"] * 2
    assert orgs[:2] == ["ge:org:org-a", "ge:org:org-b"], keys
    identities = {"ge:task:org-a/second", "ge:task:org-b/first"}
    assert identities <= set(keys[: keys.index(orgs[0])]), keys


async def test_a_same_org_lock_is_free_while_the_build_context_uploads(
    api_app, isolated_engine, bundle_storage, tmp_path, monkeypatch
):
    """While the import uploads its build context, another session takes the task's
    identity and org locks at once; the import takes both before the context row."""
    monkeypatch.setattr("ge_api.services.ingest.resolve_image", fake_resolver())
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    corpus = write_build_context(tmp_path / "corpus")
    name = f"ctx-{uuid4().hex[:12]}"
    dataset = write_dataset(corpus / "tasks", [name])
    uploading, release = asyncio.Event(), asyncio.Event()
    put_dir = bundle_storage.put_dir
    take_identities = ingest_service.lock_task_identities
    take_orgs = ingest_service.lock_orgs
    upsert_component = ingest_service._upsert_part_component
    steps: list[str] = []

    async def held_put_dir(source: Path):
        """Signal the upload, then upload *source* once the test releases it."""
        uploading.set()
        await release.wait()
        return await put_dir(source)

    async def noted_identities(*args, **kwargs):
        """Note that the import takes its identity locks, then take them."""
        steps.append("identity")
        return await take_identities(*args, **kwargs)

    async def noted_orgs(*args, **kwargs):
        """Note that the import takes its org locks, then take them."""
        steps.append("org")
        return await take_orgs(*args, **kwargs)

    async def noted_component(*args, **kwargs):
        """Note that the import writes a component row, then write it."""
        steps.append("row")
        return await upsert_component(*args, **kwargs)

    monkeypatch.setattr(bundle_storage, "put_dir", held_put_dir)
    monkeypatch.setattr(ingest_service, "lock_task_identities", noted_identities)
    monkeypatch.setattr(ingest_service, "lock_orgs", noted_orgs)
    monkeypatch.setattr(ingest_service, "_upsert_part_component", noted_component)
    task = asyncio.create_task(
        _ingest(factory, bundle_storage, dataset, ADMIN_PRINCIPAL, extra_images=())
    )
    try:
        try:
            await asyncio.wait_for(uploading.wait(), 20)
        except TimeoutError as exc:
            raise SetupStop(
                "the import never reached its build-context upload"
            ) from exc
        async with factory() as other:
            await other.execute(sa.text("SET LOCAL lock_timeout = '500ms'"))
            await bundles.lock_task_identities(other, [(ORG, name)])
            await lock_orgs(other, [ORG])
            await other.rollback()
        release.set()
        report = await asyncio.wait_for(task, 60)
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert [outcome.status for outcome in report.outcomes] == ["ingested"]
    assert report.build_context_component_id is not None
    assert steps[:3] == ["identity", "org", "row"], steps


def test_a_negative_commit_every_is_refused_before_any_import(monkeypatch, tmp_path):
    """`dataset --commit-every -2` exits 2 before any import starts, because a
    negative batch size would lock the wrong slice of task identities."""
    imports: list[object] = []

    async def record(args):
        """Stand in for the dataset import, recording that it started."""
        imports.append(args)
        return 0

    monkeypatch.setattr(cli, "_run_dataset", record)
    monkeypatch.setattr(cli, "set_rebuild_starter", lambda _starter: None)
    try:
        code = cli.main(["dataset", str(tmp_path), "--commit-every", "-2"])
    except SystemExit as exc:
        code = exc.code
    assert {"exit": code, "imports": len(imports)} == {"exit": 2, "imports": 0}
