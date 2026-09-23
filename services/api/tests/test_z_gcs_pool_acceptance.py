"""Ticket 116 M4 follow-up: the pooled upload path, against the real bucket.

The 480-member publication proved the metadata settle (`13fea29`) and the
presence probe (`0c5fa65`) on the real corpus. It did **not** prove the bounded
upload pool: `c97af1e` landed after that run, Task 7 exercises the download
path, and Task 10's replay short-circuits on the duplicate classification
before `upload()` is reached. So until this file existed, every line of the
pooled path was backed by fixture tests alone.

Re-running 169.5 GB to close that gap would be absurd. What is needed is proof
that the pooled code path reaches a real Google endpoint and comes back with
receipts that agree with the manifest, and that needs about fifty small objects
rather than nine thousand large ones.

**Every payload here is unique.** A duplicate would be settled by the presence
probe without ever reaching the pool, which is the opposite of what this file
is for -- so each task's every file carries its own task index in its bytes,
and the object count is the file count.

Nothing is ever deleted from the bucket. The objects this writes are a few
hundred kilobytes of content-addressed fixture data that will never collide
with anything, and deleting from a CAS bucket is how you break someone else's
publication.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

import pytest
from harbor_dataset_test_support import admin_principal
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from ge_api.db.tables import User
from ge_api.services.bundles import harbor_content_digest
from ge_api.services.harbor_dataset_curate import MANIFEST_NAME, curate_dataset
from ge_api.services.harbor_dataset_import import (
    HarborDatasetImporter,
    ImportLimits,
    LocalManifestReader,
    ManifestLocation,
)
from ge_api.services.harbor_dataset_publish import PostgresDatasetPublisher
from ge_core.adapters.factory import build_object_storage
from ge_core.config import Settings, StorageBackend
from ge_core.ports.identity import Role
from ge_core.ports.storage import ObjectStorage

pytestmark = pytest.mark.gcs

#: What fifty 4-file members actually exercise at the real endpoint is the
#: publisher's standalone-object TaskGroup -- 100 objects under the
#: max_concurrency=16 bound. The per-task layered pool (bound 32) is never
#: saturated here, because upload() walks tasks serially and each member holds
#: only 4 files; a single ~64-file member would be needed to reach it.
MEMBERS = 50

ORG = "gcs-pool-acceptance"

ADMIN_ID = "dev-gcs-pool-admin"


def _database_url() -> str:
    url = os.environ.get("P116_GCS_DATABASE_URL")
    if not url:
        pytest.skip(
            "set P116_GCS_DATABASE_URL to a freshly created database migrated "
            "to head (createdb + `alembic upgrade head`)"
        )
    return url


def _storage() -> ObjectStorage:
    """The configured backend, built the way the application builds it.

    `pytest.fail` rather than `skip` on the wrong backend: a run that quietly
    fell back to local disk would report the pooled GCS path green having
    touched no network at all, which is the single outcome this file exists to
    make impossible.
    """
    settings = Settings()
    if settings.storage.backend is not StorageBackend.GCS:
        pytest.fail(
            "this acceptance publishes to a real bucket. Set "
            "GE_STORAGE__BACKEND=gcs with GE_STORAGE__BUCKET, "
            "GE_STORAGE__PROJECT and GE_STORAGE__SIGNING_SERVICE_ACCOUNT "
            f"(backend is {settings.storage.backend.value})"
        )
    return build_object_storage(settings)


def _write_unique_corpus(root: Path, *, run_tag: str) -> None:
    """A strict Harbor tree whose every byte is unique to this run.

    Unique twice over: per member, so no object in the tree duplicates another
    and the pool has `MEMBERS * files` distinct puts to make; and per run, via
    `run_tag`, so a second execution is a genuinely new publication rather than
    a replay that would short-circuit before the upload phase.

    `run_tag` is in the member *names*, not only in their bytes. Unique bytes
    under a reused name is a `task_identity_conflict` -- the platform refusing
    to let one identity mean two different trees, correctly -- so a second run
    of this file would fail on the first run's rows rather than on anything it
    was written to check.
    """
    tasks_root = root / "tasks"
    tasks_root.mkdir(parents=True)
    names = [f"pool-{run_tag}-{index:03d}" for index in range(MEMBERS)]
    for index, name in enumerate(names):
        task_root = tasks_root / name
        (task_root / "tests").mkdir(parents=True)
        (task_root / "environment").mkdir()
        (task_root / "task.toml").write_bytes(
            (
                'schema_version = "1.4"\n\n'
                "[task]\n"
                f'name = "{ORG}/{name}"\n'
                'version = "1.0.0"\n'
                f'description = "Pool acceptance member {index} of {run_tag}."\n\n'
                "[metadata]\n"
                "criteria_count = 0\n"
                'domain = "fixture"\n\n'
                "[verifier]\n"
                'environment_mode = "separate"\n\n'
                "[environment]\n"
                'docker_image = "fixture-env:1.0.0"\n'
            ).encode()
        )
        (task_root / "instruction.md").write_bytes(
            f"Member {index} of run {run_tag}. Unique so nothing dedups.\n".encode()
        )
        script = task_root / "tests/test.sh"
        script.write_bytes(f"#!/bin/sh\n# member {index} {run_tag}\nexit 0\n".encode())
        script.chmod(0o755)
        (task_root / "environment/world.bin").write_bytes(
            f"world payload {index} {run_tag}\n".encode() * 64
        )

    lines = [
        "[dataset]",
        f'name = "{ORG}/pool"',
        'version = "1.0.0"',
        f'description = "Pooled upload acceptance, run {run_tag}."',
        "",
    ]
    for name in names:
        digest = harbor_content_digest(tasks_root / name)
        lines.extend(
            ["[[tasks]]", f'name = "{ORG}/{name}"', f'digest = "{digest}"', ""]
        )
    (tasks_root / "dataset.toml").write_bytes(("\n".join(lines) + "\n").encode())


async def _committed_admin(url: str) -> None:
    engine = create_async_engine(url)
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            existing = await session.get(User, ADMIN_ID)
            if existing is None:
                session.add(
                    User(user_id=ADMIN_ID, role=Role.ADMIN, display_name="Pool Admin")
                )
                await session.commit()
    finally:
        await engine.dispose()


async def test_the_pooled_upload_publishes_to_the_real_bucket(
    tmp_path: Path,
) -> None:
    """Fifty unique objects, through the pool, to a real Google endpoint.

    The assertions in order of what they rule out: nothing was in the bucket
    beforehand (so the deltas below are this run's), the publication was
    accepted (so every receipt matched what the manifest declared and the
    publisher's own fail-closed presence check passed), the row count is the
    member count, and every object the manifest names is retrievable *from the
    store* afterwards.
    """
    url = _database_url()
    storage = _storage()
    run_tag = f"{int(time.time())}"

    source = tmp_path / "corpus"
    _write_unique_corpus(source, run_tag=run_tag)
    envelope = curate_dataset(source, tmp_path / "envelope")

    assert len(envelope.manifest.tasks) == MEMBERS
    assert envelope.manifest.conversion_failures == []

    digests = [record.digest for record in envelope.manifest.objects]
    assert len(digests) == len(set(digests))
    # Four files per member, each unique, plus one layer manifest and one
    # evidence object per member: nothing here can be settled by the probe.
    assert len(digests) == MEMBERS * 6

    before = {digest: await storage.exists(digest) for digest in digests}
    assert not any(before.values()), (
        "the bucket already holds objects from this run's digests; "
        "re-run to get a fresh run_tag"
    )

    principal = admin_principal(ADMIN_ID)
    await _committed_admin(url)
    engine = create_async_engine(url)
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)

        def scope() -> Any:
            return factory.begin()

        importer = HarborDatasetImporter(
            principal=principal,
            reader=LocalManifestReader(),
            publisher=PostgresDatasetPublisher(
                principal=principal,
                storage=storage,
                session_scope=scope,
                allow_legacy_unclassified=True,
            ),
            limits=ImportLimits(),
        )
        started = time.monotonic()
        report = await importer.import_harbor_dataset(
            ManifestLocation(root=envelope.root), envelope.manifest_digest
        )
        elapsed = time.monotonic() - started
    finally:
        await engine.dispose()

    assert report.status == "accepted", [
        (diagnostic.code, diagnostic.record_identity)
        for diagnostic in report.diagnostics
    ]
    assert report.task_total == MEMBERS
    assert report.diagnostics == ()

    after = {digest: await storage.exists(digest) for digest in digests}
    missing = [digest for digest, present in after.items() if not present]
    assert missing == [], f"{len(missing)} declared objects are not in the store"

    manifest_digest = envelope.manifest_digest
    assert await storage.exists(manifest_digest)

    engine = create_async_engine(url)
    try:
        async with engine.connect() as connection:
            rows = (
                await connection.execute(
                    text(
                        "select count(*) from canonical_dataset_tasks t "
                        "join canonical_dataset_publications p "
                        "on p.dataset_id = t.dataset_id "
                        "where p.manifest_digest = :digest"
                    ),
                    {"digest": manifest_digest},
                )
            ).scalar_one()
    finally:
        await engine.dispose()
    assert rows == MEMBERS

    print(
        f"\npool acceptance: members={MEMBERS} objects={len(digests)} "
        f"manifest={manifest_digest} wall={elapsed:.2f}s "
        f"envelope={(envelope.root / MANIFEST_NAME).stat().st_size}B"
    )
