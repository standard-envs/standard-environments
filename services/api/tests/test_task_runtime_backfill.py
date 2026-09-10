"""Offline promotion of task runtime requirements."""

from __future__ import annotations

import hashlib

from ge_api.db.tables import Task
from ge_api.services.task_runtime import inspect_task_runtime_files
from ge_api.services.task_runtime_backfill import (
    backfill_task_runtime,
    runtime_from_storage,
)
from ge_core.layer_manifest import LayerEntry, digest_bytes, encode_layer_manifest


def _digest(seed: str) -> str:
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


async def test_backfill_reads_each_bundle_and_promotes_runtime_facts(
    session, users, tmp_path, monkeypatch
) -> None:
    task_toml = (
        b'[task]\nname = "example/task"\n'
        b'[environment]\ndocker_image = "example:latest"\n'
        b'[verifier]\nenvironment_mode = "separate"\n'
        b'[verifier.environment]\ndocker_image = "grader:latest"\n'
    )
    dockerfile = b"FROM verifier:latest\n"
    compose = b"services:\n  sql-tools:\n    image: sql-tools:latest\n"
    archive_digest = _digest("archive")
    manifest = encode_layer_manifest(
        [
            LayerEntry(
                path="task.toml", digest=digest_bytes(task_toml), size=len(task_toml)
            ),
            LayerEntry(
                path="tests/Dockerfile",
                digest=digest_bytes(dockerfile),
                size=len(dockerfile),
            ),
            LayerEntry(
                path="environment/docker-compose.yaml",
                digest=digest_bytes(compose),
                size=len(compose),
            ),
        ]
    )
    payloads = {
        archive_digest: manifest,
        digest_bytes(task_toml): task_toml,
        digest_bytes(dockerfile): dockerfile,
        digest_bytes(compose): compose,
    }

    class Storage:
        async def get_prefix(self, digest, max_bytes):
            return payloads[digest][:max_bytes]

        async def get_bytes(self, digest):
            return payloads[digest]

    task = Task(
        org="example",
        name="task",
        version=1,
        digest=_digest("task"),
        archive_digest=archive_digest,
        contributor_id="dev-admin",
        title="Task",
    )
    session.add(task)
    await session.flush()

    monkeypatch.setattr(
        "ge_api.services.task_runtime_backfill.materialise_bundle",
        lambda *_args: (_ for _ in ()).throw(AssertionError("full materialisation")),
    )
    report = await backfill_task_runtime(session, Storage(), tmp_path / "cache")

    assert report.updated == 1
    assert report.failures == []
    assert task.runtime_verifier_environment_mode == "separate"
    assert task.runtime_has_explicit_steps is False
    assert task.runtime_image_references == [
        "example:latest",
        "grader:latest",
        "verifier:latest",
        "sql-tools:latest",
    ]

    # An indexed task is skipped by default and re-inspected only under force.
    task.runtime_image_references = ["example:latest"]
    await session.flush()
    assert (
        await backfill_task_runtime(session, Storage(), tmp_path / "cache")
    ).updated == 0
    forced = await backfill_task_runtime(
        session, Storage(), tmp_path / "cache", force=True
    )
    assert forced.updated == 1
    assert task.runtime_image_references[-1] == "sql-tools:latest"


async def test_legacy_archive_is_materialised_without_a_whole_object_read(
    tmp_path, monkeypatch
) -> None:
    archive_digest = _digest("legacy-archive")

    class Storage:
        async def get_prefix(self, digest, max_bytes):
            assert digest == archive_digest
            assert max_bytes == 1
            return b"\x1f"

        async def get_bytes(self, _digest):
            raise AssertionError("legacy archive was read into memory")

    async def materialise(_storage, digest, root):
        assert digest == archive_digest
        root.mkdir(parents=True)
        (root / "task.toml").write_text('[task]\nname = "legacy/task"\n')
        return root

    monkeypatch.setattr(
        "ge_api.services.task_runtime_backfill.materialise_bundle", materialise
    )

    runtime = await runtime_from_storage(Storage(), archive_digest, tmp_path / "task")

    assert runtime.has_explicit_steps is False


