"""Standalone upload width, and manifest reads kept outside the publication session."""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import rfc8785
import sqlalchemy as sa
from harbor_dataset_test_support import (
    admin_principal,
    canonical_publication_count,
    session_scope_for,
    valid_storage,
)
from harbor_dataset_test_support import canonical_fixture as canonical_fixture
from harbor_dataset_test_support import canonical_import as canonical_import
from harbor_dataset_test_support import publisher_factory as publisher_factory
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CanonicalDatasetPublication
from ge_api.services.harbor_dataset_import import (
    ObjectRecord,
    ValidatedDatasetImport,
    ValidatedObjectSnapshot,
)
from ge_api.services.harbor_dataset_publish import (
    PostgresDatasetPublisher,
    PublicationPrecheck,
    SessionScope,
)
from ge_core.layer_manifest import digest_bytes
from ge_core.ports.storage import ObjectStorage, StoredObject

_IN_SESSION: contextvars.ContextVar[int] = contextvars.ContextVar(
    "publication_session", default=0
)


def _revise_manifest(
    validated: ValidatedDatasetImport,
    *,
    provenance_update: dict[str, Any],
) -> ValidatedDatasetImport:
    """Return the same import with provenance replaced and the digest recomputed."""
    manifest = validated.manifest.model_copy(
        update={
            "provenance": validated.manifest.provenance.model_copy(
                update=provenance_update
            )
        }
    )
    document = manifest.model_dump(mode="json")
    if manifest.provenance.source_published_at is None:
        document["provenance"].pop("source_published_at")
    raw = rfc8785.dumps(document) + b"\n"
    return replace(
        validated,
        manifest=manifest,
        manifest_bytes=raw,
        manifest_digest=digest_bytes(raw),
    )


def _relicensed(validated: ValidatedDatasetImport) -> ValidatedDatasetImport:
    """Return the import with one license change and a new manifest digest."""
    return _revise_manifest(
        validated,
        provenance_update={
            "license_expression": "MIT",
            "license_source": "urn:ge:test:publish-bounds:license",
        },
    )


def _counting_scope(inner: SessionScope) -> SessionScope:
    """Count how many publication sessions are open around the real scope."""

    @asynccontextmanager
    async def scope() -> AsyncIterator[AsyncSession]:
        token = _IN_SESSION.set(_IN_SESSION.get() + 1)
        try:
            async with inner() as session:
                yield session
        finally:
            _IN_SESSION.reset(token)

    return scope


def _publisher(
    session: AsyncSession, user_id: str, storage: ObjectStorage, scope: SessionScope
) -> PostgresDatasetPublisher:
    """Build a publisher that may classify legacy imports on this session."""
    return PostgresDatasetPublisher(
        principal=admin_principal(user_id),
        storage=storage,
        session_scope=scope,
        allow_legacy_unclassified=True,
    )


@dataclass
class _BoundStorage:
    """A store whose object puts block once the configured width is in flight."""

    manifest_digest: str
    upload_concurrency: int
    entered: int = 0
    peak: int = 0

    def __post_init__(self) -> None:
        self.bound_reached = asyncio.Event()
        self.release = asyncio.Event()

    async def put_bytes(
        self, data: bytes, *, content_type: str | None = None
    ) -> StoredObject:
        """Store the manifest bytes under the digest the import already declared."""
        return StoredObject(
            digest=self.manifest_digest,
            size_bytes=len(data),
            content_type=content_type,
        )

    async def put_file(
        self,
        source: Path,
        *,
        expected_digest: str,
        content_type: str | None = None,
    ) -> StoredObject:
        """Hold this put until the test releases every in-flight object."""
        del source
        self.entered += 1
        self.peak = max(self.peak, self.entered)
        if self.entered == self.upload_concurrency:
            self.bound_reached.set()
        await self.release.wait()
        self.entered -= 1
        return StoredObject(
            digest=expected_digest, size_bytes=1, content_type=content_type
        )


async def test_standalone_put_file_stops_at_upload_concurrency(
    canonical_import: ValidatedDatasetImport, tmp_path: Path
) -> None:
    """Seven standalone puts stay at the configured width of four."""
    bound = 4
    blob = tmp_path / "blob"
    blob.write_bytes(b"x")
    objects = tuple(
        ValidatedObjectSnapshot(
            record=ObjectRecord(
                digest=f"sha256:{index:064x}",
                size_bytes=1,
                content_type=None,
                kind="blob",
            ),
            snapshot=blob,
        )
        for index in range(1, bound + 4)
    )
    validated = replace(canonical_import, tasks=(), components=(), objects=objects)
    storage = _BoundStorage(validated.manifest_digest, bound)

    @asynccontextmanager
    async def _no_session() -> AsyncIterator[AsyncSession]:
        raise AssertionError("upload opened a session")
        yield  # pragma: no cover

    publisher = PostgresDatasetPublisher(
        principal=admin_principal(),
        storage=storage,  # type: ignore[arg-type]
        session_scope=_no_session,
        allow_legacy_unclassified=True,
    )
    running = asyncio.create_task(
        publisher.upload(validated, PublicationPrecheck(duplicate=False, components=()))
    )
    await storage.bound_reached.wait()
    assert storage.entered == bound
    assert storage.peak == bound
    storage.release.set()
    uploaded = await running
    assert storage.peak == bound
    expected = sorted(item.record.digest for item in objects)
    assert [item.digest for item in uploaded.objects] == expected


