"""Ticket 116 M2: shared fixtures for canonical dataset publication tests.

Every `ValidatedDatasetImport` here comes out of the real
`HarborDatasetImporter` running against a real on-disk dataset tree. None of
them is hand-assembled, because a hand-built one would let a publisher test
pass against records M1 would never have produced -- which is exactly the
class of bug the preflight exists to catch.

**Why the capturing publisher copies the snapshots.** The importer owns its
snapshot root and removes it in a `finally`, so the paths inside the captured
`ValidatedDatasetImport` are gone by the time the fixture returns. The
publisher therefore relocates each snapshot into a directory the test owns and
rebuilds the container around the *same* record objects. The records -- the
part a test could get wrong -- are still M1's.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import tomllib
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from ge_api.db.tables import (
    Base,
    CanonicalDatasetComponent,
    CanonicalDatasetPrivateComponent,
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    CatalogApp,
    CatalogAppCredential,
    CatalogAppDomain,
    CatalogAppTool,
    Dataset,
    DatasetPrivateApp,
    DatasetPrivateAppCredential,
    DatasetPrivateAppTool,
    DraftRevision,
    ImportAttempt,
    McpIntake,
    RegistryComponent,
    TaskDraft,
    User,
)
from ge_api.db.tables import Task as TaskRow
from ge_api.services.bundles import harbor_content_digest
from ge_api.services.harbor_dataset_curate import (
    MANIFEST_NAME,
    digest_bytes,
    write_manifest,
    write_object,
)
from ge_api.services.harbor_dataset_import import (
    AppRecord,
    HarborDatasetImporter,
    HarborDatasetManifestV1,
    ImportLimits,
    ImportReport,
    LocalManifestReader,
    ManifestLocation,
    ValidatedComponentSnapshot,
    ValidatedDatasetImport,
    ValidatedObjectSnapshot,
    ValidatedTaskSnapshot,
)
from ge_api.services.harbor_dataset_publish import (
    ImportAttemptRecord,
    PostgresDatasetPublisher,
    SessionScope,
    read_import_attempts,
)
from ge_api.services.image_spec import directory_digest
from ge_api.services.ingest import ManifestEntry, dataset_content_hash
from ge_api.services.lock_order import forget_for_harness
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.layer_manifest import (
    LayerEntry,
    encode_layer_manifest,
    tree_entries,
    tree_resources,
)
from ge_core.models.catalog import ComponentKind, McpTransport, SecurityReviewState
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import ObjectStorage, StoredObject

SOURCE_DATASET_ROOT = Path(__file__).parent / "data/harbor-dataset-v1"
COMPONENT_PATH = "components/secret-app"
COMPONENT_SLUG = "secret-app"
COMPONENT_VERSION = "1.0.0"
PRIVATE_SLUG = "private-app"
PRIVATE_VERSION = "2.1.0"
PRIVATE_PATH = f"components/{PRIVATE_SLUG}"


@dataclass(frozen=True, slots=True)
class CanonicalFixture:
    root: Path
    manifest_digest: str


def _read_manifest(root: Path) -> dict[str, Any]:
    return json.loads((root / MANIFEST_NAME).read_bytes())


def write_base_fixture(root: Path) -> CanonicalFixture:
    """The checked-in single-task, no-app dataset, copied somewhere writable."""
    shutil.copytree(SOURCE_DATASET_ROOT, root)
    raw = (root / MANIFEST_NAME).read_bytes()
    return CanonicalFixture(root=root, manifest_digest=digest_bytes(raw))


def write_acceptance_fixture(root: Path) -> CanonicalFixture:
    """The M1 fixture plus one exact reviewed component tree."""
    source = Path(__file__).parent / "data/harbor-dataset-v1"
    shutil.copytree(source, root)
    manifest_path = root / MANIFEST_NAME
    document = json.loads(manifest_path.read_bytes())
    component_root = root / COMPONENT_PATH
    component_root.mkdir(parents=True)
    payload = b"ticket116 reviewed component fixture\n"
    (component_root / "component.txt").write_bytes(payload)
    blob_digest = write_object(root, payload)
    layer_bytes = encode_layer_manifest(
        [
            LayerEntry(
                path="component.txt",
                digest=blob_digest,
                size=len(payload),
                mode=0o644,
            )
        ]
    )
    layer_digest = write_object(root, layer_bytes)
    component_digest = directory_digest(component_root)
    app = {
        "component": {
            "digest": component_digest,
            "kind": "catalog_app",
            "layer_manifest_digest": layer_digest,
            "path": COMPONENT_PATH,
            "resources": {
                "file_count": 1,
                "logical_bytes": len(payload),
                "max_file_bytes": len(payload),
            },
        },
        "definition": {
            "args": ["serve"],
            "command": "secret-app",
            "credentials": [],
            "description": "Ticket 116 reviewed app fixture",
            "image_ref": None,
            "install_lines": ["pip install secret-app==1.0.0"],
            "is_stateful": False,
            "license_expression": "MIT",
            "name": "Secret App",
            "seed_data_digest": None,
            "source_commit": "1" * 40,
            "source_repo_url": "https://example.invalid/secret-app.git",
            "state_dump_command": None,
            "state_dump_path": None,
            "tools": [],
            "transport": "stdio",
            "url": None,
        },
        "identity": COMPONENT_SLUG,
        "slug": COMPONENT_SLUG,
        "version": COMPONENT_VERSION,
    }
    document["apps"] = [app]
    document["tasks"][0]["app_identities"] = [app["identity"]]
    document["objects"].extend(
        [
            {
                "content_type": None,
                "digest": blob_digest,
                "kind": "blob",
                "size_bytes": len(payload),
            },
            {
                "content_type": "application/vnd.ge.layer-manifest+json",
                "digest": layer_digest,
                "kind": "layered_manifest",
                "size_bytes": len(layer_bytes),
            },
        ]
    )
    document["objects"].sort(key=lambda item: item["digest"])
    return CanonicalFixture(root=root, manifest_digest=write_manifest(root, document))


def _private_app_record(root: Path) -> dict[str, Any]:
    """One unknown app whose every field is observed, not synthesized."""
    component_root = root / PRIVATE_PATH
    component_root.mkdir(parents=True)
    payload = b"ticket116 private component fixture\n"
    (component_root / "server.py").write_bytes(payload)
    seed = b"ticket116 private seed world\n"
    seed_digest = write_object(root, seed)
    entries = tree_entries(component_root)
    for entry in entries:
        if entry.digest is not None:
            write_object(root, (component_root / entry.path).read_bytes())
    layer_bytes = encode_layer_manifest(entries)
    layer_digest = write_object(root, layer_bytes)
    return {
        "component": {
            "digest": directory_digest(component_root),
            "kind": "catalog_app",
            "layer_manifest_digest": layer_digest,
            "path": PRIVATE_PATH,
            "resources": tree_resources(entries),
        },
        "definition": {
            "args": ["--serve"],
            "command": "private-app",
            "credentials": [
                {
                    "description": "Upstream API key",
                    "env_var": "PRIVATE_APP_API_KEY",
                    "required": True,
                    "third_party_api": True,
                },
                {
                    "description": "Optional debug endpoint",
                    "env_var": "PRIVATE_APP_DEBUG_URL",
                    "required": False,
                    "third_party_api": False,
                },
            ],
            "description": "Ticket 116 unknown app fixture",
            "image_ref": "example.invalid/private-app@sha256:" + "2" * 64,
            "install_lines": ["uv sync --all-extras"],
            "is_stateful": True,
            "license_expression": "Apache-2.0",
            "name": "Private App",
            "seed_data_digest": seed_digest,
            "source_commit": "3" * 40,
            "source_repo_url": "https://example.invalid/private-app.git",
            "state_dump_command": "private-app dump",
            "state_dump_path": "/tmp/private-app.tar.gz",
            "tools": [
                {
                    "description": "Delete one record",
                    "is_destructive": True,
                    "name": "delete_record",
                },
                {
                    "description": "Read one record",
                    "is_destructive": False,
                    "name": "read_record",
                },
            ],
            "transport": "stdio",
            "url": None,
        },
        "identity": PRIVATE_SLUG,
        "slug": PRIVATE_SLUG,
        "version": PRIVATE_VERSION,
    }


def write_private_app_fixture(root: Path) -> CanonicalFixture:
    """The reviewed-app fixture plus one unknown-but-complete app.

    Two apps rather than one on purpose: the reviewed and private branches
    have to be exercised by a single publication, because the thing worth
    proving is that one dataset can depend on both at once and that the two
    bindings land in different tables.
    """
    write_acceptance_fixture(root)
    document = _read_manifest(root)
    private = _private_app_record(root)
    document["apps"] = sorted(
        [*document["apps"], private], key=lambda item: item["identity"]
    )
    document["tasks"][0]["app_identities"] = sorted(
        item["identity"] for item in document["apps"]
    )
    seen = {item["digest"] for item in document["objects"]}
    for path in sorted((root / "objects/sha256").rglob("*")):
        if not path.is_file() or digest_bytes(path.read_bytes()) in seen:
            continue
        payload = path.read_bytes()
        digest = digest_bytes(payload)
        seen.add(digest)
        document["objects"].append(
            {
                "content_type": (
                    "application/vnd.ge.layer-manifest+json"
                    if digest == private["component"]["layer_manifest_digest"]
                    else None
                ),
                "digest": digest,
                "kind": (
                    "layered_manifest"
                    if digest == private["component"]["layer_manifest_digest"]
                    else "blob"
                ),
                "size_bytes": len(payload),
            }
        )
    document["objects"].sort(key=lambda item: item["digest"])
    return CanonicalFixture(root=root, manifest_digest=write_manifest(root, document))


def write_two_task_fixture(root: Path) -> CanonicalFixture:
    """The M1 fixture with a second, genuinely distinct task bundle.

    The copy differs only in `[task] name`, which is enough to make every
    derived identity -- Harbor digest, layer manifest, and the `task.toml`
    blob -- differ too, so ordinal 1 is a real member rather than the same
    bytes counted twice.
    """
    return write_n_task_fixture(root, 2)


def write_n_task_fixture(
    root: Path,
    count: int,
    edit: Callable[[int, bytes], bytes] | None = None,
    source_revision: str | None = None,
) -> CanonicalFixture:
    """The M1 fixture with `count` members, copies named `minimal-no-app-2` onward,
    at *source_revision*; *edit* rewrites each `task.toml` by ordinal."""
    write_base_fixture(root)
    document = _read_manifest(root)
    if source_revision is not None:
        document["dataset"]["source_revision"]["value"] = source_revision
    original = document["tasks"][0]
    source_dir = root / original["bundle_path"]
    members = [original]
    pristine = (source_dir / "task.toml").read_bytes()
    first = 1 if edit is not None else 2
    for number in range(first, count + 1):
        name = "minimal-no-app" if number == 1 else f"minimal-no-app-{number}"
        target_dir = root / f"tasks/{name}"
        if number > 1:
            shutil.copytree(source_dir, target_dir)
        task_toml = target_dir / "task.toml"
        renamed = pristine.replace(
            b'name = "fixture/minimal-no-app"', f'name = "fixture/{name}"'.encode()
        )
        if edit is not None:
            renamed = edit(number - 1, renamed)
        task_toml.write_bytes(renamed)
        renamed_digest = write_object(root, renamed)
        entries = tree_entries(target_dir)
        layer_bytes = encode_layer_manifest(entries)
        layer_digest = write_object(root, layer_bytes)
        member = dict(original)
        if number == 1:
            members.remove(original)
        member["ordinal"] = number - 1
        member["source_task_id"] = name
        member["harbor_name"] = tomllib.loads(renamed.decode())["task"]["name"]
        member["bundle_path"] = f"tasks/{name}"
        member["bundle_digest"] = harbor_content_digest(target_dir)
        member["bundle_manifest_digest"] = layer_digest
        member["resources"] = tree_resources(entries)
        members.append(member)
        document["objects"].append(
            {
                "content_type": "application/vnd.ge.layer-manifest+json",
                "digest": layer_digest,
                "kind": "layered_manifest",
                "size_bytes": len(layer_bytes),
            }
        )
        document["objects"].append(
            {
                "content_type": None,
                "digest": renamed_digest,
                "kind": "blob",
                "size_bytes": len(renamed),
            }
        )
    document["tasks"] = members
    document["objects"].sort(key=lambda item: item["digest"])
    return CanonicalFixture(root=root, manifest_digest=write_manifest(root, document))


def write_redescribed_fixture(root: Path, description: str) -> CanonicalFixture:
    """The base fixture with one field no identity reads changed.

    New manifest bytes, so a new manifest digest, over the exact same
    `(name, version, source_revision_kind, source_revision_value)`. That is
    the only way to build the collision the canonical identity check exists
    for: the same dataset claimed twice by two different conversions.
    """
    write_base_fixture(root)
    document = _read_manifest(root)
    document["dataset"]["description"] = description
    return CanonicalFixture(root=root, manifest_digest=write_manifest(root, document))


def write_unique_fixture(
    root: Path,
    suffix: str,
    *,
    description: str | None = None,
    base: Callable[[Path], CanonicalFixture] = write_base_fixture,
) -> CanonicalFixture:
    """The base fixture rewritten to a dataset and task identity nobody owns.

    Concurrency tests commit their rows and never delete them, so every run
    needs identities no earlier run took. Renaming is not a string edit on the
    manifest alone: `_validate_task_snapshot` re-derives the Harbor digest, the
    layer manifest, and the topology from the bytes on disk and compares them
    to what the manifest declares, so the bundle's own `task.toml` has to move
    too and every digest it feeds has to be recomputed.

    `description` changes the manifest bytes -- and so the manifest digest --
    while leaving all four parts of the canonical identity alone, which is
    exactly the shape of an identity conflict.

    `base` is the fixture writer this renames, defaulting to the plain
    single-task tree. Only the dataset name and the first task's identity are
    touched below, so passing `write_private_app_fixture` here renames the
    same dataset the two-app fixture builds without disturbing either app's
    own component tree -- that is how `write_renamed_private_app_fixture`
    gets a second, independent home for the private slug.
    """
    base(root)
    document = _read_manifest(root)
    task = document["tasks"][0]
    target_dir = root / f"tasks/minimal-no-app-{suffix}"
    (root / task["bundle_path"]).rename(target_dir)
    task_toml = target_dir / "task.toml"
    renamed = task_toml.read_bytes().replace(
        b'name = "fixture/minimal-no-app"',
        f'name = "fixture/minimal-no-app-{suffix}"'.encode(),
    )
    task_toml.write_bytes(renamed)
    renamed_digest = write_object(root, renamed)
    entries = tree_entries(target_dir)
    layer_bytes = encode_layer_manifest(entries)
    layer_digest = write_object(root, layer_bytes)
    task["source_task_id"] = f"minimal-no-app-{suffix}"
    task["harbor_name"] = f"fixture/minimal-no-app-{suffix}"
    task["bundle_path"] = f"tasks/minimal-no-app-{suffix}"
    task["bundle_digest"] = harbor_content_digest(target_dir)
    task["bundle_manifest_digest"] = layer_digest
    task["resources"] = tree_resources(entries)
    document["dataset"]["name"] = f"fixture/ticket116-{suffix}"
    if description is not None:
        document["dataset"]["description"] = description
    # The superseded task.toml blob and layer manifest stay declared and stay
    # on disk: M1 reads and verifies every declared object, and an entry it
    # could not find would be a fixture bug wearing a publisher bug's clothes.
    document["objects"].extend(
        [
            {
                "content_type": None,
                "digest": renamed_digest,
                "kind": "blob",
                "size_bytes": len(renamed),
            },
            {
                "content_type": "application/vnd.ge.layer-manifest+json",
                "digest": layer_digest,
                "kind": "layered_manifest",
                "size_bytes": len(layer_bytes),
            },
        ]
    )
    document["objects"].sort(key=lambda item: item["digest"])
    return CanonicalFixture(root=root, manifest_digest=write_manifest(root, document))


def write_renamed_private_app_fixture(root: Path, suffix: str) -> CanonicalFixture:
    """`write_private_app_fixture` over a dataset identity nobody owns.

    116-D5's coexistence claim needs two *independent* publications that each
    carry the private slug -- not the same publication read twice -- so this
    is `write_unique_fixture`'s rename machinery run over the two-app fixture
    instead of the plain one. Both apps stay in the manifest; only the
    dataset name and the task's own bundle identity move, which is enough for
    the publisher to see a second, unrelated dataset that happens to declare
    the same unknown app.
    """
    return write_unique_fixture(root, suffix, base=write_private_app_fixture)


def admin_principal(user_id: str = "dev-admin") -> Principal:
    return Principal(user_id=user_id, role=Role.ADMIN, display_name="Dev Admin")


def valid_storage() -> ObjectStorage:
    """A real local CAS in a throwaway directory that cleans itself up."""
    root = Path(tempfile.mkdtemp(prefix="ge-p116-cas-"))
    storage = LocalFileStorage(root / "blobs")
    weakref.finalize(storage, shutil.rmtree, root, True)
    return storage


class RecordingStorage:
    """Delegating `ObjectStorage` that records every write it is asked to do.

    Only the writes: a test that asserts "nothing was uploaded" is asserting
    about bytes entering CAS, and a read would be a false positive.
    """

    def __init__(self, inner: ObjectStorage) -> None:
        self._inner = inner
        self.calls: list[str] = []

    @property
    def upload_concurrency(self) -> int:
        """The inner store's bound."""
        return self._inner.upload_concurrency

    async def put_bytes(
        self, data: bytes, *, content_type: str | None = None
    ) -> StoredObject:
        self.calls.append("put_bytes")
        return await self._inner.put_bytes(data, content_type=content_type)

    async def put_file(
        self,
        source: Path,
        *,
        expected_digest: str,
        content_type: str | None = None,
    ) -> StoredObject:
        self.calls.append("put_file")
        return await self._inner.put_file(
            source, expected_digest=expected_digest, content_type=content_type
        )

    async def put_dir(self, source: Path) -> StoredObject:
        self.calls.append("put_dir")
        return await self._inner.put_dir(source)

    async def put_dir_layered(self, source: Path) -> StoredObject:
        self.calls.append("put_dir_layered")
        return await self._inner.put_dir_layered(source)

    async def materialise_dir(self, digest: str, target: Path) -> None:
        await self._inner.materialise_dir(digest, target)

    async def get_bytes(self, digest: str) -> bytes:
        return await self._inner.get_bytes(digest)

    async def extract_dir(self, digest: str, target: Path) -> None:
        await self._inner.extract_dir(digest, target)

    async def exists(self, digest: str) -> bool:
        return await self._inner.exists(digest)

    def iter_digests(self, prefix: str = "") -> AsyncIterator[str]:
        return self._inner.iter_digests(prefix)

    async def url_for(self, digest: str, *, expires_seconds: int = 900) -> str:
        return await self._inner.url_for(digest, expires_seconds=expires_seconds)