def test_unknown_verifier_mode_indexes_as_ineligible_shared_mode() -> None:
    runtime = inspect_task_runtime_files(
        '[verifier]\nenvironment_mode = "future-mode"\n',
        [],
    )

    assert runtime.verifier_environment_mode == "shared"


async def test_forced_backfill_pages_past_already_indexed_tasks(
    session, users, tmp_path
) -> None:
    """`--force` drops the missing-metadata filter, so a bounded run must page on
    the task-id cursor rather than re-select the same earliest tasks forever."""
    from uuid import UUID

    task_toml = (
        b'[task]\nname = "example/paged"\n[verifier]\nenvironment_mode = "shared"\n'
    )
    archive = _digest("paged-archive")
    manifest = encode_layer_manifest(
        [
            LayerEntry(
                path="task.toml", digest=digest_bytes(task_toml), size=len(task_toml)
            )
        ]
    )
    payloads = {archive: manifest, digest_bytes(task_toml): task_toml}

    class Storage:
        async def get_prefix(self, digest, max_bytes):
            return payloads[digest][:max_bytes]

        async def get_bytes(self, digest):
            return payloads[digest]

    ids = [UUID(int=1), UUID(int=2), UUID(int=3)]
    for i, tid in enumerate(ids):
        session.add(
            Task(
                task_id=tid,
                org="example",
                name=f"paged-{i}",
                version=1,
                digest=_digest(f"paged-{i}"),
                archive_digest=archive,
                contributor_id="dev-admin",
                title="Paged",
                runtime_verifier_environment_mode="shared",
                runtime_has_explicit_steps=False,
                runtime_image_references=["stale:latest"],
            )
        )
    await session.flush()

    first = await backfill_task_runtime(
        session, Storage(), tmp_path / "cache", force=True, limit=2
    )
    assert first.updated == 2
    assert first.last_task_id == ids[1]
    assert first.page_exhausted is False

    second = await backfill_task_runtime(
        session,
        Storage(),
        tmp_path / "cache",
        force=True,
        limit=2,
        after=first.last_task_id,
    )
    assert second.updated == 1
    assert second.last_task_id == ids[2]
    assert second.page_exhausted is True


async def test_deployment_force_promotes_pre_policy_indexed_source_task(
    session, users, tmp_path
) -> None:
    from ge_core.adapters.local_storage import LocalFileStorage

    root = tmp_path / "source"
    root.mkdir()
    (root / "environment").mkdir()
    (root / "task.toml").write_text(
        '[metadata.ge]\nimage_policy="on_demand"\n[metadata.ge.build_network]\nmode="none"\n'
        '[environment]\ndocker_image="task-local:1"\n'
    )
    (root / "environment/Dockerfile").write_text("FROM alpine:3.22\n")
    storage = LocalFileStorage(tmp_path / "objects")
    archive = (await storage.put_dir_layered(root)).digest
    task = Task(
        org="example",
        name="pre-policy-source",
        version=1,
        digest=_digest("pre-policy-source"),
        archive_digest=archive,
        contributor_id="dev-admin",
        title="Pre-policy source",
        runtime_verifier_environment_mode="shared",
        runtime_has_explicit_steps=False,
        runtime_image_references=["task-local:1", "alpine:3.22"],
        runtime_image_policy=None,
    )
    session.add(task)
    await session.flush()
    assert (
        await backfill_task_runtime(session, storage, tmp_path / "cache")
    ).updated == 0
    report = await backfill_task_runtime(
        session, storage, tmp_path / "cache", force=True
    )
    assert report.updated == 1
    assert report.failures == []
    assert task.runtime_image_policy == "on_demand"
    assert task.runtime_image_references == []
    assert (
        await backfill_task_runtime(session, storage, tmp_path / "cache")
    ).updated == 0
