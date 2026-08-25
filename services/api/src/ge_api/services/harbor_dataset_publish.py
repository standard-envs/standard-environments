"""Ticket 116 M2: the preflight half of canonical dataset publication.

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
refusal below happens while the only cost paid is a few SELECTs.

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
from ge_api.services.bundles import lock_task_identity
from ge_api.services.harbor_dataset_import import ValidatedDatasetImport
from ge_core.models.catalog import ComponentKind, SecurityReviewState
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage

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
