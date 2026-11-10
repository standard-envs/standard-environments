"""The control plane reads a stored task's small files, never the whole bundle; bundles
stored as `ingest.py:876` does, wrapped in `WholeBundleGuard` (2026-09-29 incident)."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ge_api.schemas import SandboxSelection
from ge_api.testing import WholeBundleGuard, write_bundle
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.bundle import ADMISSION_FILES
from ge_core.layer_manifest import decode_layer_manifest
from ge_core.models.review import ReviewState

APPROVED = "registry.example/base/alpine@sha256:" + "a" * 64
WORLD = "environment/filesystem/meeting.mp4"


@pytest.mark.parametrize("role", ["environment", "tests", "steps/one/tests"])
async def test_unused_yml_compose_does_not_fetch_build_recipe(
    tmp_path: Path, role: str
) -> None:
    """An unexecuted .yml still gets read, but cannot expand the bundle view."""
    from ge_api.services.task_runtime import inspect_image_references
    from ge_core.bundle import admission_view
    from ge_core.storage_stream import SMALL_OBJECT_BYTES

    root = write_bundle(tmp_path / "task", name="fixture/task")
    (root / "task.toml").write_text(
        '[task]\nname="fixture/task"\n'
        '[environment]\ndocker_image="agent:1"\n'
        '[verifier]\nenvironment_mode="separate"\n'
        '[verifier.environment]\ndocker_image="verifier:1"\n'
        '[[steps]]\nname="one"\n'
    )
    directory = root / role
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "docker-compose.yml").write_text(
        "services:\n  side: {build: {context: ., dockerfile: unused.recipe}}\n"
    )
    (directory / "unused.recipe").write_bytes(
        b"FROM unused:1\n" + b"#" * SMALL_OBJECT_BYTES
    )
    assert "unused:1" not in inspect_image_references(root)
    storage = LocalFileStorage(tmp_path / "cas")
    digest = (await storage.put_dir_layered(root)).digest
    guard = WholeBundleGuard(storage)
    entries = decode_layer_manifest(await storage.get_bytes(digest))
    unused = next(e.digest for e in entries if e.path == f"{role}/unused.recipe")
    compose = next(e.digest for e in entries if e.path == f"{role}/docker-compose.yml")
    async with admission_view(guard, digest) as view:
        assert "unused:1" not in inspect_image_references(view)
    assert compose in guard.reads
    assert unused not in guard.reads


@pytest.mark.parametrize("role", ["environment", "tests", "steps/one/tests"])
async def test_prebuilt_role_does_not_fetch_its_unused_compose_main_recipe(
    tmp_path: Path, role: str
) -> None:
    """A prebuilt main skips its recipe, but its Compose sidecar still needs one."""
    from ge_api.services.task_runtime import inspect_image_references
    from ge_core.bundle import admission_view
    from ge_core.storage_stream import SMALL_OBJECT_BYTES

    root = write_bundle(tmp_path / "task", name="fixture/task")
    (root / "task.toml").write_text(
        '[task]\nname="fixture/task"\n'
        '[environment]\ndocker_image="agent:1"\n'
        '[verifier]\nenvironment_mode="separate"\n'
        '[verifier.environment]\ndocker_image="verifier:1"\n'
        '[[steps]]\nname="one"\n'
    )
    directory = root / role
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "docker-compose.yaml").write_text(
        "services:\n"
        "  main:\n    build: {context: ., dockerfile: unused.recipe}\n"
        "  side:\n    build: {context: ., dockerfile: side.recipe}\n"
    )
    (directory / "unused.recipe").write_bytes(
        b"FROM unused:1\n" + b"#" * SMALL_OBJECT_BYTES
    )
    (directory / "side.recipe").write_text("FROM side-base:1\n")
    storage = LocalFileStorage(tmp_path / "cas")
    digest = (await storage.put_dir_layered(root)).digest
    guard = WholeBundleGuard(storage)
    entries = decode_layer_manifest(await storage.get_bytes(digest))
    unused = next(e.digest for e in entries if e.path == f"{role}/unused.recipe")
    async with admission_view(guard, digest) as view:
        assert "side-base:1" in inspect_image_references(view)
    assert unused not in guard.reads


async def test_on_demand_main_recipe_stays_required_with_a_named_image(
    tmp_path: Path,
) -> None:
    """A source-build image name is its output alias, so its recipe is still read."""
    from ge_core.bundle import admission_view
    from ge_core.storage_stream import SMALL_OBJECT_BYTES, TooLarge

    root = _source_root(tmp_path / "task")
    (root / "environment/build/agent.Dockerfile").write_bytes(
        b"FROM alpine:3.22\n" + b"#" * SMALL_OBJECT_BYTES
    )
    storage = LocalFileStorage(tmp_path / "cas")
    digest = (await storage.put_dir_layered(root)).digest
    with pytest.raises(TooLarge, match="environment/build/agent.Dockerfile"):
        async with admission_view(storage, digest):
            pass


async def test_on_demand_still_refuses_compose_yml_from_a_bounded_view(
    tmp_path: Path,
) -> None:
    """Skipping .yml build expansion does not skip source-policy validation."""
    from ge_api.services.task_runtime import inspect_image_references
    from ge_core.bundle import admission_view
    from ge_core.harbor.image_sources import ImageSourceError

    root = _source_root(tmp_path / "task")
    (root / "environment/docker-compose.yml").write_text("services: {}\n")
    storage = LocalFileStorage(tmp_path / "cas")
    digest = (await storage.put_dir_layered(root)).digest
    async with admission_view(storage, digest) as view:
        with pytest.raises(ImageSourceError, match="Harbor-supported filename"):
            inspect_image_references(view)


def _apex_root(root: Path, name: str) -> Path:
    """An apex-agents-shaped bundle: a prebuilt image plus a large world file."""
    write_bundle(root, name=name)
    toml = root / "task.toml"
    toml.write_text(
        toml.read_text().replace(
            "[environment]\n", '[environment]\ndocker_image = "apex-agents-env:0.2.0"\n'
        )
    )
    (root / WORLD).parent.mkdir(parents=True)
    (root / WORLD).write_bytes(os.urandom(1024 * 1024))
    return root


def _source_root(root: Path) -> Path:
    """An `on_demand` source build whose compose names a non-default Dockerfile."""
    root = _apex_root(root, "terminal-fixture/task")
    toml = root / "task.toml"
    toml.write_text(
        toml.read_text().replace(
            'docker_image = "apex-agents-env:0.2.0"',
            'docker_image = "terminal-local:1"',
        )
        + '\n[metadata.ge]\nimage_policy="on_demand"\n'
        + '\n[metadata.ge.build_network]\nmode="allowlist"\n'
        + 'allowed_hosts=["registry.example"]\n'
        + f'\n[metadata.ge.source_images]\n"alpine:3.22"="{APPROVED}"\n'
    )
    (root / "environment/Dockerfile").unlink()
    (root / "environment/build").mkdir()
    (root / "environment/build/agent.Dockerfile").write_text("FROM alpine:3.22\n")
    (root / "environment/docker-compose.yaml").write_text(
        "services:\n  main:\n    image: terminal-local:1\n"
        "    build: {context: build, dockerfile: agent.Dockerfile}\n"
    )
    (root / "tests/Dockerfile").write_text("FROM terminal-local:1\nCOPY . /tests\n")
    return root


async def _stored(storage: LocalFileStorage, root: Path) -> str:
    return (await storage.put_dir_layered(root)).digest


async def _world_digest(storage: LocalFileStorage, archive_digest: str) -> str:
    entries = decode_layer_manifest(await storage.get_bytes(archive_digest))
    [world] = [entry.digest for entry in entries if entry.path == WORLD]
    assert world is not None
    return world


async def _admission_digests(storage: LocalFileStorage, archive_digest: str) -> set:
    entries = decode_layer_manifest(await storage.get_bytes(archive_digest))
    return {archive_digest} | {
        entry.digest for entry in entries if entry.path in ADMISSION_FILES
    }


def _indexed(archive_digest: str, org: str) -> SimpleNamespace:
    return SimpleNamespace(
        org=org,
        archive_digest=archive_digest,
        task_id=uuid4(),
        state=ReviewState.ACCEPTED,
        runtime_verifier_environment_mode="separate",
        runtime_has_explicit_steps=False,
        runtime_image_references=["apex-agents-env:0.2.0"],
        runtime_image_policy=None,
    )


def _source_settings():
    from ge_core.config import Settings

    settings = Settings()
    settings.gcpbatch.egress_sidecar_image = (
        "registry.example/platform/egress@sha256:" + "e" * 64
    )
    return settings


async def test_gcpbatch_run_group_submit_reads_only_admission_files(
    tmp_path, monkeypatch
) -> None:
    """The incident path: `POST /run-groups` -> `resolve_run_group_sandboxes`."""
    from ge_api.services.sandbox import (
        SandboxPreflightPending,
        resolve_run_group_sandboxes,
    )

    storage = LocalFileStorage(tmp_path / "cas")
    digests = [
        await _stored(storage, _apex_root(tmp_path / f"t{n}", f"apex-agents/t{n}"))
        for n in range(3)
    ]
    guard = WholeBundleGuard(storage)
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )

    async def mapped(_session, references):
        return {
            ref: f"registry.example/{ref}@sha256:{'b' * 64}" for ref in references
        }, []

    monkeypatch.setattr("ge_api.services.sandbox.registry_image_map", mapped)
    resolved = await resolve_run_group_sandboxes(
        SandboxSelection(provider="gcpbatch", project_id="p", region="r"),
        settings=_source_settings(),
        tasks=[_indexed(digest, "apex-agents") for digest in digests],
        session=AsyncMock(scalars=AsyncMock(return_value=[])),
        storage=guard,
    )

    assert all(isinstance(entry, SandboxPreflightPending) for entry in resolved)
    allowed = set().union(*[await _admission_digests(storage, d) for d in digests])
    assert guard.reads and set(guard.reads) <= allowed


async def test_a_tarball_task_in_a_run_group_is_refused_by_name_not_a_500(
    tmp_path, monkeypatch
) -> None:
    """Review: batch admission let LegacyTarballBundle escape as a 500; like the docker
    lane it is a refusal naming `ge-ingest restore-layered`."""
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_api.services.sandbox import resolve_run_group_sandboxes

    storage = LocalFileStorage(tmp_path / "cas")
    tarball = await storage.put_dir(_apex_root(tmp_path / "t", "apex-agents/t"))
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )

    with pytest.raises(JobSubmissionRefused, match="restore-layered"):
        await resolve_run_group_sandboxes(
            SandboxSelection(provider="gcpbatch", project_id="p", region="r"),
            settings=_source_settings(),
            tasks=[_indexed(tarball.digest, "apex-agents")],
            session=AsyncMock(scalars=AsyncMock(return_value=[])),
            storage=storage,
        )


@pytest.mark.parametrize("mirrored", [False, True])
async def test_gcpbatch_run_group_source_build_reads_only_admission_files(
    tmp_path, monkeypatch, mirrored
) -> None:
    """Freeze grouped source images with optional mirrors without reading world data."""
    from ge_api.services.sandbox import resolve_run_group_sandboxes

    settings = _source_settings()
    expected = APPROVED
    if mirrored:
        settings.runner.source_image_mirrors = {
            "registry.example": "mirror.example/cache"
        }
        expected = APPROVED.replace("registry.example/", "mirror.example/cache/")
    storage = LocalFileStorage(tmp_path / "cas")
    digest = await _stored(storage, _source_root(tmp_path / "source"))
    world = await _world_digest(storage, digest)
    guard = WholeBundleGuard(storage)
    task = _indexed(digest, "terminal-fixture")
    task.runtime_image_policy = "on_demand"
    task.runtime_image_references = []
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    monkeypatch.setattr(
        "ge_api.services.sandbox.registry_image_map", AsyncMock(return_value=({}, []))
    )

    [held] = await resolve_run_group_sandboxes(
        SandboxSelection(provider="gcpbatch", project_id="p", region="r"),
        settings=settings,
        tasks=[task],
        session=AsyncMock(scalars=AsyncMock(return_value=[])),
        storage=guard,
    )

    assert held.environment_kwargs["images"] == {"alpine:3.22": expected}
    assert world not in guard.reads


@pytest.mark.parametrize("mirrored", [False, True])
@pytest.mark.parametrize("provider", ["docker", "gcpbatch"])
async def test_single_submit_reads_only_admission_files(
    tmp_path, monkeypatch, mirrored, provider
) -> None:
    """Freeze single source images with optional mirrors without reading world data."""
    from ge_api.services.sandbox import resolve_sandbox

    settings = _source_settings()
    expected = APPROVED
    if mirrored:
        settings.runner.source_image_mirrors = {
            "registry.example": "mirror.example/cache"
        }
        expected = APPROVED.replace("registry.example/", "mirror.example/cache/")
    storage = LocalFileStorage(tmp_path / "cas")
    digest = await _stored(storage, _source_root(tmp_path / "source"))
    world = await _world_digest(storage, digest)
    guard = WholeBundleGuard(storage)
    task = _indexed(digest, "terminal-fixture")
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )

    liveness = AsyncMock(return_value=set())
    _, kwargs = await resolve_sandbox(
        SandboxSelection(provider="docker")
        if provider == "docker"
        else SandboxSelection(provider="gcpbatch", project_id="p", region="r"),
        settings=settings,
        storage=guard,
        task=task,
        session=AsyncMock(scalars=AsyncMock(return_value=[])),
        image_liveness=liveness,
    )

    assert kwargs["images"] == {"alpine:3.22": expected}
    assert world not in guard.reads
    if provider == "gcpbatch":
        liveness.assert_awaited_once_with({expected})


@pytest.mark.parametrize("malformed", [False, True])
async def test_single_submit_refuses_an_unavailable_mirror(
    tmp_path, monkeypatch, malformed
):
    """Refuse malformed mirror configuration or a missing mirror digest at admission."""
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_api.services.sandbox import resolve_sandbox

    settings = _source_settings()
    settings.runner.source_image_mirrors = {
        "registry.example": "https://bad/path" if malformed else "mirror.example/cache"
    }
    expected = APPROVED.replace("registry.example/", "mirror.example/cache/")
    storage = LocalFileStorage(tmp_path / "cas")
    digest = await _stored(storage, _source_root(tmp_path / "source"))
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    liveness = AsyncMock(return_value={expected})

    reason = (
        "source image mirror:"
        if malformed
        else "source image approval is no longer available"
    )
    with pytest.raises(JobSubmissionRefused, match=reason):
        await resolve_sandbox(
            SandboxSelection(provider="gcpbatch", project_id="p", region="r"),
            settings=settings,
            storage=storage,
            task=_indexed(digest, "terminal-fixture"),
            session=AsyncMock(scalars=AsyncMock(return_value=[])),
            image_liveness=liveness,
        )
    if malformed:
        liveness.assert_not_awaited()
    else:
        liveness.assert_awaited_once_with({expected})


async def test_docker_freeze_reads_only_admission_files(tmp_path, session) -> None:
    from ge_api.services.sandbox import resolve_sandbox
    from ge_core.config import Settings

    storage = LocalFileStorage(tmp_path / "cas")
    root = write_bundle(tmp_path / "task", name="plain/task")
    (root / WORLD).parent.mkdir(parents=True)
    (root / WORLD).write_bytes(os.urandom(1024 * 1024))
    (root / "environment/Dockerfile").write_text(
        "FROM us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/base@sha256:"
        + "c" * 64
        + "\n"
    )
    digest = await _stored(storage, root)
    world = await _world_digest(storage, digest)
    guard = WholeBundleGuard(storage)

    environment, kwargs = await resolve_sandbox(
        SandboxSelection(provider="docker"),
        settings=Settings(),
        storage=guard,
        task=_indexed(digest, "plain"),
        session=session,
    )

    assert environment == "docker"
    assert list(kwargs["images"]) == [
        "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/base@sha256:" + "c" * 64
    ]
    assert world not in guard.reads


async def test_runtime_index_of_a_source_build_copies_no_bundle(tmp_path) -> None:
    from ge_api.services.task_runtime_backfill import facts_from_storage

    storage = LocalFileStorage(tmp_path / "cas")
    digest = await _stored(storage, _source_root(tmp_path / "source"))
    world = await _world_digest(storage, digest)
    guard = WholeBundleGuard(storage)

    runtime = (await facts_from_storage(guard, digest))[0]

    assert runtime.image_policy == "on_demand"
    assert runtime.verifier_environment_mode == "separate"
    assert world not in guard.reads


async def test_regrade_eligibility_reads_only_task_toml(tmp_path) -> None:
    from ge_api.services.regrade import stored_task_regrade_reasons

    storage = LocalFileStorage(tmp_path / "cas")
    digest = await _stored(storage, _apex_root(tmp_path / "t", "apex-agents/t"))
    guard = WholeBundleGuard(storage)
    task = SimpleNamespace(archive_digest=digest)

    reasons = await stored_task_regrade_reasons(task, storage=guard)

    assert reasons == []
    assert len(guard.reads) == 2  # the manifest and task.toml


@pytest.mark.parametrize("indexed", [True, False])
async def test_dataset_image_inventory_copies_no_bundle(
    session, users, tmp_path, indexed
) -> None:
    from ge_api.db.tables import Task
    from ge_api.services.dataset_images import dataset_source_builds

    storage = LocalFileStorage(tmp_path / "cas")
    digest = await _stored(storage, _source_root(tmp_path / "source"))
    world = await _world_digest(storage, digest)
    session.add(
        Task(
            org="terminal-fixture",
            name="task",
            version=1,
            digest="sha256:" + "d" * 64,
            archive_digest=digest,
            state=ReviewState.ACCEPTED,
            contributor_id="dev-admin",
            title="Source build",
            runtime_image_policy="on_demand" if indexed else None,
            runtime_image_references=[] if indexed else None,
        )
    )
    await session.flush()
    guard = WholeBundleGuard(storage)

    builds = await dataset_source_builds(
        session,
        guard,
        dataset="terminal-fixture",
        bundle_root=tmp_path / "bundles",
    )

    assert builds == [f"{digest}/environment/main", f"{digest}/tests/main"]
    assert world not in guard.reads
    assert not (tmp_path / "bundles").exists()


async def test_an_uploaded_bundle_is_stored_as_a_layer_manifest(
    client, users, bundle_storage, bundle_dir
) -> None:
    from ge_api.services.bundles import archive_dir
    from ge_api.testing import as_user

    response = await client.post(
        "/bundles",
        files={"bundle": ("b.tar.gz", archive_dir(bundle_dir), "application/gzip")},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 201, response.text
    archive = response.json()["task"]["archive_digest"]
    assert await bundle_storage.get_prefix(archive, 1) == b"{"


async def test_an_uploaded_bundle_with_a_symlink_is_refused_not_a_500(
    client, users, bundle_dir
) -> None:
    """Review: the layered default raises a bare ValueError on a symlink, which the
    route answered with a 500; it is a bundle the upload refuses (422)."""
    import io
    import tarfile

    from ge_api.testing import as_user

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        tar.add(bundle_dir, arcname=".")
        link = tarfile.TarInfo("tests/alias.sh")
        link.type, link.linkname = tarfile.SYMTYPE, "../task.toml"
        tar.addfile(link)
    response = await client.post(
        "/bundles",
        files={"bundle": ("b.tar.gz", buffer.getvalue(), "application/gzip")},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 422, response.text
    assert "tests/alias.sh" in response.json()["detail"]


async def test_restore_layered_repoints_a_tarball_task_at_its_manifest(
    session, users, bundle_storage, tmp_path
) -> None:
    from ge_api.services.bundle_restore import restore_layered_bundles
    from ge_api.services.bundles import ingest_bundle
    from ge_api.services.task_runtime_backfill import facts_from_storage
    from ge_core.ports.identity import Principal, Role

    root = _apex_root(tmp_path / "tarred", "benchmark-conversion-agent-eval/t")
    contributor = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
    legacy = await ingest_bundle(
        session, bundle_storage, contributor, root, layered=False
    )
    task = legacy.task
    tarball = task.archive_digest
    assert await bundle_storage.get_prefix(tarball, 1) != b"{"

    dry = await restore_layered_bundles(session, bundle_storage, dry_run=True)
    assert dry.tarballs == [tarball] and task.archive_digest == tarball
    report = await restore_layered_bundles(session, bundle_storage)

    assert report.failures == []
    assert report.restored == {tarball: task.archive_digest}
    assert task.archive_digest == await _stored(bundle_storage, root)
    guard = WholeBundleGuard(bundle_storage)
    runtime = (await facts_from_storage(guard, task.archive_digest))[0]
    # The prebuilt image is pulled, so the corpus Dockerfile's base is never built.
    assert runtime.image_references == ("apex-agents-env:0.2.0",)


async def test_one_unreadable_tarball_stops_no_other_restore(
    session, users, bundle_storage, tmp_path
) -> None:
    """Review: an extract failure raised out of the loop, so later archives were not
    restored and the report was lost."""
    from ge_api.services.bundle_restore import restore_layered_bundles
    from ge_api.services.bundles import ingest_bundle
    from ge_core.ports.identity import Principal, Role

    contributor = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
    tasks = [
        (
            await ingest_bundle(
                session,
                bundle_storage,
                contributor,
                _apex_root(tmp_path / name, f"benchmark-conversion-agent-eval/{name}"),
                layered=False,
            )
        ).task
        for name in ("a", "b")
    ]
    broken, fine = sorted(tasks, key=lambda task: task.archive_digest)
    broken_digest, fine_digest = broken.archive_digest, fine.archive_digest

    class Flaky(WholeBundleGuard):
        async def extract_dir(self, digest, target):
            if digest == broken_digest:
                raise OSError("object read failed")
            return await self._inner.extract_dir(digest, target)

        async def put_dir_layered(self, source):
            return await self._inner.put_dir_layered(source)

    report = await restore_layered_bundles(session, Flaky(bundle_storage))

    assert report.failures == [f"{broken_digest}: OSError: object read failed"]
    assert list(report.restored) == [fine_digest]
    assert broken.archive_digest == broken_digest
    assert fine.archive_digest == report.restored[fine_digest]


class WriteRecorder(WholeBundleGuard):
    """Records every object written; a whole-tree upload fails the test."""

    def __init__(self, inner) -> None:
        super().__init__(inner)
        self.writes: list[str] = []

    async def put_bytes(self, data, *, content_type=None):
        stored = await self._inner.put_bytes(data, content_type=content_type)
        self.writes.append(stored.digest)
        return stored

    async def put_dir_layered(self, source):
        raise AssertionError(f"whole-tree upload of {source}")


def _changed(parent, child) -> set[str]:
    before = {entry.path: entry.digest for entry in parent}
    return {entry.path for entry in child if before.get(entry.path) != entry.digest}


async def test_a_fork_stores_one_file_and_a_manifest(
    session, users, bundle_storage, tmp_path
) -> None:
    from ge_api.services.bundles import harbor_content_digest, ingest_bundle
    from ge_api.services.forks import fork_task, rewrite_task_name
    from ge_core.ports.identity import Principal, Role

    contributor = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
    root = _apex_root(tmp_path / "parent", "apex-agents/parent")
    parent = (
        await ingest_bundle(session, bundle_storage, contributor, root, layered=True)
    ).task
    recorder = WriteRecorder(bundle_storage)

    result = await fork_task(session, recorder, contributor, parent, name="forked")

    parent_entries = decode_layer_manifest(
        await bundle_storage.get_bytes(parent.archive_digest)
    )
    fork_entries = decode_layer_manifest(
        await bundle_storage.get_bytes(result.archive_digest)
    )
    assert _changed(parent_entries, fork_entries) == {"task.toml"}
    assert len(recorder.writes) == 2 and recorder.writes[-1] == result.archive_digest
    assert (
        await _world_digest(bundle_storage, parent.archive_digest) not in recorder.reads
    )
    rewrite_task_name(root / "task.toml", "apex-agents/forked")
    assert result.digest == harbor_content_digest(root)


async def test_draft_seed_edit_revert_fork_and_gate_copy_no_bundle(
    session, users, bundle_storage, tmp_path
) -> None:
    from ge_api.services import authoring
    from ge_api.services.bundles import harbor_content_digest, ingest_bundle
    from ge_core.ports.identity import Principal, Role

    owner = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
    root = _apex_root(tmp_path / "base", "apex-agents/base")
    task = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task
    world = await _world_digest(bundle_storage, task.archive_digest)
    guard = WriteRecorder(bundle_storage)

    draft = await authoring.create_or_resume_draft(session, guard, owner, task.task_id)
    assert draft.manifest_digest == task.archive_digest
    edited = await authoring.write_draft_file(
        session,
        guard,
        owner,
        draft.draft_id,
        "instruction.md",
        "Edited instruction.\n",
        expected_revision=draft.current_revision_id,
    )
    (root / "instruction.md").write_text("Edited instruction.\n")
    assert edited.harbor_digest == harbor_content_digest(root)
    await authoring.seed_draft_gate_projection(
        session, guard, owner, draft.draft_id, edited.current_revision_id
    )
    reverted = await authoring.revert_draft(
        session,
        guard,
        owner,
        draft.draft_id,
        draft.current_revision_id,
        expected_revision=edited.current_revision_id,
    )
    assert reverted.harbor_digest == task.digest
    fork = await authoring.create_or_resume_fork_draft(
        session, guard, owner, task.task_id, name="base-fork"
    )

    assert fork.created
    assert world not in guard.reads


@pytest.mark.parametrize("shape", ["plain", "apex", "source", "steps", "many-steps"])
async def test_a_parse_view_parses_like_the_whole_tree(tmp_path, shape) -> None:
    """`PARSE_FILES` drift guard: the skeleton view must parse as the tree does.

    `many-steps` is a multi-step eval: 33 steps, the last graded by its own image."""
    from ge_api.services.bundles import (
        harbor_content_digest,
        harbor_content_digest_from_entries,
        parse_bundle,
    )
    from ge_core.bundle import parse_view

    if shape == "source":
        root = _source_root(tmp_path / "t")
    elif shape == "apex":
        root = _apex_root(tmp_path / "t", "apex-agents/t")
    else:
        root = write_bundle(tmp_path / "t", name="plain/t")
        (root / ".gitignore").write_text("*.log\n")
        (root / "tests/run.log").write_text("ignored by the digest\n")
        (root / "README.md").write_text("Read me.\n")
    if shape == "steps":
        toml = root / "task.toml"
        toml.write_text(toml.read_text() + '\n[[steps]]\nname = "one"\n')
        (root / "steps/one").mkdir(parents=True)
        (root / "steps/one/instruction.md").write_text(
            (root / "instruction.md").read_text()
        )
    if shape == "many-steps":
        names = [f"call_{n:02d}" for n in range(1, 33)] + ["report"]
        toml = root / "task.toml"
        steps = "".join(f'\n[[steps]]\nname = "{name}"\n' for name in names)
        toml.write_text(toml.read_text() + steps)
        for name in names:
            (root / "steps" / name).mkdir(parents=True)
            (root / "steps" / name / "instruction.md").write_text("Answer the job.\n")
        (root / "steps/report/tests").mkdir()
        (root / "steps/report/tests/Dockerfile").write_text("FROM python:3.13-slim\n")
    storage = LocalFileStorage(tmp_path / "cas")
    guard = WholeBundleGuard(storage)

    async with parse_view(guard, await _stored(storage, root)) as opened:
        assert parse_bundle(opened.root) == parse_bundle(root)
        derived = harbor_content_digest_from_entries(opened.root, opened.entries)
        assert derived == harbor_content_digest(root)


async def test_a_compose_dockerfile_name_is_never_a_glob(tmp_path) -> None:
    """A compose dockerfile name is never a glob."""
    from ge_core.bundle import admission_view

    root = _source_root(tmp_path / "source")
    (root / "environment/docker-compose.yaml").write_text(
        "services:\n  main:\n    build: {context: ., dockerfile: '**'}\n"
    )
    storage = LocalFileStorage(tmp_path / "cas")
    digest = await _stored(storage, root)
    guard = WholeBundleGuard(storage)

    async with admission_view(guard, digest) as view:
        assert WORLD not in view.tree.files
    assert await _world_digest(storage, digest) not in guard.reads


@pytest.mark.parametrize("shape", ["hidden", "dir-only-environment"])
async def test_harbor_digest_from_manifest_matches_tree(tmp_path, shape) -> None:
    """SN-2: the digest from entries equals Harbor's over the real tree."""
    from ge_api.services.bundles import harbor_content_digest, parse_bundle
    from ge_core.bundle import parse_view

    root = write_bundle(tmp_path / "t", name="plain/t")
    if shape == "hidden":
        (root / "environment/.hidden").mkdir(parents=True)
        (root / "environment/.hidden/f").write_text("hidden\n")
        (root / ".gitignore").write_text("*.log\n")
        (root / "tests/run.log").write_text("ignored\n")
    else:
        (root / "environment/empty").mkdir(parents=True)
    storage = LocalFileStorage(tmp_path / "cas")

    async with parse_view(storage, await _stored(storage, root)) as opened:
        assert harbor_content_digest(opened.root) == harbor_content_digest(root)
        assert parse_bundle(opened.root) == parse_bundle(root)


