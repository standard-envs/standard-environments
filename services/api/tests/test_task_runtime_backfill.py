"""Offline promotion of task runtime requirements."""

from __future__ import annotations

import hashlib

from ge_api.db.tables import Task
from ge_api.services.task_runtime import (
    RUNTIME_INDEX_REVISION,
    inspect_task_runtime_files,
)
from ge_api.services.task_runtime_backfill import (
    backfill_task_runtime,
    facts_from_storage,
)
from ge_core.layer_manifest import LayerEntry, digest_bytes, encode_layer_manifest


def _digest(seed: str) -> str:
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


def _storage(payloads: dict[str, bytes]):
    """A CAS stub serving the backfill's reads from *payloads*, keyed by digest."""

    class Storage:
        """The two CAS reads the backfill makes."""

        async def get_prefix(self, digest, max_bytes):
            """The first *max_bytes* of the object under *digest*."""
            return payloads[digest][:max_bytes]

        async def get_bytes(self, digest):
            """The whole object under *digest*."""
            return payloads[digest]

    return Storage()


async def test_backfill_reads_each_bundle_and_promotes_runtime_facts(
    session, users
) -> None:
    """Backfill reads each bundle and promotes runtime facts."""
    task_toml = (
        b'[task]\nname = "example/task"\n'
        b'[environment]\ndocker_image = "example:latest"\n'
        b'[verifier]\nenvironment_mode = "separate"\n'
        b'[verifier.environment]\ndocker_image = "grader:latest"\n'
    )
    dockerfile = b"FROM verifier:latest\n"
    compose = b"services:\n  sql-tools:\n    image: sql-tools:latest\n"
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
    # Production stores a manifest under its own content address.
    archive_digest = digest_bytes(manifest)
    payloads = {
        archive_digest: manifest,
        digest_bytes(task_toml): task_toml,
        digest_bytes(dockerfile): dockerfile,
        digest_bytes(compose): compose,
    }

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

    report = await backfill_task_runtime(session, _storage(payloads))

    assert report.updated == 1
    assert report.failures == []
    assert task.runtime_verifier_environment_mode == "separate"
    assert task.runtime_has_explicit_steps is False
    # `grader:latest` is pulled, so the tests/Dockerfile it replaces is never built.
    assert task.runtime_image_references == [
        "example:latest",
        "grader:latest",
        "sql-tools:latest",
    ]

    # An indexed task is skipped by default and re-inspected only under force.
    task.runtime_image_references = ["example:latest"]
    await session.flush()
    assert (await backfill_task_runtime(session, _storage(payloads))).updated == 0
    forced = await backfill_task_runtime(session, _storage(payloads), force=True)
    assert forced.updated == 1
    assert task.runtime_image_references[-1] == "sql-tools:latest"


async def test_force_backfill_adds_a_compose_build_base(session, users) -> None:
    """A task indexed before compose `build:` bases counted gains the collector's."""
    task_toml = b'[task]\nname = "apex/task"\n[environment]\ndocker_image = "env:1"\n'
    compose = (
        b"services:\n  collector:\n    build:\n"
        b"      context: ${CONTEXT_DIR}/collector\n      dockerfile: Dockerfile\n"
    )
    dockerfile = b"FROM apex-swe-collector:0.1.0\nCOPY grade.py /g.py\n"
    files = {
        "task.toml": task_toml,
        "environment/docker-compose.yaml": compose,
        "environment/collector/Dockerfile": dockerfile,
    }
    manifest = encode_layer_manifest(
        [
            LayerEntry(path=path, digest=digest_bytes(data), size=len(data))
            for path, data in files.items()
        ]
    )
    archive_digest = digest_bytes(manifest)
    payloads = {
        archive_digest: manifest,
        **{digest_bytes(d): d for d in files.values()},
    }

    task = Task(
        org="apex",
        name="task",
        version=1,
        digest=_digest("apex-task"),
        archive_digest=archive_digest,
        contributor_id="dev-admin",
        title="Task",
        runtime_verifier_environment_mode="shared",
        runtime_has_explicit_steps=False,
        runtime_image_references=["env:1"],
    )
    session.add(task)
    await session.flush()

    forced = await backfill_task_runtime(session, _storage(payloads), force=True)

    assert forced.failures == []
    assert task.runtime_image_references == ["env:1", "apex-swe-collector:0.1.0"]