def _falsified(receipt: StoredObject) -> StoredObject:
    """The same receipt reporting a digest and a size nothing ever stored."""
    return receipt.model_copy(
        update={
            "digest": digest_bytes(b"a receipt for bytes that were never written"),
            "size_bytes": receipt.size_bytes + 1,
        }
    )


class WrongReceiptStorage(RecordingStorage):
    """Real CAS that lies in exactly one receipt.

    The bytes still land; only the receipt the publisher reads back is
    falsified. That is the failure a receipt check exists to catch, and it is
    the one an adapter cannot catch for us -- a storage that simply refused the
    write would be exercising `LocalFileStorage`'s own verification rather than
    the publisher's.

    `put_dir_layered` carries both task bundles and component trees, so the two
    are told apart by where `relocate_snapshots` put the snapshot: task trees
    live under `tasks/<index>/`, component trees under `components/<index>/`.
    """

    #: The `relocate_snapshots` layout, so an unexpected one raises a KeyError
    #: here rather than quietly labelling a task tree a component.
    _ROLES = {"tasks": "task", "components": "component"}

    def __init__(self, receipt_kind: str) -> None:
        super().__init__(valid_storage())
        self._receipt_kind = receipt_kind

    async def put_bytes(
        self, data: bytes, *, content_type: str | None = None
    ) -> StoredObject:
        receipt = await super().put_bytes(data, content_type=content_type)
        return _falsified(receipt) if self._receipt_kind == "manifest" else receipt

    async def put_dir_layered(self, source: Path) -> StoredObject:
        receipt = await super().put_dir_layered(source)
        role = self._ROLES[source.parent.parent.name]
        return _falsified(receipt) if self._receipt_kind == role else receipt

    async def put_file(
        self,
        source: Path,
        *,
        expected_digest: str,
        content_type: str | None = None,
    ) -> StoredObject:
        receipt = await super().put_file(
            source, expected_digest=expected_digest, content_type=content_type
        )
        return _falsified(receipt) if self._receipt_kind == "object" else receipt