async def test_a_view_refuses_bytes_it_did_not_fetch(tmp_path) -> None:
    """A reader outside a view's file set fails loudly instead of reading an
    empty placeholder (red before SN-U3: the skeleton view returned b"")."""
    from ge_core.bundle import parse_view
    from ge_core.task_tree import NotFetched

    root = write_bundle(tmp_path / "t", name="plain/t")
    (root / "solution").mkdir(exist_ok=True)
    (root / "solution/solve.sh").write_text("echo solved\n")
    storage = LocalFileStorage(tmp_path / "cas")

    async with parse_view(storage, await _stored(storage, root)) as opened:
        assert (opened.root / "solution/solve.sh").is_file()
        with pytest.raises(NotFetched):
            (opened.root / "solution/solve.sh").read_bytes()


async def test_an_oversized_instruction_is_refused_before_transfer(tmp_path) -> None:
    """An oversized instruction is refused before transfer."""
    from ge_core.bundle import parse_view
    from ge_core.storage_stream import TooLarge

    root = write_bundle(tmp_path / "t", name="plain/t")
    (root / "instruction.md").write_bytes(b"x" * (3 * 1024 * 1024))
    storage = LocalFileStorage(tmp_path / "cas")
    digest = await _stored(storage, root)
    entries = decode_layer_manifest(await storage.get_bytes(digest))
    [big] = [entry.digest for entry in entries if entry.path == "instruction.md"]
    guard = WholeBundleGuard(storage)

    with pytest.raises(TooLarge):
        async with parse_view(guard, digest):
            pass
    assert big not in guard.reads


