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

import json
import shutil
import tempfile
import tomllib
import weakref
from collections.abc import (
    AsyncIterator,
    Callable,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
)

from ge_api.db.tables import (
    Base,
    CanonicalDatasetComponent,
    CanonicalDatasetPrivateComponent,
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
    DatasetPrivateApp,
    DatasetPrivateAppCredential,
    DatasetPrivateAppTool,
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
    PostgresDatasetPublisher,
    SessionScope,
)
from ge_api.services.image_spec import directory_digest
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.layer_manifest import (
    LayerEntry,
    encode_layer_manifest,
    tree_entries,
    tree_resources,
)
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

    async def all_exist(
        self, digests: Sequence[str], *, expected_sizes: Mapping[str, int] | None = None
    ) -> bool:
        """Ask the inner store for all required digests."""
        return await self._inner.all_exist(digests, expected_sizes=expected_sizes)

    def iter_digests(self, prefix: str = "") -> AsyncIterator[str]:
        return self._inner.iter_digests(prefix)

    async def url_for(self, digest: str, *, expires_seconds: int = 900) -> str:
        return await self._inner.url_for(digest, expires_seconds=expires_seconds)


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


#: What a test names when it wants a publisher over one specific storage.
PublisherFactory = Callable[[ObjectStorage], PostgresDatasetPublisher]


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
    fixture: CanonicalFixture, keep: Path, *, limits: ImportLimits | None = None
) -> ValidatedDatasetImport:
    """Run the real importer over `fixture` and keep what it validated."""
    publisher = CapturingPublisher(keep)
    importer = HarborDatasetImporter(
        principal=admin_principal(),
        reader=LocalManifestReader(),
        publisher=publisher,
        limits=limits or ImportLimits(),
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
async def canonical_two_task_import(
    canonical_two_task_fixture: CanonicalFixture, tmp_path: Path
) -> ValidatedDatasetImport:
    return await validated_import(canonical_two_task_fixture, tmp_path / "keep-two")


# -- relational seeding ------------------------------------------------------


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


# -- terminal-state scenarios ------------------------------------------------


# -- the committed publication 116-C5 reads back after a restart -------------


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