class ForgetfulStorage(RecordingStorage):
    """Real CAS that reports one declared digest missing after the upload.

    Stands in for the case the presence check exists for: a manifest naming an
    object no snapshot covered, so nothing ever put it in CAS. Faked by lying
    about `exists` rather than by mutating the fixture manifest, because a
    manifest with an uncovered object is refused by M1 long before the
    publisher sees it -- and the publisher's own fail-closed step is what is
    under test.
    """

    def __init__(self, absent_digest: str) -> None:
        super().__init__(valid_storage())
        self._absent_digest = absent_digest

    async def exists(self, digest: str) -> bool:
        if digest == self._absent_digest:
            return False
        return await super().exists(digest)


class FailingStorage(RecordingStorage):
    """Real CAS that raises the adapter's own error on the Nth write.

    `fail_on_call` is 1-based over writes in the order the publisher issues
    them, so a test can place the failure *after* some bytes are already in CAS
    rather than only before the first one -- which is the case that would
    expose a publisher writing rows as it goes.
    """

    def __init__(self, *, fail_on_call: int, error: OSError | None = None) -> None:
        super().__init__(valid_storage())
        self._fail_on_call = fail_on_call
        self._error = error or OSError("injected storage failure")
        self._writes = 0

    def _next_write(self) -> None:
        self._writes += 1
        if self._writes == self._fail_on_call:
            raise self._error

    async def put_bytes(
        self, data: bytes, *, content_type: str | None = None
    ) -> StoredObject:
        self._next_write()
        return await super().put_bytes(data, content_type=content_type)

    async def put_file(
        self,
        source: Path,
        *,
        expected_digest: str,
        content_type: str | None = None,
    ) -> StoredObject:
        self._next_write()
        return await super().put_file(
            source, expected_digest=expected_digest, content_type=content_type
        )

    async def put_dir(self, source: Path) -> StoredObject:
        self._next_write()
        return await super().put_dir(source)

    async def put_dir_layered(self, source: Path) -> StoredObject:
        self._next_write()
        return await super().put_dir_layered(source)


class BlockingVerifiedStorage(RecordingStorage):
    """Real CAS that parks on the Nth write until it is released.

    The gate is taken *before* the inner write, so a caller cancelled while
    parked never started that write at all -- which is what makes the
    "only verified CAS survives" assertion about the publisher's ordering
    rather than about how far through a file copy the interpreter happened to
    be.

    Every receipt handed back is checked against the store immediately:
    `unverified_objects` is the set of digests the store issued a receipt for
    and then could not produce. It is empty for a store behaving correctly,
    which is the point -- a cancelled upload must leave CAS holding only bytes
    that are retrievable at the address it reported.
    """

    def __init__(self, *, block_on_call: int) -> None:
        super().__init__(valid_storage())
        self._block_on_call = block_on_call
        self._writes = 0
        self.blocked = asyncio.Event()
        self.release = asyncio.Event()
        self.unverified_objects: set[str] = set()

    async def _gate(self) -> None:
        self._writes += 1
        if self._writes == self._block_on_call:
            self.blocked.set()
            await self.release.wait()

    async def _verify(self, receipt: StoredObject) -> StoredObject:
        if not await self._inner.exists(receipt.digest):
            self.unverified_objects.add(receipt.digest)
        return receipt

    async def put_bytes(
        self, data: bytes, *, content_type: str | None = None
    ) -> StoredObject:
        await self._gate()
        return await self._verify(
            await super().put_bytes(data, content_type=content_type)
        )

    async def put_file(
        self,
        source: Path,
        *,
        expected_digest: str,
        content_type: str | None = None,
    ) -> StoredObject:
        await self._gate()
        return await self._verify(
            await super().put_file(
                source, expected_digest=expected_digest, content_type=content_type
            )
        )

    async def put_dir(self, source: Path) -> StoredObject:
        await self._gate()
        return await self._verify(await super().put_dir(source))

    async def put_dir_layered(self, source: Path) -> StoredObject:
        await self._gate()
        return await self._verify(await super().put_dir_layered(source))


def session_scope_for(session: AsyncSession) -> SessionScope:
    """A `SessionScope` over the suite's rolled-back test session.

    A savepoint rather than a bare yield, because the publisher's atomicity
    claim is about a boundary: production's `db.session.session_scope` commits
    on success and rolls back on error, and a scope that did neither would let
    a rollback test pass while every partial row it was meant to prove absent
    was still sitting in the session. `begin_nested` gives exactly those two
    edges inside the outer transaction the suite rolls back, so no commit here
    ever escapes the test.

    `_publish_locked` forces `SET CONSTRAINTS ALL IMMEDIATE` before it returns
    and production never has to undo that -- a real `session_scope` commits,
    which ends the transaction outright and resets deferral for the next one.
    A `RELEASE SAVEPOINT` does not: constraint deferral is transaction-scoped
    in Postgres, not savepoint-scoped, so it would otherwise leak forward into
    whatever this same session does next. A test that publishes twice on one
    session -- proving a second, independent publication reaches the same
    trigger the first one did -- would see its second call's own deferred
    checks fire mid-insert instead of at commit. Resetting here is what makes
    one savepoint actually behave like one transaction.
    """

    @asynccontextmanager
    async def scope() -> AsyncIterator[AsyncSession]:
        async with session.begin_nested():
            yield session
        await session.execute(sa.text("SET CONSTRAINTS ALL DEFERRED"))
        # Review (keep lock-order checks across publishes) does not hold: production
        # commits each publish in its own transaction, so no stage carries over; a real
        # commit drops the lock-stage records, and the next publish begins with none.
        forget_for_harness(session)

    return scope


def failing_session_scope(session: AsyncSession, *, fail_on_scope: int) -> SessionScope:
    """`session_scope_for` with the Nth transaction failing at its very end.

    The failure is raised after the caller's block has finished and before the
    savepoint is released, which is the one moment a receipt written *inside*
    the publication transaction can be told apart from one written beside it:
    a row added to this transaction disappears with the publication, a row
    committed in a transaction of its own does not.

    `fail_on_scope` counts scopes in the order the publisher opens them, so 2
    is the publication transaction -- the preflight is 1.
    """
    inner = session_scope_for(session)
    entered = 0

    @asynccontextmanager
    async def scope() -> AsyncIterator[AsyncSession]:
        nonlocal entered
        entered += 1
        failing = entered == fail_on_scope
        async with inner() as active:
            yield active
            if failing:
                raise sa.exc.SQLAlchemyError("injected transaction failure")

    return scope


#: What a test names when it wants a publisher over one specific storage.
PublisherFactory = Callable[[ObjectStorage], PostgresDatasetPublisher]


def publisher_for_session(
    session: AsyncSession,
    admin_user_id: str,
    *,
    storage: ObjectStorage | None = None,
) -> PostgresDatasetPublisher:
    return PostgresDatasetPublisher(
        principal=admin_principal(admin_user_id),
        storage=storage if storage is not None else valid_storage(),
        session_scope=session_scope_for(session),
        allow_legacy_unclassified=True,
    )


def _copy_tree(source: Path, destination: Path) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, destination)
    return destination


def _copy_file(source: Path, destination: Path) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)
    return destination


def relocate_snapshots(
    validated: ValidatedDatasetImport, destination: Path
) -> ValidatedDatasetImport:
    """Move M1's snapshots somewhere the importer's cleanup will not reach."""
    return ValidatedDatasetImport(
        manifest=validated.manifest,
        manifest_bytes=validated.manifest_bytes,
        manifest_digest=validated.manifest_digest,
        tasks=tuple(
            ValidatedTaskSnapshot(
                record=item.record,
                snapshot=_copy_tree(
                    item.snapshot,
                    destination / "tasks" / str(index) / item.snapshot.name,
                ),
            )
            for index, item in enumerate(validated.tasks)
        ),
        components=tuple(
            ValidatedComponentSnapshot(
                record=item.record,
                snapshot=_copy_tree(
                    item.snapshot,
                    destination / "components" / str(index) / item.snapshot.name,
                ),
            )
            for index, item in enumerate(validated.components)
        ),
        objects=tuple(
            ValidatedObjectSnapshot(
                record=item.record,
                snapshot=_copy_file(
                    item.snapshot,
                    destination / "objects" / str(index) / item.snapshot.name,
                ),
            )
            for index, item in enumerate(validated.objects)
        ),
    )


class CapturingPublisher:
    """Keeps the `ValidatedDatasetImport` M1 built and writes nothing."""

    def __init__(self, destination: Path) -> None:
        self._destination = destination
        self.captured: ValidatedDatasetImport | None = None

    async def publish(self, validated: ValidatedDatasetImport) -> ImportReport:
        self.captured = relocate_snapshots(validated, self._destination)
        return ImportReport(
            "accepted",
            validated.manifest_digest,
            validated.manifest.format_version,
            (
                validated.manifest.dataset.name,
                validated.manifest.dataset.version,
                validated.manifest.dataset.source_revision.kind,
                validated.manifest.dataset.source_revision.value,
            ),
            len(validated.tasks),
            len(validated.components),
            (),
        )


async def validated_import(
    fixture: CanonicalFixture, keep: Path
) -> ValidatedDatasetImport:
    """Run the real importer over `fixture` and keep what it validated."""
    publisher = CapturingPublisher(keep)
    importer = HarborDatasetImporter(
        principal=admin_principal(),
        reader=LocalManifestReader(),
        publisher=publisher,
        limits=ImportLimits(),
    )
    report = await importer.import_harbor_dataset(
        ManifestLocation(root=fixture.root), fixture.manifest_digest
    )
    if report.status != "accepted" or publisher.captured is None:
        raise AssertionError(
            f"fixture did not validate: {report.status} "
            f"{[item.code for item in report.diagnostics]}"
        )
    return publisher.captured


#: What each `degrade_private_app` case does to the unknown app's definition.
#: Both are gaps M1 has no opinion about -- it never asks whether a stateful
#: app names seed bytes, nor whether the digest it names is one the manifest
#: declares -- so both survive validation and reach the publisher intact.
_PRIVATE_APP_DEGRADATIONS: dict[str, dict[str, Any]] = {
    "stateful_without_seed": {"seed_data_digest": None},
    "seed_digest_not_declared": {
        "seed_data_digest": digest_bytes(b"seed bytes this dataset never carried")
    },
}


def revise_private_app(
    validated: ValidatedDatasetImport, **update: Any
) -> ValidatedDatasetImport:
    """Rebuild one import with the unknown app's definition field-swapped.

    Only `components` is rebuilt. The manifest bytes, their digest, and the
    `HarborDatasetManifestV1` parsed from them are the ones M1 produced and
    stay untouched, because every question this reaches is a publisher-level
    one: editing the manifest would turn it into an M1 parse failure and the
    test would stop being about the publisher at all. `_classify_locked` reads
    the app definitions from `components` and the declared digests from
    `manifest.objects`, so the swap lands exactly where the gate reads.
    """
    return replace(
        validated,
        components=tuple(
            item
            if item.record.slug != PRIVATE_SLUG
            else replace(
                item,
                record=item.record.model_copy(
                    update={
                        "definition": item.record.definition.model_copy(update=update)
                    }
                ),
            )
            for item in validated.components
        ),
    )