async def test_the_sweep_reindexes_a_task_stamped_by_an_older_inspector(
    session, users
) -> None:
    """85-python-dependency-checker-fork: indexed without its collector's base, with no
    stamp. The default sweep (no `force`) re-inspects it once and stamps the row."""
    task_toml = b'[task]\nname = "apex/task"\n[environment]\ndocker_image = "env:1"\n'
    compose = (
        b"services:\n  collector:\n    build:\n"
        b"      context: ${CONTEXT_DIR}/collector\n      dockerfile: Dockerfile\n"
    )
    dockerfile = b"FROM apex-swe-collector:0.1.0\n"
    files = {
        "task.toml": task_toml,
        "environment/docker-compose.yaml": compose,
        "environment/collector/Dockerfile": dockerfile,
    }
    manifest = encode_layer_manifest(
        [
            LayerEntry(path=path, digest=digest_bytes(data), size=len(data))
            for path, data in files.items()
        ]
    )
    archive_digest = digest_bytes(manifest)
    payloads = {
        archive_digest: manifest,
        **{digest_bytes(d): d for d in files.values()},
    }
    task = Task(
        org="apex",
        name="stale",
        version=1,
        digest=_digest("apex-stale"),
        archive_digest=archive_digest,
        contributor_id="dev-admin",
        title="Task",
        runtime_verifier_environment_mode="shared",
        runtime_has_explicit_steps=False,
        runtime_image_references=["env:1"],
        runtime_index_revision=None,
    )
    session.add(task)
    await session.flush()

    first = await backfill_task_runtime(session, _storage(payloads))
    again = await backfill_task_runtime(session, _storage(payloads))

    assert first.updated == 1
    assert task.runtime_image_references == ["env:1", "apex-swe-collector:0.1.0"]
    assert task.runtime_index_revision == RUNTIME_INDEX_REVISION
    assert again.updated == 0


async def test_legacy_tarball_is_refused_by_name_without_a_read() -> None:
    import pytest

    from ge_core.bundle import LegacyTarballBundle

    archive_digest = _digest("legacy-archive")

    class Storage:
        async def get_prefix(self, digest, max_bytes):
            assert (digest, max_bytes) == (archive_digest, 1)
            return b"\x1f"

        async def get_bytes(self, _digest):
            raise AssertionError("legacy archive was read")

    with pytest.raises(LegacyTarballBundle, match="restore-layered"):
        await facts_from_storage(Storage(), archive_digest)


def test_unknown_verifier_mode_indexes_as_ineligible_shared_mode() -> None:
    runtime = inspect_task_runtime_files(
        '[verifier]\nenvironment_mode = "future-mode"\n',
        {},
    )

    assert runtime.verifier_environment_mode == "shared"


async def test_forced_backfill_pages_past_already_indexed_tasks(session, users) -> None:
    """`--force` drops the missing-metadata filter, so a bounded run must page on
    the task-id cursor rather than re-select the same earliest tasks forever."""
    from uuid import UUID

    task_toml = (
        b'[task]\nname = "example/paged"\n[verifier]\nenvironment_mode = "shared"\n'
    )
    manifest = encode_layer_manifest(
        [
            LayerEntry(
                path="task.toml", digest=digest_bytes(task_toml), size=len(task_toml)
            )
        ]
    )
    archive = digest_bytes(manifest)
    payloads = {archive: manifest, digest_bytes(task_toml): task_toml}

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
        session, _storage(payloads), force=True, limit=2
    )
    assert first.updated == 2
    assert first.last_task_id == ids[1]
    assert first.page_exhausted is False

    second = await backfill_task_runtime(
        session,
        _storage(payloads),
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
        runtime_index_revision=RUNTIME_INDEX_REVISION,
    )
    session.add(task)
    await session.flush()
    assert (await backfill_task_runtime(session, storage)).updated == 0
    report = await backfill_task_runtime(session, storage, force=True)
    assert report.updated == 1
    assert report.failures == []
    assert task.runtime_image_policy == "on_demand"
    assert task.runtime_image_references == []
    assert (await backfill_task_runtime(session, storage)).updated == 0


async def test_backfill_reads_the_case_key_as_the_indexer_does(session, users) -> None:
    """The backfill and the bundle indexer read `[metadata] case` with one rule, so a
    padded value pairs the same tasks whichever path indexed them."""
    task_toml = (
        b'[task]\nname = "example/case"\n[metadata]\ncase = " ge-d02 "\n'
        b'[environment]\ndocker_image = "example:latest"\n'
    )
    manifest = encode_layer_manifest(
        [
            LayerEntry(
                path="task.toml", digest=digest_bytes(task_toml), size=len(task_toml)
            )
        ]
    )
    payloads = {digest_bytes(manifest): manifest, digest_bytes(task_toml): task_toml}

    task = Task(
        org="example",
        name="case",
        version=1,
        digest=_digest("case"),
        archive_digest=digest_bytes(manifest),
        contributor_id="dev-admin",
        title="Case",
    )
    session.add(task)
    await session.flush()
    assert (await backfill_task_runtime(session, _storage(payloads))).updated == 1
    assert task.case_key == "ge-d02"