async def test_standalone_workers_stop_at_the_object_count(
    canonical_import: ValidatedDatasetImport, tmp_path: Path, monkeypatch
) -> None:
    """One standalone object starts one upload task, not one per configured slot."""
    blob = tmp_path / "blob"
    blob.write_bytes(b"x")
    objects = (
        ValidatedObjectSnapshot(
            record=ObjectRecord(
                digest=f"sha256:{1:064x}",
                size_bytes=1,
                content_type=None,
                kind="blob",
            ),
            snapshot=blob,
        ),
    )
    validated = replace(canonical_import, tasks=(), components=(), objects=objects)
    storage = _BoundStorage(validated.manifest_digest, upload_concurrency=7)
    storage.release.set()
    started = 0
    original = asyncio.TaskGroup.create_task

    def create_task(self, coro, **kwargs):
        nonlocal started
        started += 1
        return original(self, coro, **kwargs)

    monkeypatch.setattr(asyncio.TaskGroup, "create_task", create_task)

    @asynccontextmanager
    async def _no_session() -> AsyncIterator[AsyncSession]:
        raise AssertionError("upload opened a session")
        yield  # pragma: no cover

    publisher = PostgresDatasetPublisher(
        principal=admin_principal(),
        storage=storage,  # type: ignore[arg-type]
        session_scope=_no_session,
        allow_legacy_unclassified=True,
    )
    uploaded = await publisher.upload(
        validated, PublicationPrecheck(duplicate=False, components=())
    )
    assert started == 1
    assert [item.digest for item in uploaded.objects] == [objects[0].record.digest]


async def _publication(
    session: AsyncSession, identity: tuple[str, str, str, str]
) -> CanonicalDatasetPublication:
    """Load the publication row for this four-part identity."""
    name, version, kind, value = identity
    row = await session.scalar(
        sa.select(CanonicalDatasetPublication).where(
            CanonicalDatasetPublication.name == name,
            CanonicalDatasetPublication.version == version,
            CanonicalDatasetPublication.source_revision_kind == kind,
            CanonicalDatasetPublication.source_revision_value == value,
        )
    )
    assert row is not None
    return row


async def test_stored_manifest_fetch_waits_outside_the_session(
    publisher_factory: Any,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    users: dict[str, str],
) -> None:
    """The stored-manifest read waits while no publication session is open."""
    storage = valid_storage()
    first = await publisher_factory(storage).publish(canonical_import)
    assert first.status == "accepted"
    entered = asyncio.Event()
    gate = asyncio.Event()
    fetches = 0
    original = storage.get_prefix

    async def get_prefix(digest: str, max_bytes: int) -> bytes:
        nonlocal fetches
        fetches += 1
        assert _IN_SESSION.get() == 0
        if fetches == 1:
            entered.set()
            await gate.wait()
            assert _IN_SESSION.get() == 0
        return await original(digest, max_bytes)

    storage.get_prefix = get_prefix  # type: ignore[method-assign]
    publisher = _publisher(
        session,
        users["admin"],
        storage,
        _counting_scope(session_scope_for(session)),
    )
    running = asyncio.create_task(publisher.publish(_relicensed(canonical_import)))
    await entered.wait()
    assert _IN_SESSION.get() == 0
    gate.set()
    report = await running
    assert report.status == "accepted"
    assert fetches >= 1
    assert _IN_SESSION.get() == 0
    row = await _publication(session, report.dataset_identity)
    assert row.license_expression == "MIT"


async def test_stored_manifest_digest_changed_twice_is_refused(
    publisher_factory: Any,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    users: dict[str, str],
) -> None:
    """Three moved digests refuse instead of accepting the last fetch."""
    storage = valid_storage()
    first = await publisher_factory(storage).publish(canonical_import)
    assert first.status == "accepted"
    row = await _publication(session, first.dataset_identity)
    reads = 0
    body = canonical_import.manifest_bytes

    async def get_prefix(digest: str, max_bytes: int) -> bytes:
        del digest, max_bytes
        nonlocal reads
        reads += 1
        assert _IN_SESSION.get() == 0
        await session.execute(
            sa.update(CanonicalDatasetPublication)
            .where(CanonicalDatasetPublication.dataset_id == row.dataset_id)
            .values(manifest_digest=f"sha256:{reads:064x}")
        )
        session.expire_all()
        return body

    storage.get_prefix = get_prefix  # type: ignore[method-assign]
    publisher = _publisher(
        session,
        users["admin"],
        storage,
        _counting_scope(session_scope_for(session)),
    )
    report = await publisher.publish(_relicensed(canonical_import))
    assert report.status == "refused"
    assert [item.code for item in report.diagnostics] == ["stored_manifest_unstable"]
    assert reads == 3
    assert await canonical_publication_count(session) == 1
    session.expire_all()
    current = await _publication(session, first.dataset_identity)
    assert current.license_expression == "UNKNOWN"