def degrade_private_app(
    validated: ValidatedDatasetImport, case: str
) -> ValidatedDatasetImport:
    """One named gap, applied to the unknown app's definition."""
    return revise_private_app(validated, **_PRIVATE_APP_DEGRADATIONS[case])


# -- pytest fixtures ---------------------------------------------------------


@pytest.fixture
def canonical_fixture(tmp_path: Path) -> CanonicalFixture:
    return write_base_fixture(tmp_path / "dataset")


@pytest.fixture
def canonical_app_fixture(tmp_path: Path) -> CanonicalFixture:
    return write_acceptance_fixture(tmp_path / "dataset-app")


@pytest.fixture
def canonical_two_task_fixture(tmp_path: Path) -> CanonicalFixture:
    return write_two_task_fixture(tmp_path / "dataset-two-task")


@pytest.fixture
async def canonical_import(
    canonical_fixture: CanonicalFixture, tmp_path: Path
) -> ValidatedDatasetImport:
    return await validated_import(canonical_fixture, tmp_path / "keep-base")


@pytest.fixture
async def canonical_app_import(
    canonical_app_fixture: CanonicalFixture, tmp_path: Path
) -> ValidatedDatasetImport:
    return await validated_import(canonical_app_fixture, tmp_path / "keep-app")


@pytest.fixture
def canonical_private_app_fixture(tmp_path: Path) -> CanonicalFixture:
    return write_private_app_fixture(tmp_path / "dataset-private")


@pytest.fixture
async def canonical_private_app_import(
    canonical_private_app_fixture: CanonicalFixture, tmp_path: Path
) -> ValidatedDatasetImport:
    return await validated_import(
        canonical_private_app_fixture, tmp_path / "keep-private"
    )


@pytest.fixture
def renamed_private_app_fixture(tmp_path: Path) -> CanonicalFixture:
    """The two-app fixture again, over a dataset identity nobody owns.

    A fixed suffix is fine here, unlike the concurrency suite's uuid4
    suffixes: this fixture's whole point is a *second* home for the private
    slug within one test's transaction, which the outer rollback clears
    before any other test could collide with the name.
    """
    return write_renamed_private_app_fixture(
        tmp_path / "dataset-private-renamed", "renamed"
    )


@pytest.fixture
async def renamed_private_app_import(
    renamed_private_app_fixture: CanonicalFixture, tmp_path: Path
) -> ValidatedDatasetImport:
    return await validated_import(
        renamed_private_app_fixture, tmp_path / "keep-private-renamed"
    )


@pytest.fixture
async def canonical_two_task_import(
    canonical_two_task_fixture: CanonicalFixture, tmp_path: Path
) -> ValidatedDatasetImport:
    return await validated_import(canonical_two_task_fixture, tmp_path / "keep-two")


# -- relational seeding ------------------------------------------------------


async def canonical_publication_count(session: AsyncSession) -> int:
    return (
        await session.scalar(
            sa.select(sa.func.count()).select_from(CanonicalDatasetPublication)
        )
    ) or 0


async def private_app_count(session: AsyncSession, *, slug: str | None = None) -> int:
    """Every private app row, whoever wrote it.

    Unfiltered by default for the same reason `imported_task_count` is: a
    refusal assertion scoped to the identity under test would pass against a
    publisher that registered the app under some other identity. `slug`
    narrows to one app slug across every dataset instead -- what the
    coexistence proof needs, since a whole-table census can't tell "two
    datasets each hold one" from "one dataset holds two".
    """
    statement = sa.select(sa.func.count()).select_from(DatasetPrivateApp)
    if slug is not None:
        statement = statement.where(DatasetPrivateApp.app_slug == slug)
    return (await session.scalar(statement)) or 0


async def imported_task_count(session: AsyncSession) -> int:
    """Every indexed task row, whoever wrote it.

    Deliberately unfiltered: a rollback assertion that counted only rows
    matching the import's own names would pass against a publisher that
    indexed the right tasks under the wrong identity.
    """
    return (await session.scalar(sa.select(sa.func.count()).select_from(TaskRow))) or 0


async def _rows(session: AsyncSession, statement: sa.Select[Any]) -> tuple[Any, ...]:
    return tuple(tuple(row) for row in (await session.execute(statement)).all())


async def snapshot_publication_rows(
    session: AsyncSession, identity: tuple[str, str, str, str] | None
) -> dict[str, tuple[Any, ...]]:
    """Every row one canonical identity owns, values and timestamps included.

    Read through Core selects over the mapped tables rather than through the
    ORM, so server-defaulted columns -- `created_at` above all -- are part of
    what is compared. A replay that deleted and rewrote the same logical rows
    would compare equal on the ORM attributes a test thought to name, and
    unequal here, which is the difference the no-op claim is actually about.
    """
    assert identity is not None
    name, version, revision_kind, revision_value = identity
    publications = sa.select(CanonicalDatasetPublication.__table__).where(
        CanonicalDatasetPublication.name == name,
        CanonicalDatasetPublication.version == version,
        CanonicalDatasetPublication.source_revision_kind == revision_kind,
        CanonicalDatasetPublication.source_revision_value == revision_value,
    )
    dataset_ids = publications.with_only_columns(
        CanonicalDatasetPublication.dataset_id
    ).scalar_subquery()
    members = sa.select(CanonicalDatasetTask.__table__).where(
        CanonicalDatasetTask.dataset_id.in_(dataset_ids)
    )
    return {
        "datasets": await _rows(
            session,
            sa.select(Dataset.__table__)
            .where(Dataset.dataset_id.in_(dataset_ids))
            .order_by(Dataset.dataset_id),
        ),
        "publications": await _rows(
            session, publications.order_by(CanonicalDatasetPublication.dataset_id)
        ),
        "members": await _rows(session, members.order_by(CanonicalDatasetTask.ordinal)),
        "components": await _rows(
            session,
            sa.select(CanonicalDatasetComponent.__table__)
            .where(CanonicalDatasetComponent.dataset_id.in_(dataset_ids))
            .order_by(CanonicalDatasetComponent.app_identity),
        ),
        "tasks": await _rows(
            session,
            sa.select(TaskRow.__table__)
            .where(
                TaskRow.task_id.in_(
                    members.with_only_columns(
                        CanonicalDatasetTask.task_id
                    ).scalar_subquery()
                )
            )
            .order_by(TaskRow.task_id),
        ),
    }


#: Every M3 table one publication owns, in the order a reader walks them:
#: the app, its two child surfaces, then the binding that ties it to the
#: publication. Named once so `snapshot_private_rows` and the row census in
#: `test_harbor_dataset_import` cannot drift into covering different sets --
#: a table missing from either is a table a rollback claim never checked.
#:
#: **The rule this list spells out**, pinned against `Base.metadata` by
#: `test_the_row_census_is_derived_from_the_schema`: a table is part of the
#: private aggregate when it *is* `dataset_private_apps` or carries a foreign
#: key into it. That is what makes the set closed -- the two child surfaces
#: reach the publication only through the app, and the private component
#: binding carries keys into both -- and it is why a hand-written tuple is
#: safe to read from: the schema decides, the test enforces, and a future
#: private table added without touching this line fails that test rather
#: than silently dropping out of every rollback proof.
PRIVATE_AGGREGATE_TABLES: tuple[type[Base], ...] = (
    DatasetPrivateApp,
    DatasetPrivateAppTool,
    DatasetPrivateAppCredential,
    CanonicalDatasetPrivateComponent,
)


async def snapshot_private_rows(
    session: AsyncSession, identity: tuple[str, str, str, str] | None
) -> dict[str, tuple[Any, ...]]:
    """Every private-aggregate row one canonical identity owns, values included.

    `snapshot_publication_rows` for the M3 half, and read the same way: Core
    selects over the mapped tables rather than the ORM, so `created_at` and
    every server default are part of what a replay is compared against. A
    publisher that deleted and rewrote the same logical private app would
    compare equal on the attributes a test thought to name and unequal here.

    Deliberately *not* including `import_attempts`. That table is an
    append-only log and a replay is required to append a `duplicate` row to
    it, so folding it in here would make "the replay changed nothing" a claim
    that contradicts the receipt contract task 6 owns.
    """
    dataset_id = await dataset_id_for(session, identity)
    return {
        table.__tablename__: await _rows(
            session,
            sa.select(table.__table__)
            .where(table.__table__.c.dataset_id == dataset_id)
            .order_by(*table.__table__.primary_key),
        )
        for table in PRIVATE_AGGREGATE_TABLES
    }


@dataclass(frozen=True, slots=True)
class CanonicalProjection:
    """Everything one published dataset left behind, read back from Postgres.

    `manifest` is decoded from the bytes CAS holds at the publication's
    recorded `manifest_digest` -- not from the fixture on disk -- so a test
    comparing rows against it is comparing them against what was actually
    published rather than against the input it started from.
    """

    dataset: Dataset
    publication: CanonicalDatasetPublication
    tasks: tuple[CanonicalDatasetTask, ...]
    components: tuple[CanonicalDatasetComponent, ...]
    manifest: HarborDatasetManifestV1


async def dataset_id_for(
    session: AsyncSession, identity: tuple[str, str, str, str] | None
) -> UUID:
    """The `dataset_id` one canonical identity resolves to.

    The same lookup `read_canonical_projection` opens with, split out on its
    own: a Task 5 proof that only needs a real publication's primary key --
    to write a second row against it, or to bind another identity inside it
    -- has no use for the projection built around it.
    """
    assert identity is not None
    name, version, revision_kind, revision_value = identity
    dataset_id = await session.scalar(
        sa.select(CanonicalDatasetPublication.dataset_id).where(
            CanonicalDatasetPublication.name == name,
            CanonicalDatasetPublication.version == version,
            CanonicalDatasetPublication.source_revision_kind == revision_kind,
            CanonicalDatasetPublication.source_revision_value == revision_value,
        )
    )
    if dataset_id is None:
        raise AssertionError(f"no canonical publication for {identity}")
    return dataset_id


