"""Ticket 116 M2: the preflight and upload halves of canonical publication.

M1 (`harbor_dataset_import`) proves a manifest describes the bytes on disk.
This module answers the questions that need the database: is this exact
publication already here, is any task identity it claims already occupied by
different bytes, and is every app it depends on backed by one reviewed,
non-superseded catalog component at the exact tree digest the manifest
declares.

**Everything happens under locks taken in one fixed order.** The dataset
identity first, then task identities in sorted Harbor-name order, then
component identities in sorted app-identity order. A fixed order is what makes
two concurrent imports of overlapping datasets queue instead of deadlock, and
it is repeatable: the publication transaction re-acquires the same keys in the
same sequence rather than inventing a second ordering that could interleave
with this one.

**The preflight writes nothing.** Not to storage, not to Postgres. An import
that uploaded a dataset's bytes and only then discovered its app was never
reviewed has already published the thing review exists to gate, so every
refusal in `precheck` happens while the only cost paid is a few SELECTs.

**Uploads come next, and still write no row.** `upload` puts the manifest,
every task bundle, every component tree, and every standalone inventory object
into CAS, then checks the store's receipt against what V1 declared -- so the
publication transaction that follows can write digests storage has confirmed
rather than digests a manifest asserted. A disagreement is a refusal
(`publication_conflict`); an adapter failure propagates untouched. Either way
nothing relational has happened yet, which is what makes both outcomes a retry
rather than a cleanup. The writes are content-addressed, so the retry stores
the same bytes at the same addresses.

**The component rule is ticket 113's, not the trigger's.** The
`validate_canonical_component_binding()` constraint trigger (migration
`20260825_0100_116`) checks the app side -- approved app, approved
`catalog_app` component, not superseded, matching `app_slug`/`app_version`,
exact digest -- but says nothing about the component's *own* `name` and
`version`. Ticket 113's authoring selector does check those
(`routers/authoring.py`, `_verified_selection_items`: `component.app_id ==
app.app_id and component.name == app.slug and component.version ==
app.version`, exactly one match), and this preflight matches it. Being
stricter than the trigger is the safe direction: a component whose name or
version has drifted is one no selector would ever pick, and admitting it here
would let a canonical import depend on an app definition authoring itself
refuses to build.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CanonicalDatasetPublication, CatalogApp, RegistryComponent
from ge_api.db.tables import Task as TaskRow
from ge_api.services.bundles import (
    PreparedBundle,
    lock_task_identity,
    prepare_bundle,
)
from ge_api.services.harbor_dataset_import import ValidatedDatasetImport
from ge_core.models.catalog import ComponentKind, SecurityReviewState
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage, StoredObject

SessionScope = Callable[[], AbstractAsyncContextManager[AsyncSession]]


@dataclass(frozen=True, slots=True)
class ResolvedComponent:
    """One manifest app bound to the reviewed component that satisfies it."""

    app_identity: str
    app_slug: str
    app_version: str
    component_id: UUID
    component_digest: str
    layer_manifest_digest: str


@dataclass(frozen=True, slots=True)
class PublicationPrecheck:
    duplicate: bool
    components: tuple[ResolvedComponent, ...]


class PublicationRefused(RuntimeError):
    """A terminal state reached before any byte or row was written.

    `status` is the `ImportReport` status the caller reports; `kind` names the
    record the diagnostic is about. Both are carried on the exception rather
    than derived from `code` so a caller never has to maintain a second table
    mapping one to the other.
    """

    def __init__(
        self,
        code: str,
        *,
        status: Literal["refused", "unsupported"] = "refused",
        kind: Literal["dataset", "task", "app", "storage", "database"] = "dataset",
    ) -> None:
        self.code = code
        self.status = status
        self.kind = kind
        super().__init__(code)


async def _advisory_lock(session: AsyncSession, identity: str) -> None:
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:identity, 0))"),
        {"identity": identity},
    )


async def _lock_publication_identities(
    session: AsyncSession, validated: ValidatedDatasetImport
) -> None:
    """Take every lock this publication needs, in one deterministic order."""
    dataset = validated.manifest.dataset
    revision = dataset.source_revision
    await _advisory_lock(
        session,
        f"ge:dataset:{dataset.name}:{dataset.version}:{revision.kind}:{revision.value}",
    )
    for task in sorted(validated.tasks, key=lambda value: value.record.harbor_name):
        org, separator, name = task.record.harbor_name.partition("/")
        if separator != "/" or not org or not name:
            raise PublicationRefused("task_identity_conflict", kind="task")
        await lock_task_identity(session, org, name)
    for entry in sorted(validated.components, key=lambda value: value.record.identity):
        await _advisory_lock(session, f"ge:component:{entry.record.identity}")


async def _classify_locked(
    session: AsyncSession, validated: ValidatedDatasetImport
) -> PublicationPrecheck:
    dataset = validated.manifest.dataset
    revision = dataset.source_revision
    publication = await session.scalar(
        sa.select(CanonicalDatasetPublication).where(
            CanonicalDatasetPublication.name == dataset.name,
            CanonicalDatasetPublication.version == dataset.version,
            CanonicalDatasetPublication.source_revision_kind == revision.kind,
            CanonicalDatasetPublication.source_revision_value == revision.value,
        )
    )
    if publication is not None:
        if publication.manifest_digest == validated.manifest_digest:
            return PublicationPrecheck(duplicate=True, components=())
        raise PublicationRefused("identity_conflict")

    for task in validated.tasks:
        org, _, name = task.record.harbor_name.partition("/")
        task_rows = list(
            await session.scalars(
                sa.select(TaskRow).where(TaskRow.org == org, TaskRow.name == name)
            )
        )
        if any(
            row.digest != task.record.bundle_digest
            or row.archive_digest != task.record.bundle_manifest_digest
            for row in task_rows
        ):
            raise PublicationRefused("task_identity_conflict", kind="task")

    resolved: list[ResolvedComponent] = []
    for entry in sorted(validated.components, key=lambda value: value.record.identity):
        app = entry.record
        candidates = (
            await session.execute(
                sa.select(RegistryComponent, CatalogApp)
                .join(CatalogApp, CatalogApp.app_id == RegistryComponent.app_id)
                .where(
                    CatalogApp.slug == app.slug,
                    CatalogApp.version == app.version,
                    # Ticket 113's binding: the component names the app's slug
                    # and carries the app's version, not merely a foreign key
                    # to it.
                    RegistryComponent.name == app.slug,
                    RegistryComponent.version == app.version,
                )
            )
        ).all()
        active = [
            candidate
            for candidate, catalog_app in candidates
            if catalog_app.review_state is SecurityReviewState.APPROVED
            and candidate.kind is ComponentKind.CATALOG_APP
            and candidate.review_state is SecurityReviewState.APPROVED
            and candidate.superseded_by_component_id is None
        ]
        if not candidates or not active:
            raise PublicationRefused(
                "unsupported_app_definition", status="unsupported", kind="app"
            )
        matching = [
            candidate
            for candidate in active
            if candidate.digest == app.component.digest
        ]
        if len(matching) != 1:
            raise PublicationRefused("reviewed_component_conflict", kind="app")
        component = matching[0]
        resolved.append(
            ResolvedComponent(
                app_identity=app.identity,
                app_slug=app.slug,
                app_version=app.version,
                component_id=component.component_id,
                component_digest=component.digest,
                layer_manifest_digest=app.component.layer_manifest_digest,
            )
        )
    return PublicationPrecheck(duplicate=False, components=tuple(resolved))


#: What the manifest object is stored as. A content type rather than a bare
#: blob so a store browsed by hand says what the bytes are, and so a future
#: reader can select manifests without consulting the relational side.
MANIFEST_CONTENT_TYPE = "application/vnd.ge.harbor-dataset-manifest.v1+json"


@dataclass(frozen=True, slots=True)
class UploadedComponent:
    """One resolved app whose component tree is now in CAS."""

    resolved: ResolvedComponent
    layer_manifest_digest: str


@dataclass(frozen=True, slots=True)
class UploadedDataset:
    """Every receipt the publication transaction is allowed to write from.

    Holding receipts rather than the declarations they were checked against is
    deliberate: the transaction that follows writes what storage confirmed, so
    a value that never survived a receipt check cannot reach a row.
    """

    tasks: tuple[PreparedBundle, ...]
    components: tuple[UploadedComponent, ...]
    objects: tuple[StoredObject, ...]


def _require_receipt(actual: str, expected: str) -> None:
    """Refuse when the store's receipt disagrees with the V1 declaration.

    A disagreement is a conflict, not an outage: the bytes went somewhere, and
    the address they landed at is not the one the manifest published. Treating
    it as a refusal rather than letting it through is the difference between
    an import that fails and a dataset whose rows point at content nobody
    declared.
    """
    if actual != expected:
        raise PublicationRefused("publication_conflict", kind="storage")


class PostgresDatasetPublisher:
    """Publishes a validated canonical dataset into Postgres and CAS.

    Constructed with a `SessionScope` rather than a session so the publisher
    owns transaction boundaries: the locks it takes are `pg_advisory_xact_lock`
    and are released at transaction end, which is only meaningful if the
    publisher knows where that end is.
    """

    def __init__(
        self,
        *,
        principal: Principal,
        storage: ObjectStorage,
        session_scope: SessionScope,
    ) -> None:
        self._principal = principal
        self._storage = storage
        self._session_scope = session_scope

    async def precheck(self, validated: ValidatedDatasetImport) -> PublicationPrecheck:
        async with self._session_scope() as session:
            await _lock_publication_identities(session, validated)
            return await _classify_locked(session, validated)

    async def upload(
        self,
        validated: ValidatedDatasetImport,
        resolved: tuple[ResolvedComponent, ...],
    ) -> UploadedDataset:
        """Put every declared byte in CAS and check what the store says back.

        Runs between `precheck` and the publication transaction, and writes
        nothing relational. That ordering is what makes a storage failure
        cheap: an adapter `OSError` or `TimeoutError` propagates from here with
        no row to undo, and the content-addressed writes it already made are
        the same bytes a retry would write again.

        Order is fixed and observable -- manifest, tasks in manifest ordinal
        order, components in app-identity order, standalone objects in digest
        order -- so two runs of the same dataset issue the same calls, and a
        test can assert on the sequence rather than on a set.
        """
        manifest_receipt = await self._storage.put_bytes(
            validated.manifest_bytes,
            content_type=MANIFEST_CONTENT_TYPE,
        )
        _require_receipt(manifest_receipt.digest, validated.manifest_digest)
        if manifest_receipt.size_bytes != len(validated.manifest_bytes):
            raise PublicationRefused("publication_conflict", kind="storage")
        prepared_tasks: list[PreparedBundle] = []
        for task in validated.tasks:
            prepared = await prepare_bundle(self._storage, task.snapshot, layered=True)
            _require_receipt(prepared.digest, task.record.bundle_digest)
            _require_receipt(
                prepared.archive_digest, task.record.bundle_manifest_digest
            )
            prepared_tasks.append(prepared)
        resolved_by_identity = {item.app_identity: item for item in resolved}
        uploaded_components: list[UploadedComponent] = []
        for entry in sorted(
            validated.components, key=lambda item: item.record.identity
        ):
            component_receipt = await self._storage.put_dir_layered(entry.snapshot)
            _require_receipt(
                component_receipt.digest, entry.record.component.layer_manifest_digest
            )
            uploaded_components.append(
                UploadedComponent(
                    resolved=resolved_by_identity[entry.record.identity],
                    layer_manifest_digest=component_receipt.digest,
                )
            )
        uploaded_objects: list[StoredObject] = []
        for item in sorted(validated.objects, key=lambda value: value.record.digest):
            object_receipt = await self._storage.put_file(
                item.snapshot,
                expected_digest=item.record.digest,
                content_type=item.record.content_type,
            )
            _require_receipt(object_receipt.digest, item.record.digest)
            if object_receipt.size_bytes != item.record.size_bytes:
                raise PublicationRefused("publication_conflict", kind="storage")
            uploaded_objects.append(object_receipt)
        return UploadedDataset(
            tuple(prepared_tasks), tuple(uploaded_components), tuple(uploaded_objects)
        )