async def test_a_parse_view_writes_nothing_to_disk(tmp_path, monkeypatch) -> None:
    """A parse view writes nothing to disk."""
    import tempfile

    from ge_core.bundle import parse_view

    root = _apex_root(tmp_path / "t", "apex-agents/t")
    storage = LocalFileStorage(tmp_path / "cas")
    digest = await _stored(storage, root)

    def refuse(*_a, **_k):
        """Fail the test on any filesystem write."""
        raise AssertionError("a bundle view must not create a directory")

    monkeypatch.setattr(tempfile, "mkdtemp", refuse)
    async with parse_view(storage, digest) as opened:
        assert (opened.root / WORLD).is_file()


async def test_an_uploaded_bundle_with_an_oversized_parsed_file_is_refused_by_name(
    client, users, bundle_dir
) -> None:
    """Review (layer 2): a parsed file past its read cap was an unmapped 500; it is
    a refusal naming the file."""
    import io
    import tarfile

    from ge_api.testing import as_user

    (bundle_dir / "instruction.md").write_bytes(b"x" * (3 * 1024 * 1024))
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        tar.add(bundle_dir, arcname=".")
    response = await client.post(
        "/bundles",
        files={"bundle": ("b.tar.gz", buffer.getvalue(), "application/gzip")},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 422, response.text
    assert "instruction.md" in response.json()["detail"]


@pytest.mark.parametrize(
    "request_kwargs",
    [{"files": {"other": ("x.txt", b"x", "text/plain")}}, {"json": {"bundle": "x"}}],
    ids=["no-bundle-part", "not-multipart"],
)
async def test_an_upload_without_a_bundle_part_keeps_fastapis_422(
    client, users, request_kwargs
) -> None:
    """Review (layer 2): a missing part was FastAPI's field error before streaming;
    clients keyed on `loc` still get it."""
    from ge_api.testing import as_user

    response = await client.post(
        "/bundles", headers=as_user("dev-contributor"), **request_kwargs
    )

    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"] == ["body", "bundle"]


async def test_a_zero_byte_bundle_part_is_an_empty_upload(client, users) -> None:
    """A bundle part with no bytes stays the 400 it always was."""
    from ge_api.testing import as_user

    response = await client.post(
        "/bundles",
        files={"bundle": ("b.tar.gz", b"", "application/gzip")},
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 400, response.text