async def read_canonical_projection(
    session: AsyncSession,
    identity: tuple[str, str, str, str] | None,
    storage: ObjectStorage,
) -> CanonicalProjection:
    assert identity is not None
    name, version, revision_kind, revision_value = identity
    publication = await session.scalar(
        sa.select(CanonicalDatasetPublication).where(
            CanonicalDatasetPublication.name == name,
            CanonicalDatasetPublication.version == version,
            CanonicalDatasetPublication.source_revision_kind == revision_kind,
            CanonicalDatasetPublication.source_revision_value == revision_value,
        )
    )
    if publication is None:
        raise AssertionError(f"no canonical publication for {identity}")
    dataset = await session.get(Dataset, publication.dataset_id)
    assert dataset is not None
    tasks = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == publication.dataset_id)
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    components = list(
        await session.scalars(
            sa.select(CanonicalDatasetComponent)
            .where(CanonicalDatasetComponent.dataset_id == publication.dataset_id)
            .order_by(CanonicalDatasetComponent.app_identity)
        )
    )
    raw = await storage.get_bytes(publication.manifest_digest)
    return CanonicalProjection(
        dataset=dataset,
        publication=publication,
        tasks=tuple(tasks),
        components=tuple(components),
        manifest=HarborDatasetManifestV1.model_validate_json(raw),
    )


@dataclass(frozen=True, slots=True)
class PrivateProjection:
    """The private aggregate one published dataset left behind.

    Rows rather than ORM instances, and read through Core selects over the
    mapped tables the way `snapshot_publication_rows` is, so every column the
    publication wrote -- server defaults and `created_at` included -- is part
    of what a test compares against. Reading the same rows through the ORM
    would silently narrow the comparison to the attributes the test thought
    to name.
    """

    apps: tuple[Any, ...]
    tools: tuple[Any, ...]
    credentials: tuple[Any, ...]
    components: tuple[Any, ...]


async def read_private_projection(
    session: AsyncSession, dataset_id: UUID
) -> PrivateProjection:
    apps = (
        await session.execute(
            sa.select(DatasetPrivateApp.__table__)
            .where(DatasetPrivateApp.dataset_id == dataset_id)
            .order_by(DatasetPrivateApp.app_identity)
        )
    ).all()
    if not apps:
        raise AssertionError(f"no private app rows for {dataset_id}")
    tools = (
        await session.execute(
            sa.select(DatasetPrivateAppTool.__table__)
            .where(DatasetPrivateAppTool.dataset_id == dataset_id)
            .order_by(DatasetPrivateAppTool.app_identity, DatasetPrivateAppTool.name)
        )
    ).all()
    credentials = (
        await session.execute(
            sa.select(DatasetPrivateAppCredential.__table__)
            .where(DatasetPrivateAppCredential.dataset_id == dataset_id)
            .order_by(
                DatasetPrivateAppCredential.app_identity,
                DatasetPrivateAppCredential.env_var,
            )
        )
    ).all()
    components = (
        await session.execute(
            sa.select(CanonicalDatasetPrivateComponent.__table__)
            .where(CanonicalDatasetPrivateComponent.dataset_id == dataset_id)
            .order_by(CanonicalDatasetPrivateComponent.app_identity)
        )
    ).all()
    return PrivateProjection(
        apps=tuple(apps),
        tools=tuple(tools),
        credentials=tuple(credentials),
        components=tuple(components),
    )


#: Every table through which a shared-catalog reader can see an app. The
#: census is over whole tables rather than over rows matching the private
#: slug, because a publisher that wrote the app under some other name would
#: satisfy a slug-scoped assertion and fail this one.
_SHARED_CATALOG_TABLES: tuple[type[Base], ...] = (
    CatalogApp,
    CatalogAppTool,
    CatalogAppCredential,
    CatalogAppDomain,
    RegistryComponent,
    McpIntake,
)


async def shared_catalog_row_counts(session: AsyncSession) -> dict[str, int]:
    """One row count per shared-catalog table, as a whole-census comparison."""
    return {
        table.__tablename__: (
            await session.scalar(sa.select(sa.func.count()).select_from(table))
        )
        or 0
        for table in _SHARED_CATALOG_TABLES
    }


#: Exactly what M1's `_credential_guard` treats as a secret: the PEM headers
#: its `BEGIN [A-Z0-9 ]*PRIVATE KEY` pattern matches, plus the canary M1's own
#: tests configure. Restated rather than inferred so the two guards agree on
#: what a leak looks like -- a value M1 refuses at the door is a value no
#: column downstream of it may hold either.
CREDENTIAL_CANARIES: tuple[str, ...] = (
    "BEGIN PRIVATE KEY",
    "BEGIN RSA PRIVATE KEY",
    "BEGIN DSA PRIVATE KEY",
    "BEGIN EC PRIVATE KEY",
    "BEGIN OPENSSH PRIVATE KEY",
    "TICKET116_SECRET_CANARY_VALUE",
)

#: Every table a publication writes that could carry free text or a JSON
#: payload out of the manifest. `import_attempts` is here even though M3 task
#: 6 owns the writing of it: the sweep is over what the publication left
#: behind, and a diagnostic blob is exactly the kind of place a value reaches
#: by accident.
_SCANNED_PUBLICATION_TABLES: tuple[type[Base], ...] = (
    DatasetPrivateApp,
    DatasetPrivateAppTool,
    DatasetPrivateAppCredential,
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
    ImportAttempt,
)


def _scannable_columns(table: sa.Table) -> list[sa.Column[Any]]:
    """Every column of `table` whose value can carry manifest text.

    Text, JSON, and arrays of either -- Postgres `JSONB` included, because it
    is a `sa.JSON` subclass. A digest or a timestamp cannot hold a smuggled
    value, so scanning them would only make the sweep slower and its failures
    harder to read.
    """
    columns: list[sa.Column[Any]] = []
    for column in table.columns:
        candidate = column.type
        if isinstance(candidate, sa.ARRAY):
            candidate = candidate.item_type
        if isinstance(candidate, sa.String | sa.JSON):
            columns.append(column)
    return columns


async def scan_publication_text_for(
    session: AsyncSession, needles: tuple[str, ...]
) -> list[str]:
    """Name every `table.column` holding any of `needles`, or return nothing.

    Casts each column to text rather than reading it typed, so an array and a
    JSON payload are swept by the same code that sweeps a plain column -- a
    value hidden one level inside `harbor_payload` or `diagnostics` is still
    a value this finds.
    """
    leaked: set[str] = set()
    for table in _SCANNED_PUBLICATION_TABLES:
        for column in _scannable_columns(table.__table__):
            values = await session.scalars(
                sa.select(sa.cast(column, sa.Text)).where(column.is_not(None))
            )
            for value in values:
                if any(needle in value for needle in needles):
                    leaked.add(f"{table.__tablename__}.{column.name}")
    return sorted(leaked)


async def import_attempt_rows(
    session: AsyncSession, manifest_digest: str
) -> tuple[ImportAttemptRecord, ...]:
    """Every durable attempt for one manifest, read the way production reads it.

    A thin delegate rather than a second query on purpose: a test that read
    `import_attempts` its own way could pass against a publisher whose rows
    the real reporting surface cannot find -- ordering, projection, and the
    identity round-trip included.
    """
    return await read_import_attempts(session, manifest_digest)


@dataclass(frozen=True, slots=True)
class ReviewedComponent:
    app_id: UUID
    component_id: UUID
    digest: str


async def insert_reviewed_component(
    session: AsyncSession,
    admin_user_id: str,
    record: AppRecord,
    *,
    app_state: SecurityReviewState,
    component_state: SecurityReviewState,
    digest: str | None = None,
    org: str = "fixture",
    superseded: bool = False,
    app_id: UUID | None = None,
    app_version: str | None = None,
    component_name: str | None = None,
    component_version: str | None = None,
) -> ReviewedComponent:
    """One catalog app plus one `catalog_app` component bound to it.

    Mirrors the ticket-113 binding by default: the component's `name` is the
    app's slug and its `version` is the app's version, because that is what
    the authoring selector requires and what this preflight has to agree with.
    `component_name` and `component_version` override exactly that binding, so
    a test can seed the divergence 113's selector rejects.

    `app_version` moves *both* halves off the manifest's version at once, which
    is a different seed entirely: the binding stays coherent and the catalog
    simply governs this slug at some other version. That is the shadowing case
    -- the name is owned, the manifest's version is not published under it.
    """
    version = app_version if app_version is not None else record.version
    if app_id is None:
        app = CatalogApp(
            slug=record.slug,
            name=record.definition.name,
            version=version,
            source_repo_url=record.definition.source_repo_url,
            source_commit=record.definition.source_commit,
            license=record.definition.license_expression,
            transport=McpTransport.STDIO,
            command=record.definition.command,
            review_state=app_state,
            submitted_by=admin_user_id,
        )
        session.add(app)
        await session.flush()
        app_id = app.app_id
    component = RegistryComponent(
        kind=ComponentKind.CATALOG_APP,
        org=org,
        name=component_name if component_name is not None else record.slug,
        version=component_version if component_version is not None else version,
        digest=digest if digest is not None else record.component.digest,
        publisher_id=admin_user_id,
        app_id=app_id,
        review_state=component_state,
    )
    session.add(component)
    await session.flush()
    if superseded:
        component.superseded_by_component_id = component.component_id
        await session.flush()
    return ReviewedComponent(
        app_id=app_id, component_id=component.component_id, digest=component.digest
    )


async def insert_reviewed_binding_for(
    session: AsyncSession,
    admin_user_id: str,
    dataset_id: UUID,
    app_identity: str,
) -> None:
    """Bind `app_identity` to a reviewed component inside `dataset_id`.

    Builds a fresh, otherwise-valid catalog app and component for the
    identity first -- approved, current, and named/versioned exactly per
    ticket 113's binding -- so the row this inserts is one
    `validate_canonical_component_binding` would accept standing alone. The
    only thing a caller expects to fail is the collision with whatever
    already occupies `app_identity` inside this dataset.
    """
    app = CatalogApp(
        slug=app_identity,
        name=f"Reviewed {app_identity}",
        version=PRIVATE_VERSION,
        source_repo_url="https://example.invalid/reviewed-collision.git",
        source_commit="9" * 40,
        license="MIT",
        transport=McpTransport.STDIO,
        command="reviewed-collision",
        review_state=SecurityReviewState.APPROVED,
        submitted_by=admin_user_id,
    )
    session.add(app)
    await session.flush()
    component = RegistryComponent(
        kind=ComponentKind.CATALOG_APP,
        org="fixture",
        name=app_identity,
        version=PRIVATE_VERSION,
        digest=digest_bytes(f"reviewed component tree for {app_identity}".encode()),
        publisher_id=admin_user_id,
        app_id=app.app_id,
        review_state=SecurityReviewState.APPROVED,
    )
    session.add(component)
    await session.flush()
    session.add(
        CanonicalDatasetComponent(
            dataset_id=dataset_id,
            app_identity=app_identity,
            app_slug=app_identity,
            app_version=PRIVATE_VERSION,
            component_id=component.component_id,
            component_digest=component.digest,
            layer_manifest_digest=digest_bytes(
                f"reviewed layer manifest for {app_identity}".encode()
            ),
        )
    )
    await session.flush()


