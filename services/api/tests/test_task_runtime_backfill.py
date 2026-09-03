"""Offline promotion of task runtime requirements."""

from __future__ import annotations

import hashlib

from ge_api.db.tables import Task
from ge_api.services.task_runtime import inspect_task_runtime_files
from ge_api.services.task_runtime_backfill import (
    _runtime_from_storage,
    backfill_task_runtime,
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
        ]
    )
    payloads = {
        archive_digest: manifest,
        digest_bytes(task_toml): task_toml,
        digest_bytes(dockerfile): dockerfile,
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
    ]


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

    runtime = await _runtime_from_storage(Storage(), archive_digest, tmp_path / "task")

    assert runtime.has_explicit_steps is False


def test_unknown_verifier_mode_indexes_as_ineligible_shared_mode() -> None:
    runtime = inspect_task_runtime_files(
        '[verifier]\nenvironment_mode = "future-mode"\n',
        [],
    )

    assert runtime.verifier_environment_mode == "shared"