async def insert_unrelated_publication(
    session: AsyncSession, admin_user_id: str
) -> UUID:
    """Publish a second, wholly independent canonical dataset.

    Runs the real importer and publisher over a `write_unique_fixture` tree
    -- the same construction the concurrency suite uses to claim an identity
    no earlier run holds -- so "unrelated" means what the reachability proof
    needs: a `dataset_id` that is a real publication's primary key and
    carries no private app of its own, not a row a test merely labelled
    `other`.
    """
    workdir = Path(tempfile.mkdtemp(prefix="ge-p116-unrelated-"))
    try:
        fixture = write_unique_fixture(
            workdir / "dataset", f"unrelated-{uuid4().hex[:8]}"
        )
        validated = await validated_import(fixture, workdir / "keep")
        publisher = publisher_for_session(session, admin_user_id)
        report = await publisher.publish(validated)
        if report.status != "accepted":
            raise AssertionError(
                f"unrelated publication was not accepted: {report.status}"
            )
        return await dataset_id_for(session, report.dataset_identity)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


async def seed_component_case(
    session: AsyncSession,
    admin_user_id: str,
    validated: ValidatedDatasetImport,
    case: str,
) -> None:
    """Put the catalog into exactly one unsafe state for the declared app."""
    record = validated.components[0].record
    approved = SecurityReviewState.APPROVED
    submitted = SecurityReviewState.SUBMITTED
    if case == "app_unapproved":
        await insert_reviewed_component(
            session,
            admin_user_id,
            record,
            app_state=submitted,
            component_state=approved,
        )
        return
    if case == "component_unapproved":
        await insert_reviewed_component(
            session,
            admin_user_id,
            record,
            app_state=approved,
            component_state=submitted,
        )
        return
    if case == "superseded":
        await insert_reviewed_component(
            session,
            admin_user_id,
            record,
            app_state=approved,
            component_state=approved,
            superseded=True,
        )
        return
    if case == "ambiguous":
        first = await insert_reviewed_component(
            session,
            admin_user_id,
            record,
            app_state=approved,
            component_state=approved,
        )
        await insert_reviewed_component(
            session,
            admin_user_id,
            record,
            app_state=approved,
            component_state=approved,
            org="fixture-mirror",
            app_id=first.app_id,
        )
        return
    if case == "digest_mismatch":
        await insert_reviewed_component(
            session,
            admin_user_id,
            record,
            app_state=approved,
            component_state=approved,
            digest=digest_bytes(b"a tree that is not the declared component"),
        )
        return
    # The last two are approved, current, and at the exact declared digest --
    # only the component's own name or version diverges from the app's. That is
    # precisely what ticket 113's selector refuses
    # (`authoring.py` `_verified_selection_items`), so the preflight must
    # refuse it too.
    if case == "name_mismatch":
        await insert_reviewed_component(
            session,
            admin_user_id,
            record,
            app_state=approved,
            component_state=approved,
            component_name=f"{record.slug}-renamed",
        )
        return
    if case == "version_mismatch":
        await insert_reviewed_component(
            session,
            admin_user_id,
            record,
            app_state=approved,
            component_state=approved,
            component_version=f"{record.version}-rebuilt",
        )
        return
    raise AssertionError(case)


async def seed_legacy_dataset(
    session: AsyncSession, validated: ValidatedDatasetImport
) -> Dataset:
    """Occupy the legacy suite key `(name, version, content_hash)` first.

    The row is built the way `services.ingest` builds one -- same
    `dataset_content_hash` over the same manifest entries -- because the
    collision under test is the real one: a suite already ingested through the
    legacy path, or the same task set published at a different
    `source_revision`. Nothing canonical points at it, which is exactly what
    makes it invisible to a classifier that only reads
    `canonical_dataset_publications`.
    """
    manifest = validated.manifest
    dataset = Dataset(
        name=manifest.dataset.name,
        org=manifest.dataset.name.partition("/")[0],
        version=manifest.dataset.version,
        content_hash=dataset_content_hash(
            ManifestEntry(item.record.harbor_name, item.record.bundle_digest)
            for item in validated.tasks
        ),
        task_count=len(validated.tasks),
        harbor_payload={},
    )
    session.add(dataset)
    await session.flush()
    return dataset


async def seed_open_new_task_draft(
    session: AsyncSession, contributor_id: str, validated: ValidatedDatasetImport
) -> TaskDraft:
    """Reserve the first task's Harbor identity with an unminted new-task draft.

    A real draft plus its first revision, not a stub: `index_prepared_bundle`
    decides by querying for a `TaskDraft` with no `base_task_id` whose
    `current_revision_id` no `Task` was sealed from, so anything less would be
    testing a shape rather than the condition.
    """
    org, _, name = validated.tasks[0].record.harbor_name.partition("/")
    draft_id, revision_id = uuid4(), uuid4()
    session.add(
        TaskDraft(
            draft_id=draft_id,
            contributor_id=contributor_id,
            org=org,
            name=name,
            base_task_id=None,
            current_revision_id=revision_id,
        )
    )
    session.add(
        DraftRevision(
            revision_id=revision_id,
            draft_id=draft_id,
            parent_revision_id=None,
            sequence=1,
            manifest_digest=validated.tasks[0].record.bundle_manifest_digest,
            harbor_digest=validated.tasks[0].record.bundle_digest,
            created_by=contributor_id,
        )
    )
    await session.flush()
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    await session.execute(sa.text("SET CONSTRAINTS ALL DEFERRED"))
    draft = await session.get(TaskDraft, draft_id)
    assert draft is not None
    return draft


async def seed_conflicting_task(
    session: AsyncSession,
    admin_user_id: str,
    validated: ValidatedDatasetImport,
    conflict_field: str,
) -> None:
    """Occupy the declared Harbor identity with bytes that are not the import's."""
    record = validated.tasks[0].record
    org, _, name = record.harbor_name.partition("/")
    wrong = digest_bytes(f"conflicting-{conflict_field}-{uuid4()}".encode())
    if conflict_field == "bundle_digest":
        digest, archive_digest = wrong, record.bundle_manifest_digest
    elif conflict_field == "bundle_manifest_digest":
        digest, archive_digest = record.bundle_digest, wrong
    else:
        raise AssertionError(conflict_field)
    session.add(
        TaskRow(
            org=org,
            name=name,
            version=1,
            digest=digest,
            archive_digest=archive_digest,
            contributor_id=admin_user_id,
            title="Conflicting canonical identity",
            domain="test",
        )
    )
    await session.flush()


# -- publication fixtures ----------------------------------------------------


@pytest.fixture
def recording_storage() -> RecordingStorage:
    return RecordingStorage(valid_storage())


@pytest.fixture
def canonical_storage(recording_storage: RecordingStorage) -> ObjectStorage:
    """The one CAS a full end-to-end import writes to and is read back from.

    The recording store rather than a bare one, and the *same* object the
    `recording_storage` fixture hands out, so a test can hold the importer's
    storage and its call log without wiring a second publisher: a replay that
    claims to have uploaded nothing has to be asserted against the store the
    import actually wrote through.
    """
    return recording_storage


@pytest.fixture
def canonical_root(canonical_fixture: CanonicalFixture) -> Path:
    return canonical_fixture.root


@pytest.fixture
def canonical_location(canonical_fixture: CanonicalFixture) -> ManifestLocation:
    return ManifestLocation(root=canonical_fixture.root)


@pytest.fixture
def manifest_digest(canonical_fixture: CanonicalFixture) -> str:
    return canonical_fixture.manifest_digest


@pytest.fixture
def canonical_importer(
    session: AsyncSession,
    users: dict[str, str],
    canonical_storage: ObjectStorage,
    tmp_path: Path,
) -> HarborDatasetImporter:
    """The real M1 importer wired to the real M2 publisher.

    Nothing between them is stubbed, so a test using this fixture exercises
    exactly the path production takes: manifest validation, snapshotting,
    preflight, upload, and the one publication transaction.
    """
    return HarborDatasetImporter(
        principal=admin_principal(users["admin"]),
        reader=LocalManifestReader(),
        publisher=publisher_for_session(
            session, users["admin"], storage=canonical_storage
        ),
        limits=ImportLimits(),
        # Under tmp_path, so a test that makes cleanup fail leaves nothing behind.
        snapshot_parent=tmp_path,
    )


@pytest.fixture
def snapshot_parent(tmp_path: Path) -> Path:
    """The directory an importer under test is told to put its snapshots in.

    Given to the importer explicitly so a test can assert the importer
    *removed* them: the default root is chosen inside the importer and a test
    that could not name it could only assert the tree it happens to know
    about is gone, which is a weaker claim than "nothing was left behind".
    """
    parent = tmp_path / "snapshots"
    parent.mkdir()
    return parent


@pytest.fixture
def private_location(
    canonical_private_app_fixture: CanonicalFixture,
) -> ManifestLocation:
    return ManifestLocation(root=canonical_private_app_fixture.root)


@pytest.fixture
def private_manifest_digest(canonical_private_app_fixture: CanonicalFixture) -> str:
    return canonical_private_app_fixture.manifest_digest


@pytest.fixture
def canonical_private_app_importer(
    session: AsyncSession,
    users: dict[str, str],
    canonical_storage: ObjectStorage,
    snapshot_parent: Path,
    reviewed_private_fixture_catalog: None,
) -> HarborDatasetImporter:
    """`canonical_importer` over the two-app dataset, catalog already seeded.

    The same real importer wired to the same real publisher -- nothing
    between them stubbed -- but pointed at the fixture that carries a private
    app as well as a reviewed one, because that is the shape every M2
    invariant has to be re-proved against.

    Depends on `reviewed_private_fixture_catalog` rather than leaving it to
    each test's parameter list: without the approved `secret-app` the
    preflight refuses and no test using this importer ever reaches the
    behaviour it is about, and a fixture that silently changes what is being
    proved is worse than one that is verbose.

    `snapshot_parent` is passed for the same reason the blocking importer
    takes one: the cleanup claim is about a directory a test can look inside.
    """
    return HarborDatasetImporter(
        principal=admin_principal(users["admin"]),
        reader=LocalManifestReader(),
        publisher=publisher_for_session(
            session, users["admin"], storage=canonical_storage
        ),
        limits=ImportLimits(),
        snapshot_parent=snapshot_parent,
    )


@dataclass(slots=True)
class LockRecorder:
    """Every advisory-lock key one session took, in the order it took them."""

    keys: list[str]


@pytest.fixture
def lock_recorder(session: AsyncSession) -> Iterator[LockRecorder]:
    """Record the advisory locks the publisher takes on the suite's session.

    Wraps the session rather than reading `pg_locks`, because the claim is
    about *order* and the catalog view only ever shows the set a transaction
    currently holds. This module's `_advisory_lock` binds its one key as a
    parameter, and `lock_order.lock_keys` binds its keys as one array in lock
    order, so the keys are read from whichever of the two the statement holds.

    **Both `execute` and `scalar` are wrapped, and that is not belt-and-
    braces.** `AsyncSession.scalars` routes through `AsyncSession.execute`,
    so wrapping `execute` covers it; `AsyncSession.scalar` does not -- it
    greenlet-spawns `sync_session.scalar` directly. A lock taken through
    `session.scalar(...)` would therefore be *missing* from `keys`, and the
    order assertion would pass while silently proving less than it claims.
    Wrapping both closes that, and nothing is double-counted because the two
    entry points do not call each other.
    """
    recorder = LockRecorder(keys=[])
    execute = session.execute
    scalar = session.scalar

    def note(statement: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        # `str()` on a Core construct compiles it, and compilation is a
        # thing that can raise -- `UnsupportedCompilationError` is the
        # documented case, for an element with no visitor on the default
        # dialect. Precautionary rather than a fix for an observed failure:
        # five probes (`on_conflict_do_nothing`, JSONB `path_exists`,
        # `aggregate_order_by`, a `@@` operator, a custom `ColumnClause`) all
        # rendered fine, so nothing in this suite raises today. It is kept
        # because the cost is a `try` and the failure it prevents is the
        # worst kind: an observer crashing the session it only meant to
        # watch, surfacing as a failure of whatever the publisher was doing.
        try:
            rendered = str(statement)
        except Exception:
            return
        if "pg_advisory_xact_lock" not in rendered:
            return
        # `session.scalars` forwards its parameters as the `params` keyword
        # while `session.execute` is called positionally, so both spellings
        # are read rather than pinning one calling convention.
        bound = args[0] if args else kwargs.get("params")
        if isinstance(bound, dict):
            recorder.keys.extend(str(value) for value in bound.values())
            return
        # `lock_keys` binds its keys as one array in the statement, in lock order.
        for value in statement.compile().params.values():
            if isinstance(value, list):
                recorder.keys.extend(str(key) for key in value)

    async def recording_execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
        note(statement, args, kwargs)
        return await execute(statement, *args, **kwargs)

    async def recording_scalar(statement: Any, *args: Any, **kwargs: Any) -> Any:
        note(statement, args, kwargs)
        return await scalar(statement, *args, **kwargs)

    session.execute = recording_execute  # type: ignore[method-assign]
    session.scalar = recording_scalar  # type: ignore[method-assign]
    try:
        yield recorder
    finally:
        session.execute = execute  # type: ignore[method-assign]
        session.scalar = scalar  # type: ignore[method-assign]


@pytest.fixture
def publisher_factory(session: AsyncSession, users: dict[str, str]) -> PublisherFactory:
    """Build a publisher over the test session and one chosen storage."""

    def build(storage: ObjectStorage) -> PostgresDatasetPublisher:
        return publisher_for_session(session, users["admin"], storage=storage)

    return build


@pytest.fixture
def publisher(
    publisher_factory: PublisherFactory, recording_storage: RecordingStorage
) -> PostgresDatasetPublisher:
    return publisher_factory(recording_storage)


@pytest.fixture
async def reviewed_canonical_component(
    session: AsyncSession,
    users: dict[str, str],
    canonical_app_import: ValidatedDatasetImport,
) -> ReviewedComponent:
    """The approved, current component `canonical_app_import` depends on.

    Without it `precheck` refuses with `unsupported_app_definition` and no
    upload test ever reaches the upload -- so every test that wants to exercise
    what happens *after* a clean preflight has to seed this first.
    """
    return await insert_reviewed_component(
        session,
        users["admin"],
        canonical_app_import.components[0].record,
        app_state=SecurityReviewState.APPROVED,
        component_state=SecurityReviewState.APPROVED,
    )


@pytest.fixture
async def reviewed_private_fixture_catalog(
    session: AsyncSession,
    users: dict[str, str],
    canonical_private_app_import: ValidatedDatasetImport,
) -> None:
    """The catalog state the two-app fixture publishes against.

    Exactly one approved app -- `secret-app` -- and deliberately nothing at
    all for `private-app`. Seeding the second one would take the private
    branch out of the test: the publisher asks the catalog whether it owns the
    slug, and an owned slug is the reviewed path.
    """
    reviewed = next(
        item.record
        for item in canonical_private_app_import.components
        if item.record.slug == COMPONENT_SLUG
    )
    await insert_reviewed_component(
        session,
        users["admin"],
        reviewed,
        app_state=SecurityReviewState.APPROVED,
        component_state=SecurityReviewState.APPROVED,
    )


# -- terminal-state scenarios ------------------------------------------------


@dataclass(frozen=True, slots=True)
class TerminalCase:
    """One publisher wound up to reach exactly one named terminal state.

    `prior_attempts` is how many receipts the *setup* already left under this
    manifest digest, so a test can assert "exactly one more" rather than
    "exactly one". The duplicate case has to have published the same bytes
    once already, and that first publication's own receipt is a row the
    contract requires rather than noise an assertion should have to ignore.
    """

    publisher: PostgresDatasetPublisher
    validated: ValidatedDatasetImport
    manifest_digest: str
    prior_attempts: int = 0


#: What a test names when it wants one named terminal state set up for it.
TerminalCaseFactory = Callable[[str], Awaitable[TerminalCase]]


@pytest.fixture
def terminal_case(
    session: AsyncSession, users: dict[str, str], tmp_path: Path
) -> TerminalCaseFactory:
    """Set up exactly one named terminal state, reusing M2's own seeds.

    Every case is built from a fixture writer and a seeder that already exist
    -- `seed_component_case`, `seed_conflicting_task`, `write_redescribed_fixture`,
    `WrongReceiptStorage`, `FailingStorage` -- so a terminal state this suite
    asserts a receipt for is the same state the suite that owns that refusal
    already proves the publisher reaches. A scenario invented here could drift
    into a shape production never produces, and the receipt would then be
    durable proof of a state nothing can reach.

    The accepted and duplicate cases are built on the two-app private fixture
    rather than the plain one on purpose: a receipt whose `private_app_total`
    is only ever 0 cannot tell a correct count from an absent one.
    """
    root = tmp_path / "terminal"

    async def import_of(
        name: str, writer: Callable[[Path], CanonicalFixture]
    ) -> ValidatedDatasetImport:
        return await validated_import(writer(root / name), root / f"keep-{name}")

    async def build(case: str) -> TerminalCase:
        admin = users["admin"]
        if case in {"accepted", "duplicate"}:
            validated = await import_of("private", write_private_app_fixture)
            await insert_reviewed_component(
                session,
                admin,
                next(
                    item.record
                    for item in validated.components
                    if item.record.slug == COMPONENT_SLUG
                ),
                app_state=SecurityReviewState.APPROVED,
                component_state=SecurityReviewState.APPROVED,
            )
            publisher = publisher_for_session(session, admin)
            prior = 0
            if case == "duplicate":
                first = await publisher.publish(validated)
                assert first.status == "accepted", first.status
                prior = 1
            return TerminalCase(
                publisher, validated, validated.manifest_digest, prior_attempts=prior
            )
        if case == "identity_conflict":
            # The collision the canonical identity check exists for: the same
            # four-part identity claimed by a second conversion. Keyed on a
            # new manifest digest, so the first publication's own receipt is
            # filed under a different digest and this case starts at zero.
            published = await import_of("base", write_base_fixture)
            publisher = publisher_for_session(session, admin)
            first = await publisher.publish(published)
            assert first.status == "accepted", first.status
            validated = await import_of(
                "redescribed",
                lambda path: write_redescribed_fixture(
                    path, "Reconverted from the same upstream revision by a later run."
                ),
            )
            return TerminalCase(publisher, validated, validated.manifest_digest)
        if case == "task_conflict":
            validated = await import_of("base", write_base_fixture)
            await seed_conflicting_task(
                session, admin, validated, "bundle_manifest_digest"
            )
            return TerminalCase(
                publisher_for_session(session, admin),
                validated,
                validated.manifest_digest,
            )
        if case == "authoring_conflict":
            # The same refusal code as `task_conflict` by a different route,
            # and the only route that raises *inside* the publication
            # transaction: the draft is another writer's reservation, which
            # only `index_prepared_bundle` can see. Kept as its own case
            # because the receipt for it has to be written after that
            # transaction has already rolled back, which is the one placement
            # a refusal recorded in the caller's transaction would lose.
            validated = await import_of("base", write_base_fixture)
            await seed_open_new_task_draft(session, users["contributor"], validated)
            return TerminalCase(
                publisher_for_session(session, admin),
                validated,
                validated.manifest_digest,
            )
        if case in {"unsupported_app", "reviewed_conflict"}:
            validated = await import_of("app", write_acceptance_fixture)
            await seed_component_case(
                session,
                admin,
                validated,
                "app_unapproved" if case == "unsupported_app" else "ambiguous",
            )
            return TerminalCase(
                publisher_for_session(session, admin),
                validated,
                validated.manifest_digest,
            )
        if case in {"publication_conflict", "storage_failure"}:
            validated = await import_of("base", write_base_fixture)
            storage: ObjectStorage = (
                WrongReceiptStorage("manifest")
                if case == "publication_conflict"
                else FailingStorage(fail_on_call=2)
            )
            return TerminalCase(
                publisher_for_session(session, admin, storage=storage),
                validated,
                validated.manifest_digest,
            )
        if case == "post_upload_db_failure":
            # One record off the dense ordinal sequence, which the deferred
            # membership trigger rejects inside the publication transaction --
            # a real database failure after a complete, verified upload, with
            # nothing monkeypatched to produce it.
            validated = await import_of("two-task", write_two_task_fixture)
            second = validated.tasks[1]
            sparse = replace(
                validated,
                tasks=(
                    validated.tasks[0],
                    replace(
                        second, record=second.record.model_copy(update={"ordinal": 5})
                    ),
                ),
            )
            return TerminalCase(
                publisher_for_session(session, admin), sparse, sparse.manifest_digest
            )
        if case in {"commit_failure", "refusal_receipt_failure", "accepted_no_third"}:
            validated = await import_of("base", write_base_fixture)
            if case == "accepted_no_third":
                # Booby-trapped one scope *past* the accepted path's budget:
                # a preflight and a publication transaction are the only two
                # an acceptance is allowed, so this publisher succeeds exactly
                # when the receipt rode along in the second one and fails the
                # moment anything opens a third.
                return TerminalCase(
                    PostgresDatasetPublisher(
                        principal=admin_principal(admin),
                        storage=valid_storage(),
                        session_scope=failing_session_scope(session, fail_on_scope=3),
                        allow_legacy_unclassified=True,
                    ),
                    validated,
                    validated.manifest_digest,
                )
            if case == "refusal_receipt_failure":
                # Refused in the preflight, so the preflight's own scope ends
                # by raising and the second scope the publisher opens is the
                # short one the receipt is written in -- the same ordinal the
                # publication transaction occupies on the accepted path.
                await seed_conflicting_task(session, admin, validated, "bundle_digest")
            publisher = PostgresDatasetPublisher(
                principal=admin_principal(admin),
                storage=valid_storage(),
                session_scope=failing_session_scope(session, fail_on_scope=2),
                allow_legacy_unclassified=True,
            )
            return TerminalCase(publisher, validated, validated.manifest_digest)
        raise AssertionError(case)

    return build


# -- the committed publication 116-C5 reads back after a restart -------------

#: The admin every durable publication is attributed to. A real committed
#: `users` row rather than the suite's rolled-back one, because
#: `canonical_dataset_publications.created_by` is a foreign key and the row it
#: points at has to outlive the transaction that published.
DURABLE_ADMIN_ID = "dev-admin"

#: `insufficient_privilege`. The one Postgres failure creating the durable
#: database converts into a skip: it is a missing grant on the machine rather
#: than anything a branch changed.
INSUFFICIENT_PRIVILEGE = "42501"


def committed_session_scope(engine: AsyncEngine) -> SessionScope:
    """`db.session.session_scope`'s contract, bound to one engine.

    Commit on success, roll back on anything else. `BaseException` rather than
    `Exception` so a cancelled publication rolls back explicitly instead of
    relying on `close()` to undo it as a side effect of releasing the
    connection.
    """
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)

    @asynccontextmanager
    async def scope() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            try:
                yield session
                await session.commit()
            except BaseException:
                await session.rollback()
                raise

    return scope


def create_second_database(migrated_database: str, *, suffix: str, purpose: str) -> str:
    """Create and migrate a sibling of the run's database, and return its URL.

    Two suites need one: `race_database`, where two real connections commit
    rows that have to stay, and `durable_database`, where one publication has
    to outlive the process that wrote it. Both wanted the same twenty lines --
    derive the name, create it out of transaction, run the real alembic
    scripts at it, convert exactly one Postgres failure into a skip -- and
    keeping two copies meant a fix to one of them was a fix to neither. The
    *reasons* each suite needs a second database differ and stay in the two
    fixtures; the mechanics are here.

    Kept between runs, since dropping one erases the evidence a suite just
    committed; only one another checkout migrated is rebuilt. It is named from the
    run's own database name, so a fresh run gets a fresh sibling and a
    repeated run against the same name appends -- harmless, because every
    identity written into either carries a UUID no other run will claim.

    **Operator note: these are never cleaned up by the suite.** Each distinct
    `GE_API_TEST_DATABASE_URL` these files run against leaves a permanent
    `<db>_races` and `<db>_durable` behind it, and repo rule 10 gives every
    agent its own run database -- so a wave of agents leaves two orphans
    apiece. They are safe to drop between waves, out of band:
    `psql -Atc "SELECT datname FROM pg_database WHERE datname LIKE
    'ge_test_%\\_races' OR datname LIKE 'ge_test_%\\_durable'"` lists them.
    Dropping one mid-run is not safe, for the reason above.

    `CREATE DATABASE` cannot run inside a transaction, hence the autocommit
    connection to `postgres`. The migration runs the real alembic scripts, so
    the result is the schema at head -- deferred triggers included -- rather
    than a `create_all` approximation a publisher would sail straight through.

    The target is passed as `-x url=`, never as `sqlalchemy.url`:
    `migrations/env.py` overwrites that option from
    `get_api_settings().database_url` and documents `-x url=` as the one-off
    override, so setting the option alone migrates the *suite's* database and
    leaves this one empty -- which surfaces later as `relation "users" does
    not exist` from the first insert.

    **Postgres preconditions.** The role needs `CONNECT` on the maintenance
    database `postgres` and the `CREATEDB` privilege, neither of which the
    rest of the suite requires. CI never runs these files, so the first
    person to meet the requirement is on a fresh machine, and a raw
    `InsufficientPrivilege` there reads like a broken test rather than a
    missing grant. Hence the skip, deliberately narrow: only SQLSTATE 42501
    becomes one, and every other failure still raises.
    """
    from ge_api.testing import migrate_test_database

    sync = sa.engine.make_url(migrated_database.replace("+asyncpg", "+psycopg"))
    assert sync.database is not None
    sibling = sync.set(database=f"{sync.database}_{suffix}")
    admin = sa.create_engine(
        sync.set(database="postgres"), isolation_level="AUTOCOMMIT"
    )
    try:
        with admin.connect() as connection:
            present = connection.scalar(
                sa.text("SELECT 1 FROM pg_database WHERE datname = :name"),
                {"name": sibling.database},
            )
            if not present:
                connection.execute(sa.text(f'CREATE DATABASE "{sibling.database}"'))
    except sa.exc.DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != INSUFFICIENT_PRIVILEGE:
            raise
        pytest.skip(
            f"{purpose} needs CONNECT on the `postgres` database and the "
            f"CREATEDB privilege to create `{sibling.database}`; grant them "
            "with `ALTER ROLE <role> CREATEDB` and re-run"
        )
    finally:
        admin.dispose()
    # A sibling is reused across branches; one another branch migrated differently
    # cannot be upgraded here, so `migrate_test_database` starts it over.
    migrate_test_database(sibling)
    return sibling.set(drivername="postgresql+asyncpg").render_as_string(
        hide_password=False
    )


@pytest.fixture(scope="session")
def durable_database(migrated_database: str) -> str:
    """A second migrated database, for rows that commit and are meant to stay.

    Not the suite's own. The suite's session is one outer transaction that is
    always rolled back, so a row committed into it is visible to every later
    test in the monorepo -- several of which count `tasks` globally on the
    documented assumption that only their own fixtures wrote any. Committing
    there once made seven of them fail, which is why
    `test_z_harbor_dataset_concurrency.py` opened its own database and why
    this opens one too. Ordering cannot substitute: this file sorts long
    before `services/worker/tests` runs.

    The mechanics -- creation, migration, and the one skip -- are
    `create_second_database`'s, shared with the race suite so a fix to either
    is a fix to both.
    """
    return create_second_database(
        migrated_database, suffix="durable", purpose="the durability proof"
    )


class CommittedPublication:
    """One canonical publication that committed, and the way back to it.

    Holds the engine the publisher wrote through so a test can dispose it --
    the restart proof needs the writing engine *gone*, not merely idle, since
    a second session on a live pool can be handed the very connection that
    wrote the row -- and the URL so `reopen` builds a genuinely new one.
    """

    def __init__(
        self,
        *,
        url: str,
        engine: AsyncEngine,
        manifest_digest: str,
        dataset_id: UUID,
    ) -> None:
        self._url = url
        self._engine: AsyncEngine | None = engine
        self.manifest_digest = manifest_digest
        self.dataset_id = dataset_id

    async def dispose(self) -> None:
        """Retire the publisher's engine. Idempotent, so a test may call it."""
        if self._engine is not None:
            await self._engine.dispose()
            self._engine = None

    @asynccontextmanager
    async def reopen(self) -> AsyncIterator[AsyncSession]:
        """A session on a new engine over the same database."""
        engine = create_async_engine(self._url, poolclass=sa.pool.NullPool)
        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            async with factory() as session:
                yield session
        finally:
            await engine.dispose()


@pytest.fixture
async def committed_private_publication(
    durable_database: str, tmp_path: Path
) -> AsyncIterator[CommittedPublication]:
    """One accepted two-app publication, committed and left where it landed.

    The renamed private-app fixture rather than the plain one: an attempt row
    whose `private_app_total` is only ever 0 cannot tell a correct count from
    an absent one, and the rename gives this run a dataset identity no earlier
    run took. The reviewed half of the pair is seeded only when the durable
    database does not already own the slug, so a re-run against the same
    database finds the catalog state it needs instead of colliding with it.
    """
    suffix = uuid4().hex[:12]
    fixture = write_renamed_private_app_fixture(tmp_path / "durable", suffix)
    validated = await validated_import(fixture, tmp_path / "keep-durable")
    engine = create_async_engine(durable_database, poolclass=sa.pool.NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    reviewed = next(
        item.record
        for item in validated.components
        if item.record.slug == COMPONENT_SLUG
    )
    async with factory() as setup:
        await setup.execute(
            pg_insert(User.__table__)
            .values(
                user_id=DURABLE_ADMIN_ID,
                role=Role.ADMIN,
                display_name="Durable Admin",
            )
            .on_conflict_do_nothing(index_elements=["user_id"])
        )
        owned = await setup.scalar(
            sa.select(CatalogApp.app_id).where(CatalogApp.slug == reviewed.slug)
        )
        if owned is None:
            await insert_reviewed_component(
                setup,
                DURABLE_ADMIN_ID,
                reviewed,
                app_state=SecurityReviewState.APPROVED,
                component_state=SecurityReviewState.APPROVED,
            )
        await setup.commit()
    publisher = PostgresDatasetPublisher(
        principal=admin_principal(DURABLE_ADMIN_ID),
        storage=valid_storage(),
        session_scope=committed_session_scope(engine),
        allow_legacy_unclassified=True,
    )
    report = await publisher.publish(validated)
    assert report.status == "accepted", (report.status, report.diagnostics)
    async with factory() as reader:
        # Read from the publication row rather than carried out of the
        # report, so the identity the attempt is checked against comes from a
        # table the receipt does not write.
        dataset_id = await reader.scalar(
            sa.select(CanonicalDatasetPublication.dataset_id).where(
                CanonicalDatasetPublication.manifest_digest == report.manifest_digest
            )
        )
    assert dataset_id is not None
    publication = CommittedPublication(
        url=durable_database,
        engine=engine,
        manifest_digest=report.manifest_digest,
        dataset_id=dataset_id,
    )
    try:
        yield publication
    finally:
        await publication.dispose()
