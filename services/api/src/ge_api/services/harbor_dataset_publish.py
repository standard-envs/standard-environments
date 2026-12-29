"""Ticket 116 M2/M3: preflight, upload, and the one canonical publication.

M1 (`harbor_dataset_import`) proves a manifest describes the bytes on disk.
This module answers the questions that need the database: is this exact
publication already here, is any task identity it claims already occupied by
different bytes, and is every app it depends on backed by one reviewed,
non-superseded catalog component at the exact tree digest the manifest
declares.

**An app the shared catalog does not own is planned privately instead.** M2
refused every manifest app that had no reviewed component; M3 splits that
answer in two. Ownership is asked of `catalog_apps.slug` alone -- globally
unique, so a row at that slug means the shared catalog governs the name and
the reviewed rule above is the only rule that may bind it. Only a slug no
catalog app holds is eligible for a private plan, and only when its definition
is complete; a gap is still `unsupported_app_definition`. The preflight plans
and refuses -- it writes no private row, here or anywhere.

**Everything happens under locks taken in one fixed order.** The canonical
dataset identity first, then the legacy suite key, then task identities in
sorted Harbor-name order, then component identities in sorted app-identity
order. A fixed order is what makes two concurrent imports of overlapping
datasets queue instead of deadlock, and it is repeatable: the publication
transaction re-acquires the same keys in the same sequence rather than
inventing a second ordering that could interleave with this one.

**A dataset has two identities, and both are checked.** The canonical one is
`(name, version, source_revision_kind, source_revision_value)`; the legacy one
is `datasets(name, version, content_hash)`, unique with NULLS NOT DISTINCT.
They are not the same key, and neither implies the other -- the same task set
converted from two upstream revisions has two canonical identities and one
legacy one. A classifier reading only the canonical side hands back a clean
preflight and discovers the collision from the INSERT, which is after every
byte has been uploaded.

**The preflight writes nothing.** Not to storage, not to Postgres. An import
that uploaded a dataset's bytes and only then discovered its app was never
reviewed has already published the thing review exists to gate, so every
refusal in `precheck` happens while the only cost paid is a few SELECTs.

**Uploads may checkpoint progress.** After preflight, registered GCS runs
declare their inventory and retain successful receipts across attempts.
Only a verified live generation permits reuse. No receipt exposes a dataset.

**Then exactly one transaction writes everything.** It re-takes the same
locks in the same order, re-runs the same classification -- the preflight's
answer was taken under locks that ended with the preflight's own transaction,
so it is advisory and this one is final -- and then indexes every prepared
bundle, inserts the legacy `datasets` projection, the publication, its
component bindings, and its ordered membership. There is no second write and
no compensating delete: a failure anywhere leaves zero relational publication
and some content-addressed bytes in CAS, which are exactly the bytes a retry
would write again.

**The component rule is ticket 113's, and the trigger enforces it too.** The
`validate_canonical_component_binding()` constraint trigger (migration
`20260825_0100_116`) checks the app side -- approved app, approved
`catalog_app` component, not superseded, matching `app_slug`/`app_version`,
exact digest -- and also the component's *own* `name` and `version`, which is
ticket 113's authoring selector expressed in SQL (`component.app_id ==
app.app_id and component.name == app.slug and component.version ==
app.version`, exactly one match; ADR-0050 retired that selector). This
preflight resolves by the same predicates, so the application path and the
raw-SQL backstop admit the same set: a component whose name or version has
drifted is one the selector would never have picked, and letting it in through
either door would let a canonical import depend on an app definition authoring
refused to build.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Literal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import in_arrays, text_array
from ge_api.db.session import schedule_run_write_fence
from ge_api.db.tables import (
    CanonicalDatasetComponent,
    CanonicalDatasetPrivateComponent,
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    CatalogApp,
    Dataset,
    DatasetPipelineRun,
    DatasetPrivateApp,
    DatasetPrivateAppCredential,
    DatasetPrivateAppTool,
    ImportAttempt,
    RegistryComponent,
)
from ge_api.db.tables import Task as TaskRow
from ge_api.services.analyze_stats import mark_dataset_boards
from ge_api.services.bundles import (
    IngestResult,
    PreparedBundle,
    TaskIdentityInAuthoring,
    index_prepared_bundles,
    lock_task_identities,
    prepare_bundle,
)
from ge_api.services.completed_rounds import mark_dataset_round_registry
from ge_api.services.controlled_taxonomy import (
    ControlledTaxonomyReportInvalid,
    persist_controlled_taxonomy,
    require_controlled_taxonomy_evidence,
)
from ge_api.services.custom_benchmarks import refresh_listings
from ge_api.services.dataset_cas_generation_proofs import (
    verify_carried_generations,
    verify_reader,
)
from ge_api.services.dataset_transfers import DeferredUploads, transfer_objects
from ge_api.services.dataset_upload_alerts import watch_upload
from ge_api.services.dataset_upload_inventory import InventoryConflict, UploadInventory
from ge_api.services.harbor_dataset_import import (
    AppRecord,
    DatasetIdentity,
    HarborDatasetManifestV1,
    ImportDiagnostic,
    ImportReport,
    ValidatedDatasetImport,
    ValidatedObjectSnapshot,
    ValidatedSparseTask,
    taxonomy_evidence_expectation,
    tree_file_total,
)
from ge_api.services.ingest import ManifestEntry, dataset_content_hash
from ge_api.services.score_projection import project_then_mark
from ge_core.layer_manifest import CONTENT_TYPE, MAX_LAYER_MANIFEST_BYTES
from ge_core.models.catalog import ComponentKind, SecurityReviewState
from ge_core.models.task import TaskProvenance
from ge_core.ports.identity import Principal
from ge_core.ports.storage import (
    FileIdentityStorage,
    GenerationVerifiedStorage,
    InventoryStorage,
    ObjectStorage,
    StoredObject,
)
from ge_core.publish_progress import end_pass, file_done, start_pass
from ge_core.storage_stream import CorruptObject, upload_ordered
from ge_core.taxonomy_evidence import TaxonomyEvidenceError

SessionScope = Callable[[], AbstractAsyncContextManager[AsyncSession]]

#: Deferred canonical validators checked at flush without firing commit drains.
CANONICAL_VALIDATION_CONSTRAINTS: tuple[str, ...] = (
    "trg_canonical_dataset_membership_publication",
    "trg_canonical_dataset_membership_publication_id",
    "trg_canonical_dataset_membership_tasks",
    "trg_canonical_component_binding",
    "trg_canonical_app_binding_reviewed",
    "trg_canonical_app_binding_private",
    "trg_canonical_task_app_binding_tasks",
    "trg_canonical_task_app_binding_reviewed",
    "trg_canonical_task_app_binding_private",
)
_CANONICAL_CONSTRAINTS_SQL = ", ".join(CANONICAL_VALIDATION_CONSTRAINTS)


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
class PrivateAppPlan:
    """One manifest app the shared catalog does not own, ready to register.

    Carries the whole `AppRecord` rather than a flattened projection because
    every field the private tables store is a field M1 already validated;
    re-listing them here would be a second place for the two to disagree.
    """

    record: AppRecord


@dataclass(frozen=True, slots=True)
class PublicationPrecheck:
    duplicate: bool
    components: tuple[ResolvedComponent, ...]
    private_apps: tuple[PrivateAppPlan, ...] = ()
    dataset_id: UUID | None = None
    #: Private apps the publication this manifest already resolves to holds.
    #: Only a duplicate sets it, because only a duplicate has a publication to
    #: read it from.
    published_private_app_total: int = 0
    #: True when an existing publication's manifest differs only in its
    #: license fields -- a bounded exception to `identity_conflict` (ticket 134).
    metadata_updated: bool = False

    @property
    def private_app_total(self) -> int:
        """How many of this manifest's apps are private, however that was learned.

        A fresh classification counts the plans it made. A duplicate has made
        none -- the short-circuit answers before any app is looked at -- so
        `len(private_apps)` would report a published dataset carrying private
        apps as carrying none. That number reaches an `ImportReport` and a
        durable receipt, and "no private apps" is an answer somebody acts on,
        so the duplicate branch counts the rows the publication actually has
        instead. Re-derived from `dataset_private_apps` rather than copied out
        of the earlier attempt row: the log answers from the aggregate, never
        from itself.
        """
        return (
            self.published_private_app_total
            if self.duplicate or self.metadata_updated
            else len(self.private_apps)
        )


def private_app_completeness_gap(
    record: AppRecord, declared_digests: frozenset[str]
) -> str | None:
    """Name the field that stops this unknown app being registrable, or None.

    M1 already refuses an app with no `install_lines`, without a 40-hex
    `source_commit`, without a dump contract while stateful, or sharing an
    identity with another app in the same manifest. This is what is left that
    only the publisher can see, and each check names a field the corpus survey
    found absent (proof `116-harbor-dataset-import.md:126-129`). Nothing is
    filled in: a gap is a refusal, and a curator supplies the real value.

    An empty `tools` list is *not* a gap: resources-only MCP servers are
    legitimate, and the destructive-tool review applies to the tools an app
    declares. V1 requires the key to be present, so an empty list is a stated
    fact rather than a missing field.
    """
    definition = record.definition
    if definition.is_stateful and definition.seed_data_digest is None:
        return "seed_data_digest"
    if (
        definition.seed_data_digest is not None
        and definition.seed_data_digest not in declared_digests
    ):
        return "seed_data_digest_undeclared"
    return None


class PublicationRefused(RuntimeError):
    """A terminal state reached before any byte or row was written.

    `status` is the `ImportReport` status the caller reports; `kind` names the
    record the diagnostic is about. Both are carried on the exception rather
    than derived from `code` so a caller never has to maintain a second table
    mapping one to the other.

    `detail` is the one place a refusal may say something the code alone does
    not, and it is only ever set from values this module derived -- a field
    name or a validated digest. `unsupported_app_definition` in particular is
    raised from four unrelated states, and a curator who has to guess which
    one has to re-run the import to find out.
    """

    def __init__(
        self,
        code: str,
        *,
        status: Literal["refused", "unsupported"] = "refused",
        kind: Literal[
            "dataset", "task", "app", "storage", "database", "run"
        ] = "dataset",
        detail: str | None = None,
    ) -> None:
        self.code = code
        self.status = status
        self.kind = kind
        self.detail = detail
        super().__init__(code)


async def _advisory_lock(session: AsyncSession, identity: str) -> None:
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:identity, 0))"),
        {"identity": identity},
    )


def _legacy_content_hash(validated: ValidatedDatasetImport) -> str:
    """The `datasets.content_hash` this publication's legacy projection takes.

    Computed with the same `dataset_content_hash` the legacy ingest path uses,
    over the same manifest entries, because the whole point is to collide with
    a row that path may already have written.
    """
    return dataset_content_hash(
        ManifestEntry(task.record.harbor_name, task.record.bundle_digest)
        for task in validated.tasks
    )


def _taxonomy_evidence_expectations(
    validated: ValidatedDatasetImport,
) -> dict[str, tuple[str, str]]:
    """Collect the evidence fingerprints expected by the admitted report."""
    dataset = validated.manifest.dataset
    expected: dict[str, tuple[str, str]] = {}
    for task in validated.tasks:
        if isinstance(task, ValidatedSparseTask):
            digest = task.taxonomy_digest
            if digest is None:
                raise TaxonomyEvidenceError("taxonomy_evidence_missing")
        else:
            digest = taxonomy_evidence_expectation(task.record, task.snapshot, dataset)
        expected[task.record.harbor_name] = (task.record.source_task_id, digest)
    return expected


async def lock_publication_identity(
    session: AsyncSession, name: str, version: str, kind: str, value: str
) -> None:
    """Take the lock every writer of one publication row decides and writes under."""
    await _advisory_lock(session, f"ge:dataset:{name}:{version}:{kind}:{value}")


async def _lock_publication_identities(
    session: AsyncSession, validated: ValidatedDatasetImport
) -> None:
    """Take every lock this publication needs, in one deterministic order."""
    dataset = validated.manifest.dataset
    revision = dataset.source_revision
    await _advisory_lock(session, f"ge:dataset-name:{dataset.name}")
    await lock_publication_identity(
        session, dataset.name, dataset.version, revision.kind, revision.value
    )
    # The legacy suite key is a second identity this publication occupies, and
    # a different one: `datasets` is unique on `(name, version, content_hash)`
    # with NULLS NOT DISTINCT, so two imports at different `source_revision`s
    # over the same task set collide there while their canonical identities do
    # not. Domain-separated and taken here so both classifications happen under
    # locks, and always in this position so the order stays deterministic.
    await _advisory_lock(
        session,
        f"ge:legacy-dataset:{dataset.name}:{dataset.version}"
        f":{_legacy_content_hash(validated)}",
    )
    identities = []
    for task in validated.tasks:
        org, separator, name = task.record.harbor_name.partition("/")
        if separator != "/" or not org or not name:
            raise PublicationRefused("task_identity_conflict", kind="task")
        identities.append((org, name))
    await lock_task_identities(session, identities)
    for entry in sorted(validated.components, key=lambda value: value.record.identity):
        await _advisory_lock(session, f"ge:component:{entry.record.identity}")


async def _mark_publication_current(session: AsyncSession, name: str) -> None:
    """Align `is_current` for *name* with `created_at DESC, dataset_id DESC`."""
    # Review note: `dataset_filters.current_publication_ids()` stays out of scope here
    # so direct-insert REST test fixtures and rollout reads keep working; matching its
    # `created_at DESC, dataset_id DESC` order under the name lock preserves parity.
    from ge_api.services.publication_ranking import (
        reconcile_publication_current_for_name,
    )

    await reconcile_publication_current_for_name(session, name)


async def _resolve_app_locked(
    session: AsyncSession,
    record: AppRecord,
    declared_digests: frozenset[str],
) -> ResolvedComponent | PrivateAppPlan:
    """Bind one manifest app to a reviewed component, or plan it as private.

    The first question is ownership of the *name*, asked with no version,
    review-state, or component predicate: `catalog_apps.slug` is globally
    unique (ticket 113), so a row at this slug means the shared catalog
    governs this app and the reviewed path is the only path. Anything else --
    an unapproved app, a superseded component, a drifted component name -- is
    a reviewed app in an unusable state, and letting it fall through to a
    private registration would be an import routing around a security review
    by declaring the bytes the reviewer refused.
    """
    catalog_owns_slug = await session.scalar(
        sa.select(sa.literal(True))
        .where(sa.exists().where(CatalogApp.slug == record.slug))
        .limit(1)
    )
    if not catalog_owns_slug:
        gap = private_app_completeness_gap(record, declared_digests)
        if gap is not None:
            # The gap is a field *name*, which is the whole reason it is safe
            # to put in a report: it says which declaration to fix without
            # echoing any value the manifest carried.
            raise PublicationRefused(
                "unsupported_app_definition",
                status="unsupported",
                kind="app",
                detail=f"incomplete private app definition: {gap}",
            )
        return PrivateAppPlan(record=record)
    candidates = (
        await session.execute(
            sa.select(RegistryComponent, CatalogApp)
            .join(CatalogApp, CatalogApp.app_id == RegistryComponent.app_id)
            .where(
                CatalogApp.slug == record.slug,
                CatalogApp.version == record.version,
                # Ticket 113's binding: the component names the app's slug
                # and carries the app's version, not merely a foreign key
                # to it.
                RegistryComponent.name == record.slug,
                RegistryComponent.version == record.version,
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
        candidate for candidate in active if candidate.digest == record.component.digest
    ]
    if len(matching) != 1:
        raise PublicationRefused("reviewed_component_conflict", kind="app")
    component = matching[0]
    return ResolvedComponent(
        app_identity=record.identity,
        app_slug=record.slug,
        app_version=record.version,
        component_id=component.component_id,
        component_digest=component.digest,
        layer_manifest_digest=record.component.layer_manifest_digest,
    )


#: The one pair `_classify_locked` may accept differing on an otherwise
#: byte-identical manifest (ticket 134) -- neutralised before comparison.
_LICENSE_FIELDS_NEUTRAL = {"license_expression": "UNKNOWN", "license_source": None}


async def _resolve_source_published_at(
    session: AsyncSession,
    name: str,
    source_published_at: datetime | None,
    source_published_at_source: str | None = None,
    source_published_at_kind: str | None = None,
) -> tuple[datetime | None, str | None, str | None]:
    """Return the manifest's date and provenance, or the earliest dated sibling's."""
    if source_published_at is not None:
        return (
            source_published_at,
            source_published_at_source,
            source_published_at_kind,
        )
    row = (
        await session.execute(
            sa.select(
                CanonicalDatasetPublication.source_published_at,
                CanonicalDatasetPublication.source_published_at_source,
                CanonicalDatasetPublication.source_published_at_kind,
            )
            .where(
                CanonicalDatasetPublication.name == name,
                CanonicalDatasetPublication.source_published_at.is_not(None),
            )
            .order_by(
                CanonicalDatasetPublication.source_published_at.asc(),
                CanonicalDatasetPublication.source_published_at_kind.is_(None).asc(),
                CanonicalDatasetPublication.created_at.asc(),
            )
            .limit(1)
        )
    ).one_or_none()
    if row is None:
        return (None, None, None)
    return (row[0], row[1], row[2])


async def _classify_license_diff(
    storage: ObjectStorage,
    publication: CanonicalDatasetPublication,
    incoming: HarborDatasetManifestV1,
) -> Literal["conflict", "duplicate", "backfill"]:
    """Classify a manifest whose digest differs from the stored one (ticket 134).
    Reads the row's `license_expression`; backfill never rewrites `manifest_digest`."""
    try:
        stored_bytes = await storage.get_prefix(
            publication.manifest_digest, MAX_LAYER_MANIFEST_BYTES + 1
        )
        if len(stored_bytes) > MAX_LAYER_MANIFEST_BYTES:
            return "conflict"
        stored = HarborDatasetManifestV1.model_validate_json(stored_bytes)
    except Exception:
        return "conflict"
    stored_neutral = stored.model_copy(
        update={
            "provenance": stored.provenance.model_copy(update=_LICENSE_FIELDS_NEUTRAL)
        }
    )
    # Keep neutralizing an incoming date when the stored manifest was dateless
    # and the row already holds a date: existing published rows store
    # time-of-day timestamps while curated manifests carry midnight UTC, so
    # rejecting date mismatches here would break re-imports of dated versions.
    date_neutral: dict[str, object] = {}
    if (
        stored.provenance.source_published_at is None
        and publication.source_published_at is not None
    ):
        date_neutral = {
            "source_published_at": None,
            "source_published_at_source": None,
            "source_published_at_kind": None,
        }
    elif (
        stored.provenance.source_published_at is not None
        and stored.provenance.source_published_at_source is None
        and stored.provenance.source_published_at_kind is None
        and incoming.provenance.source_published_at
        == stored.provenance.source_published_at
    ):
        date_neutral = {
            "source_published_at_source": None,
            "source_published_at_kind": None,
        }
    incoming_neutral = incoming.model_copy(
        update={
            "provenance": incoming.provenance.model_copy(
                update={**_LICENSE_FIELDS_NEUTRAL, **date_neutral}
            )
        }
    )
    if stored_neutral != incoming_neutral:
        return "conflict"
    provenance = incoming.provenance
    if (
        publication.license_expression == provenance.license_expression
        and publication.license_source == provenance.license_source
    ):
        return "duplicate"  # the exact backfill already applied -- a no-op
    if (
        publication.license_expression != "UNKNOWN"
        or provenance.license_expression == "UNKNOWN"
    ):
        return "conflict"
    return "backfill"


async def _classify_locked(
    session: AsyncSession, validated: ValidatedDatasetImport, storage: ObjectStorage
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
            # Counted here rather than left at zero because the answer travels:
            # it reaches the caller's report and the durable receipt, and both
            # are read by somebody who cannot re-run the import to check. The
            # count is a property of the publication this manifest resolves
            # to, taken under the locks that make the resolution stable.
            published_private = await session.scalar(
                sa.select(sa.func.count())
                .select_from(DatasetPrivateApp)
                .where(DatasetPrivateApp.dataset_id == publication.dataset_id)
            )
            return PublicationPrecheck(
                duplicate=True,
                components=(),
                dataset_id=publication.dataset_id,
                published_private_app_total=published_private or 0,
            )
        outcome = await _classify_license_diff(storage, publication, validated.manifest)
        if outcome == "conflict":
            raise PublicationRefused("identity_conflict")
        published_private = await session.scalar(
            sa.select(sa.func.count())
            .select_from(DatasetPrivateApp)
            .where(DatasetPrivateApp.dataset_id == publication.dataset_id)
        )
        if outcome == "duplicate":
            return PublicationPrecheck(
                duplicate=True,
                components=(),
                dataset_id=publication.dataset_id,
                published_private_app_total=published_private or 0,
            )
        return PublicationPrecheck(
            duplicate=False,
            components=(),
            dataset_id=publication.dataset_id,
            published_private_app_total=published_private or 0,
            metadata_updated=True,
        )

    # No canonical publication owns this four-part identity, so any legacy
    # `datasets` row already holding the suite key belongs to something else --
    # an older legacy ingest, or the same task set published at a different
    # `source_revision`. Either way `_publish_locked`'s INSERT would be the
    # first thing to find out, after a full upload. Refusing here is the same
    # answer, two phases earlier and without the bytes.
    legacy = await session.scalar(
        sa.select(Dataset.dataset_id).where(
            Dataset.name == dataset.name,
            Dataset.version == dataset.version,
            Dataset.content_hash == _legacy_content_hash(validated),
        )
    )
    if legacy is not None:
        raise PublicationRefused("identity_conflict")

    names = [task.record.harbor_name.partition("/")[::2] for task in validated.tasks]
    archives = {
        (row.org, row.name, row.digest): row.archive_digest
        for row in await session.execute(
            sa.select(
                TaskRow.org, TaskRow.name, TaskRow.digest, TaskRow.archive_digest
            ).where(
                in_arrays(
                    (TaskRow.org, TaskRow.name),
                    text_array(org for org, _ in names),
                    text_array(name for _, name in names),
                )
            )
        )
    }
    for task, (org, name) in zip(validated.tasks, names, strict=True):
        indexed = (org, name, task.record.bundle_digest)
        if archives.get(indexed, task.record.bundle_manifest_digest) != (
            task.record.bundle_manifest_digest
        ):
            raise PublicationRefused("task_identity_conflict", kind="task")

    # Derived once rather than per app: it is a property of the manifest, and
    # asking each app to rebuild it would make the gate's cost quadratic in a
    # dataset's app count for an answer that cannot change between iterations.
    declared_digests = frozenset(item.digest for item in validated.manifest.objects)
    resolved: list[ResolvedComponent] = []
    private: list[PrivateAppPlan] = []
    for entry in sorted(validated.components, key=lambda value: value.record.identity):
        binding = await _resolve_app_locked(session, entry.record, declared_digests)
        if isinstance(binding, PrivateAppPlan):
            private.append(binding)
        else:
            resolved.append(binding)
    return PublicationPrecheck(
        duplicate=False, components=tuple(resolved), private_apps=tuple(private)
    )


#: What the manifest object is stored as. A content type rather than a bare
#: blob so a store browsed by hand says what the bytes are, and so a future
#: reader can select manifests without consulting the relational side.
MANIFEST_CONTENT_TYPE = "application/vnd.ge.harbor-dataset-manifest.v1+json"


@dataclass(frozen=True, slots=True)
class UploadedComponent:
    """One component tree in CAS, filed under the app identity that named it.

    Keyed on identity rather than on a `ResolvedComponent` because reviewed
    and private apps upload through the same call and differ only in which
    table their binding lands in. A receipt that knew which kind it was would
    be carrying a distinction the upload phase does not make.
    """

    app_identity: str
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


async def _write_private_apps(
    session: AsyncSession,
    dataset_id: UUID,
    plans: tuple[PrivateAppPlan, ...],
    uploaded_by_identity: dict[str, UploadedComponent],
    created_by: str,
) -> None:
    """Project each unknown app exactly as the manifest declared it.

    Every value is copied, none is derived: `is_destructive` in particular is
    imported as stated and never inferred from a tool's name, because a guess
    that happened to be right would still have skipped the review M3 ruling 3
    requires. The layer digest comes from the upload receipt rather than the
    manifest, so what the row promises is what storage confirmed.

    Nothing here has a visibility to set. These tables carry no scope column
    and no foreign key into the shared catalog, so an import cannot publish
    into `catalog_apps` by filling a field in wrong -- the only place these
    rows are reachable from is the one dataset that owns them.

    Credentials are written by name, requirement, and third-party flag. There
    is no column for a value and this loop has nothing to put in one: M1's
    `AppCredential` closes the model at the other end of the seam, so a value
    has nowhere to be between the manifest and the row.
    """
    for plan in plans:
        record = plan.record
        definition = record.definition
        session.add(
            DatasetPrivateApp(
                dataset_id=dataset_id,
                app_identity=record.identity,
                app_slug=record.slug,
                app_version=record.version,
                component_path=record.component.path,
                component_digest=record.component.digest,
                layer_manifest_digest=uploaded_by_identity[
                    record.identity
                ].layer_manifest_digest,
                name=definition.name,
                description=definition.description,
                source_repo_url=definition.source_repo_url,
                source_commit=definition.source_commit,
                license_expression=definition.license_expression,
                transport=definition.transport,
                command=definition.command,
                args=list(definition.args),
                url=definition.url,
                image_ref=definition.image_ref,
                install_lines=list(definition.install_lines),
                is_stateful=definition.is_stateful,
                seed_data_digest=definition.seed_data_digest,
                state_dump_command=definition.state_dump_command,
                state_dump_path=definition.state_dump_path,
                created_by=created_by,
            )
        )
    # Flushed before the children and the binding: neither declares an ORM
    # relationship to the app, so the unit of work has only table-level
    # foreign keys to sort by -- the same ordering hazard M2 hit between the
    # publication and its components.
    await session.flush()
    for plan in plans:
        record = plan.record
        for tool in record.definition.tools:
            session.add(
                DatasetPrivateAppTool(
                    dataset_id=dataset_id,
                    app_identity=record.identity,
                    name=tool.name,
                    description=tool.description,
                    is_destructive=tool.is_destructive,
                )
            )
        for credential in record.definition.credentials:
            session.add(
                DatasetPrivateAppCredential(
                    dataset_id=dataset_id,
                    app_identity=record.identity,
                    env_var=credential.env_var,
                    description=credential.description,
                    required=credential.required,
                    third_party_api=credential.third_party_api,
                )
            )
        session.add(
            CanonicalDatasetPrivateComponent(
                dataset_id=dataset_id,
                app_identity=record.identity,
                app_slug=record.slug,
                app_version=record.version,
                component_digest=record.component.digest,
                layer_manifest_digest=uploaded_by_identity[
                    record.identity
                ].layer_manifest_digest,
            )
        )
    await session.flush()


@dataclass(frozen=True, slots=True)
class ImportAttemptRecord:
    """One durable attempt, read back from Postgres.

    A projection rather than the ORM row so a reader of the import log holds
    the same four-part `dataset_identity` an `ImportReport` carries, instead
    of the four nullable columns it is stored as. The row is the thing that
    outlives the process; this is the shape everything reading it agrees on.
    """

    attempt_id: UUID
    manifest_digest: str
    status: str
    format_version: str | None
    dataset_identity: DatasetIdentity | None
    dataset_id: UUID | None
    task_total: int
    app_total: int
    private_app_total: int
    diagnostics: tuple[dict[str, str], ...]
    created_by: str
    created_at: datetime


def _record_attempt(
    session: AsyncSession,
    report: ImportReport,
    dataset_id: UUID | None,
    created_by: str,
) -> None:
    """Add the receipt for one terminal report to the caller's transaction.

    Takes a session rather than opening one, so an accepted publication and
    the row saying it was accepted share a commit: there is no window in which
    the dataset exists and its receipt does not, and a rollback takes both.
    The refusal paths call this inside their own short transaction for the
    same reason -- the row is the terminal state, not a note about it.

    `diagnostics` is projected field by field into a closed four-key object
    rather than dumped from the dataclass. That is what keeps the column to
    codes and field names: a future diagnostic carrying a path, a provider
    URL, or a credential value would have to be added here to reach the row,
    which is a diff a reviewer sees.
    """
    identity = report.dataset_identity
    session.add(
        ImportAttempt(
            manifest_digest=report.manifest_digest,
            status=report.status,
            format_version=report.format_version,
            dataset_name=None if identity is None else identity[0],
            dataset_version=None if identity is None else identity[1],
            source_revision_kind=None if identity is None else identity[2],
            source_revision_value=None if identity is None else identity[3],
            dataset_id=dataset_id,
            task_total=report.task_total,
            app_total=report.app_total,
            private_app_total=report.private_app_total,
            diagnostics=[
                {
                    "code": item.code,
                    "record_kind": item.record_kind,
                    "record_identity": item.record_identity,
                    "detail": item.detail,
                }
                for item in report.diagnostics
            ],
            created_by=created_by,
            # `clock_timestamp()` rather than the column's `now()` default.
            # `now()` is transaction *start* time, so two attempts recorded in
            # one transaction share it exactly and "oldest first" collapses
            # onto the random `attempt_id` tiebreak -- the log stops having an
            # order at the one moment it is asked for the prior result. The
            # ordering is a contract this module publishes; it should not
            # depend on how a caller happened to arrange its transactions.
            created_at=sa.func.clock_timestamp(),
        )
    )


def _attempt_identity(row: ImportAttempt) -> DatasetIdentity | None:
    """The four-part identity a recorded attempt observed, or `None`.

    Asserted rather than defaulted. `identity_all_or_nothing` makes a row with
    some identity components set and others NULL unrepresentable, so the three
    `is not None` checks here can only fail if that CHECK has stopped holding.
    Defaulting the missing halves to `""` -- which is what this did -- would
    hand the caller an identity tuple no manifest could produce, silently, at
    the one surface whose job is to be readable *instead of* the report the
    process no longer has. A plausible-looking answer is the worse failure
    mode: an absent identity reads as absent, an empty version reads as a
    version.
    """
    if row.dataset_name is None:
        return None
    assert row.dataset_version is not None
    assert row.source_revision_kind is not None
    assert row.source_revision_value is not None
    return (
        row.dataset_name,
        row.dataset_version,
        row.source_revision_kind,
        row.source_revision_value,
    )


async def read_run_publication_id(
    session: AsyncSession,
    run_id: UUID,
    manifest_digest: str,
) -> UUID | None:
    """Match a run's committed link to its receipt, including license-only changes."""
    run = DatasetPipelineRun
    receipt = (
        sa.select(ImportAttempt.attempt_id)
        .where(
            ImportAttempt.manifest_digest == manifest_digest,
            ImportAttempt.dataset_id == run.publication_dataset_id,
            ImportAttempt.created_by == run.requested_by,
            ImportAttempt.status.in_(("accepted", "duplicate")),
        )
        .exists()
    )
    return await session.scalar(
        sa.select(run.publication_dataset_id).where(
            run.run_id == run_id,
            run.manifest_digest == manifest_digest,
            run.publication_dataset_id.is_not(None),
            receipt,
        )
    )


async def read_import_attempts(
    session: AsyncSession, manifest_digest: str
) -> tuple[ImportAttemptRecord, ...]:
    """Every terminal outcome recorded for one manifest, oldest first.

    Chronology comes from `created_at`, which `_record_attempt` sets from
    `clock_timestamp()` so that it means when the attempt ended rather than
    when its transaction began. `attempt_id` is only a tiebreak, and a random
    one: it makes the order *total* -- two rows sharing a microsecond come
    back in the same sequence on every read -- but it says nothing about which
    of them happened first. Without it "the prior result" would be whichever
    row the planner happened to emit, which is a different answer on a
    different plan.
    """
    rows = await session.scalars(
        sa.select(ImportAttempt)
        .where(ImportAttempt.manifest_digest == manifest_digest)
        .order_by(ImportAttempt.created_at, ImportAttempt.attempt_id)
    )
    return tuple(
        ImportAttemptRecord(
            attempt_id=row.attempt_id,
            manifest_digest=row.manifest_digest,
            status=row.status,
            format_version=row.format_version,
            dataset_identity=_attempt_identity(row),
            dataset_id=row.dataset_id,
            task_total=row.task_total,
            app_total=row.app_total,
            private_app_total=row.private_app_total,
            diagnostics=tuple(row.diagnostics),
            created_by=row.created_by,
            created_at=row.created_at,
        )
        for row in rows
    )


def _first_publication_error(
    group: BaseExceptionGroup[BaseException],
) -> BaseException:
    """The exception to re-raise from a cancelled upload or presence-check `TaskGroup`.

    `PublicationRefused` first when the group holds one: it is the domain
    refusal callers handle, and a transient neighbour must not be allowed to
    stand in front of it. Otherwise the first non-cancellation error, so the
    cause is returned rather than one of its consequences.
    """
    flattened: list[BaseException] = []

    def walk(error: BaseException) -> None:
        if isinstance(error, BaseExceptionGroup):
            for nested in error.exceptions:
                walk(nested)
        else:
            flattened.append(error)

    walk(group)
    for error in flattened:
        if isinstance(error, PublicationRefused):
            return error
    for error in flattened:
        if not isinstance(error, asyncio.CancelledError):
            return error
    return flattened[0] if flattened else group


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
        taxonomy_report: Mapping[str, object] | None = None,
        taxonomy_report_digest: str | None = None,
        allow_legacy_unclassified: bool = False,
        run_id: UUID | None = None,
    ) -> None:
        """Bind publication to a pipeline run; omit for run-less callers."""
        self._principal = principal
        self._storage = storage
        self._session_scope = session_scope
        self._run_id = run_id
        if (taxonomy_report is None) != (taxonomy_report_digest is None):
            raise ValueError("taxonomy report and digest must be provided together")
        if taxonomy_report is None and not allow_legacy_unclassified:
            raise ValueError("controlled taxonomy report is required")
        self._taxonomy_report = taxonomy_report
        self._taxonomy_report_digest = taxonomy_report_digest
        #: Whether `publish` was ever entered on this publisher. Every report
        #: `publish` returns is recorded before it returns, so this is how a
        #: caller tells a report the publisher has already made durable from
        #: one the importer refused on its own -- which is the same question
        #: as "did the manifest ever get past validation", asked of the object
        #: that knows rather than inferred from the report's shape. An
        #: importer-stage refusal after the identity is parsed looks exactly
        #: like a publication refusal, so the shape cannot answer it.
        self.publish_reached = False

    async def _check_run_unfinished(self, session: AsyncSession) -> None:
        """Fail fast on an absent or finished run without taking the commit fence."""
        if self._run_id is None:
            return
        run = DatasetPipelineRun
        result = await session.execute(
            sa.select(run.run_id, run.finished_at).where(
                run.run_id == self._run_id, run.status != "cancel_requested"
            )
        )
        row = result.one_or_none()
        if row is None or row.finished_at is not None:
            raise PublicationRefused("publication_run_finished", kind="run")

    async def _link_run(
        self, session: AsyncSession, report: ImportReport, dataset_id: UUID | None
    ) -> None:
        """Commit the run link last, together with the canonical rows and receipt."""
        if self._run_id is None:
            return
        if dataset_id is None:
            raise PublicationRefused("publication_conflict", kind="run")
        await self._check_run_unfinished(session)
        fence = partial(
            self._take_run_write_fence,
            manifest_digest=report.manifest_digest,
            dataset_id=dataset_id,
        )
        if session.sync_session.in_nested_transaction():
            await fence(session)
        else:
            schedule_run_write_fence(session, fence)

    async def _take_run_write_fence(
        self, session: AsyncSession, *, manifest_digest: str, dataset_id: UUID
    ) -> None:
        """Abort on cancellation or an incompatible publication."""
        await session.flush()
        run = DatasetPipelineRun
        linked = await session.scalar(
            sa.update(run)
            .where(
                run.run_id == self._run_id,
                run.requested_by == self._principal.user_id,
                run.finished_at.is_(None),
                run.status != "cancel_requested",
                run.manifest_digest == manifest_digest,
                sa.or_(
                    run.publication_dataset_id.is_(None),
                    run.publication_dataset_id == dataset_id,
                ),
            )
            .values(publication_dataset_id=dataset_id)
            .returning(run.run_id)
            .execution_options(synchronize_session=False)
        )
        if linked is None:
            await self._check_run_unfinished(session)
            raise PublicationRefused("publication_conflict", kind="run")

    async def precheck(self, validated: ValidatedDatasetImport) -> PublicationPrecheck:
        """Classify this import under the publication's own locks, writing nothing.

        The same `lock_timeout` as the publication transaction, and for the
        same reason: this phase takes the identical dataset, legacy, task, and
        component keys, so a concurrent publication holding them would park
        `ge-ingest dataset` here indefinitely with no output and nothing to
        distinguish a wait from a hang. A bounded wait surfaces as a driver
        error the operator can retry.
        """
        if self._taxonomy_report is not None:
            try:
                expectations = await asyncio.to_thread(
                    _taxonomy_evidence_expectations, validated
                )
                require_controlled_taxonomy_evidence(
                    self._taxonomy_report,
                    expectations,
                )
            except (ControlledTaxonomyReportInvalid, TaxonomyEvidenceError) as exc:
                raise PublicationRefused(
                    "taxonomy_report_invalid", kind="task"
                ) from exc
        async with self._session_scope() as session:
            await session.execute(sa.text("SET LOCAL lock_timeout = '30s'"))
            await self._check_run_unfinished(session)
            await _lock_publication_identities(session, validated)
            return await _classify_locked(session, validated, self._storage)

    async def _transfer_inventory(
        self, validated: ValidatedDatasetImport, *, only: set[str] | None = None
    ) -> dict[str, StoredObject]:
        """Send each declared digest once, including task and component layer files."""
        source = validated.source
        if (
            source is None
            or self._run_id is None
            or not isinstance(self._storage, InventoryStorage)
        ):
            raise InventoryConflict("registered upload source unavailable")
        storage = self._storage
        inventory = UploadInventory(
            storage, self._session_scope, validated.manifest_digest, run_id=self._run_id
        )
        objects = {
            record.digest: record
            for record in validated.manifest.objects
            if (
                record.digest in only
                if only is not None
                else record.digest not in validated.carried_digests
            )
        }
        sizes = {key: record.size_bytes for key, record in objects.items()}
        if only is None or validated.manifest_digest in only:
            sizes[validated.manifest_digest] = len(validated.manifest_bytes)

        async def send(key: str) -> StoredObject:
            """Treat the envelope header as an independent upload too."""
            if key == validated.manifest_digest:
                return await storage.put_bytes(
                    validated.manifest_bytes, content_type=MANIFEST_CONTENT_TYPE
                )
            return await source.upload(storage, objects[key])

        return await transfer_objects(inventory, sizes, send)

    async def upload(
        self,
        validated: ValidatedDatasetImport,
        precheck: PublicationPrecheck,
    ) -> UploadedDataset:
        """Transfer registered sources by digest. Legacy imports upload whole trees.
        Both paths return checked receipts in deterministic order."""
        del precheck
        transferred: dict[str, StoredObject] = {}
        if validated.source is not None:
            transferred = await self._transfer_inventory(validated)
            transferred.pop(validated.manifest_digest)
        else:
            manifest_receipt = await self._storage.put_bytes(
                validated.manifest_bytes,
                content_type=MANIFEST_CONTENT_TYPE,
            )
            _require_receipt(manifest_receipt.digest, validated.manifest_digest)
            if manifest_receipt.size_bytes != len(validated.manifest_bytes):
                raise PublicationRefused("publication_conflict", kind="storage")
        prepared_tasks: list[PreparedBundle] = []
        dataset_metadata = validated.manifest.dataset.model_dump(mode="python")
        layers = (
            {item.digest: item for item in validated.manifest.objects}
            if validated.sparse or validated.source is not None
            else {}
        )
        for task in validated.tasks:
            if isinstance(task, ValidatedSparseTask):
                layer = layers[task.record.bundle_manifest_digest]
                prepared = PreparedBundle(
                    metadata=task.metadata,
                    digest=task.record.bundle_digest,
                    stored=StoredObject(
                        digest=layer.digest,
                        size_bytes=layer.size_bytes,
                        content_type=CONTENT_TYPE,
                    ),
                    catalog_dataset_id=validated.manifest.dataset.name,
                )
            else:
                prepared = await prepare_bundle(
                    self._storage,
                    task.snapshot,
                    layered=True,
                    dataset=dataset_metadata,
                    dataset_id=validated.manifest.dataset.name,
                )
            _require_receipt(prepared.digest, task.record.bundle_digest)
            _require_receipt(
                prepared.archive_digest, task.record.bundle_manifest_digest
            )
            prepared_tasks.append(prepared)
        uploaded_components: list[UploadedComponent] = []
        for entry in sorted(
            validated.components, key=lambda item: item.record.identity
        ):
            layer_digest = entry.record.component.layer_manifest_digest
            if entry.snapshot is not None:
                component_receipt = await self._storage.put_dir_layered(entry.snapshot)
                _require_receipt(component_receipt.digest, layer_digest)
            elif (
                layer_digest not in transferred
                and layer_digest not in validated.carried_digests
            ):
                raise InventoryConflict("missing component receipt")
            uploaded_components.append(
                UploadedComponent(
                    app_identity=entry.record.identity,
                    layer_manifest_digest=layer_digest,
                )
            )
        ordered_objects = sorted(
            validated.objects, key=lambda value: value.record.digest
        )
        uploaded_objects = list(transferred.values())
        if ordered_objects:
            try:
                uploaded_objects = await upload_ordered(
                    ordered_objects,
                    self._upload_one_object,
                    self._storage.upload_concurrency,
                )
            except BaseExceptionGroup as group_error:
                # publish() turns PublicationRefused into an ImportReport.
                raise _first_publication_error(group_error) from group_error
        return UploadedDataset(
            tuple(prepared_tasks), tuple(uploaded_components), tuple(uploaded_objects)
        )

    async def _upload_one_object(self, item: ValidatedObjectSnapshot) -> StoredObject:
        """Check the receipt against the manifest before counting the file."""
        receipt = await self._storage.put_file(
            item.snapshot,
            expected_digest=item.record.digest,
            content_type=item.record.content_type,
        )
        _require_receipt(receipt.digest, item.record.digest)
        if receipt.size_bytes != item.record.size_bytes:
            raise PublicationRefused("publication_conflict", kind="storage")
        file_done()
        return receipt

    async def _require_uploaded_inventory(
        self, validated: ValidatedDatasetImport, uploaded: UploadedDataset
    ) -> None:
        """Prove fresh receipts and carried layers before taking publication locks."""
        if validated.source is None:
            await self._require_declared_objects_present(validated)
            return
        manifest = validated.manifest
        remaining = {
            row.digest: row.size_bytes
            for row in manifest.objects
            if row.digest not in validated.carried_digests
        }
        for receipt in uploaded.objects:
            if remaining.pop(receipt.digest, None) != receipt.size_bytes:
                raise InventoryConflict(
                    f"unexpected upload receipt for {receipt.digest}"
                )
        if remaining:
            raise DeferredUploads(set(remaining))
        await self._check_inventory(validated, repair=False)

    async def _check_inventory(
        self, validated: ValidatedDatasetImport, *, repair: bool
    ) -> None:
        """For a duplicate or license update, repair only missing dependencies."""
        if self._run_id is None or not isinstance(self._storage, InventoryStorage):
            raise InventoryConflict("registered upload storage unavailable")
        manifest = validated.manifest
        inventory = UploadInventory(
            self._storage,
            self._session_scope,
            validated.manifest_digest,
            run_id=self._run_id,
        )
        if repair:
            await inventory.declare(self._run_id, manifest)
        dataset = manifest.dataset
        start_pass(
            "declared_objects_check",
            f"{dataset.name}@{dataset.version}",
            files=len(manifest.objects) + 1,
        )
        try:
            size = len(validated.manifest_bytes)
            pending = await inventory.outstanding(manifest, header_size=size)
            if repair and pending:
                async with watch_upload(
                    self._run_id,
                    validated.manifest_digest,
                    len(pending),
                    self._session_scope,
                ) as progress:
                    start_pass(
                        "object_upload",
                        f"{dataset.name}@{dataset.version}",
                        files=len(pending),
                        on_files=progress,
                    )
                    await self._transfer_inventory(validated, only=pending)
                start_pass(
                    "declared_objects_check",
                    f"{dataset.name}@{dataset.version}",
                    files=len(manifest.objects) + 1,
                )
                pending = await inventory.outstanding(manifest, header_size=size)
        except FileNotFoundError as exc:
            raise OSError("object disappeared during publication verification") from exc
        except CorruptObject as exc:
            raise InventoryConflict(str(exc)) from exc
        file_done(len(manifest.objects) + 1 - len(pending))
        if pending:
            raise DeferredUploads(pending)
        end_pass()

    async def _require_declared_objects_present(
        self, validated: ValidatedDatasetImport
    ) -> None:
        """Check the declared inventory and verify every carried sparse object."""
        objects = validated.manifest.objects
        digests = [record.digest for record in objects]
        dataset = validated.manifest.dataset
        start_pass(
            "declared_objects_check",
            f"{dataset.name}@{dataset.version}",
            files=len(digests),
        )
        if validated.sparse or validated.source is not None:
            try:
                present = await self._check_sparse_objects(validated)
            except (CorruptObject, FileNotFoundError, IsADirectoryError) as exc:
                raise PublicationRefused(
                    "publication_conflict", kind="storage"
                ) from exc
        else:
            present = await self._storage.all_exist(digests)
        if not present:
            raise PublicationRefused("publication_conflict", kind="storage")
        end_pass()

    async def _check_sparse_objects(self, validated: ValidatedDatasetImport) -> bool:
        """Check inventory presence and size, then verify every carried digest."""
        sizes = {
            record.digest: record.size_bytes for record in validated.manifest.objects
        }
        carried = validated.carried_digests
        storage = self._storage
        if carried and isinstance(storage, GenerationVerifiedStorage):
            if not await verify_carried_generations(
                storage, self._session_scope, sizes, carried
            ):
                return False
            file_done(len(sizes))
            return True
        if not await storage.all_exist(list(sizes), expected_sizes=sizes):
            return False
        if not carried:
            return True
        if not isinstance(storage, FileIdentityStorage):
            return False
        carried_sizes = {digest: sizes[digest] for digest in sorted(carried)}
        identities = await storage.object_identities(carried_sizes)
        if identities is None:
            return False
        for digest, size in carried_sizes.items():
            await verify_reader(
                partial(storage.open_reader, digest, expected_size=size)
            )
        return await storage.object_identities(carried_sizes) == identities

    async def _publish_locked(
        self,
        session: AsyncSession,
        validated: ValidatedDatasetImport,
        uploaded: UploadedDataset,
        precheck: PublicationPrecheck,
    ) -> UUID:
        """Write the whole publication, or none of it.

        Order is forced by the foreign keys, not chosen: task rows exist before
        the memberships whose exact `(task_id, task_digest)` key points at them,
        and the legacy `datasets` row exists before the publication that shares
        its primary key. `task_count` is set from the membership the same loop
        writes, because `validate_canonical_dataset_membership()` compares the
        two and a count derived from anything else is a second source of truth.

        Flushes but never commits -- the `SessionScope` owns that edge. It forces
        only `CANONICAL_VALIDATION_CONSTRAINTS` immediate (then restores them
        deferred), running the membership and component-binding validators here
        while leaving commit-time settlement triggers deferred. Same rows either
        way; the difference is that a violation surfaces inside the publisher,
        where it can be attributed, instead of out of whatever statement happens
        to end the transaction. With M3 that now covers the two binding triggers
        as well: the disjointness of the reviewed and private component tables,
        and the rule that every app identity a task names binds exactly one of
        them.

        Takes the whole `PublicationPrecheck` rather than its reviewed half
        because the two halves are one decision. Handing this method only the
        `ResolvedComponent`s and expecting it to infer the rest from
        `validated.components` is what produced the `KeyError` on the first
        unknown app: whatever the classification decided has to arrive here
        intact rather than be re-derived.

        Returns the `dataset_id` it created, which is the only durable handle
        to this publication and the value an attempt row records against it.
        """
        manifest = validated.manifest
        from ge_api.services.canonical_task_counts import publication_trial_families
        from ge_api.services.publication_ranking import (
            publication_families_for_name,
            returned_fork_families,
        )

        # Every family this transaction locks, so the ingest locks them all first.
        member_families = {
            (item.metadata.org, item.metadata.name) for item in uploaded.tasks
        }
        prior_families = await publication_families_for_name(
            session, manifest.dataset.name, current_only=True
        )
        queued, run_families = await publication_trial_families(
            session, [item.digest for item in uploaded.tasks]
        )
        all_member_families = member_families | prior_families | queued
        fork_families = await returned_fork_families(session, all_member_families)
        try:
            results: list[IngestResult] = await index_prepared_bundles(
                session,
                self._principal,
                uploaded.tasks,
                provenance=TaskProvenance.BENCHMARK_REFERENCE,
                persist_taxonomy=True,
                member_families=all_member_families | fork_families | run_families,
            )
        except TaskIdentityInAuthoring as exc:
            # Review note (task orgs): `TaskOrgRefused` never lands here. Only an
            # admin publishes (the CLI and the dataset worker check first), and
            # `org_refusal` refuses no admin, so this stays the open-draft case.
            # Another writer holds an open new-task draft on this Harbor
            # identity. Only reachable here -- the preflight cannot see a
            # reservation the ingest path owns -- so it is a terminal
            # state discovered late, not a crash. The scope rolls the
            # transaction back on the way out.
            raise PublicationRefused("task_identity_conflict", kind="task") from exc
        taxonomy_changed: set[tuple[str, str]] = set()
        if self._taxonomy_report is not None:
            assert self._taxonomy_report_digest is not None
            try:
                await persist_controlled_taxonomy(
                    session,
                    tasks=[
                        (member.record.harbor_name, result.task)
                        for member, result in zip(validated.tasks, results, strict=True)
                    ],
                    report=self._taxonomy_report,
                    report_digest=self._taxonomy_report_digest,
                    mark_boards=False,
                    changed_families=taxonomy_changed,
                )
            except ControlledTaxonomyReportInvalid as exc:
                raise PublicationRefused(
                    "taxonomy_report_invalid", kind="task"
                ) from exc
        dataset = Dataset(
            name=manifest.dataset.name,
            org=manifest.dataset.name.partition("/")[0],
            version=manifest.dataset.version,
            description=manifest.dataset.description,
            content_hash=_legacy_content_hash(validated),
            task_count=len(validated.tasks),
            harbor_payload=manifest.dataset.model_dump(mode="json"),
        )
        session.add(dataset)
        await session.flush()
        revision = manifest.dataset.source_revision
        (
            source_published_at,
            source_published_at_source,
            source_published_at_kind,
        ) = await _resolve_source_published_at(
            session,
            manifest.dataset.name,
            manifest.provenance.source_published_at,
            manifest.provenance.source_published_at_source,
            manifest.provenance.source_published_at_kind,
        )
        session.add(
            CanonicalDatasetPublication(
                dataset_id=dataset.dataset_id,
                name=manifest.dataset.name,
                version=manifest.dataset.version,
                source_revision_kind=revision.kind,
                source_revision_value=revision.value,
                manifest_digest=validated.manifest_digest,
                manifest_format=manifest.format_version,
                converter_name=manifest.converter.name,
                converter_version=manifest.converter.version,
                converter_source_commit=manifest.converter.source_commit,
                converter_mapping_digest=manifest.converter.mapping_digest,
                harbor_version=manifest.harbor.version,
                harbor_source_commit=manifest.harbor.source_commit,
                source_upstream=manifest.provenance.upstream,
                source_digest=manifest.provenance.source_digest,
                source_published_at=source_published_at,
                source_published_at_source=source_published_at_source,
                source_published_at_kind=source_published_at_kind,
                license_expression=manifest.provenance.license_expression,
                license_source=manifest.provenance.license_source,
                notices=list(manifest.provenance.notices),
                created_by=self._principal.user_id,
                is_current=False,
            )
        )
        # Flushed before its children rather than with them: neither child
        # declares an ORM relationship to the publication, so the unit of work
        # has only table-level foreign keys to sort by and has been observed
        # emitting the component INSERT first -- a foreign-key violation on a
        # row order that is otherwise entirely correct.
        await session.flush()
        uploaded_by_identity = {item.app_identity: item for item in uploaded.components}
        resolved_by_identity = {item.app_identity: item for item in precheck.components}
        for item in validated.components:
            # An app the classification planned privately is absent here by
            # design, not by omission: it binds through `_write_private_apps`
            # below, and reaching into this map for it is precisely the bug
            # that made the first two-app publication raise `KeyError`.
            if item.record.identity not in resolved_by_identity:
                continue
            component = resolved_by_identity[item.record.identity]
            uploaded_component = uploaded_by_identity[item.record.identity]
            session.add(
                CanonicalDatasetComponent(
                    dataset_id=dataset.dataset_id,
                    app_identity=item.record.identity,
                    app_slug=item.record.slug,
                    app_version=item.record.version,
                    component_id=component.component_id,
                    component_digest=component.component_digest,
                    layer_manifest_digest=uploaded_component.layer_manifest_digest,
                )
            )
        # Written before the memberships, so every row a task's
        # `app_identities` will be checked against exists before the
        # membership that references it.
        await session.flush()
        await _write_private_apps(
            session,
            dataset.dataset_id,
            precheck.private_apps,
            uploaded_by_identity,
            self._principal.user_id,
        )
        for member, result in zip(validated.tasks, results, strict=True):
            record = member.record
            session.add(
                CanonicalDatasetTask(
                    dataset_id=dataset.dataset_id,
                    ordinal=record.ordinal,
                    source_task_id=record.source_task_id,
                    harbor_name=record.harbor_name,
                    bundle_path=record.bundle_path,
                    task_id=result.task.task_id,
                    task_digest=record.bundle_digest,
                    bundle_manifest_digest=record.bundle_manifest_digest,
                    step_count=record.topology.step_count,
                    verifier_environment_mode=record.topology.verifier_environment_mode,
                    environment_type=record.topology.environment_type,
                    criterion_count=record.topology.criterion_count,
                    dimensions=list(record.topology.dimensions),
                    app_identities=list(record.app_identities),
                )
            )
        await session.flush()
        await session.execute(
            sa.text(f"SET CONSTRAINTS {_CANONICAL_CONSTRAINTS_SQL} IMMEDIATE")
        )
        await session.execute(
            sa.text(f"SET CONSTRAINTS {_CANONICAL_CONSTRAINTS_SQL} DEFERRED")
        )
        # Lock new, prior-current, and contributing fork families in one sorted pass
        # before projection so crossed publishes and run completions cannot deadlock.
        from ge_api.services.canonical_task_counts import (
            lock_canonical_members,
            refresh_canonical_task_counts,
        )
        from ge_api.services.lock_order import lock_families

        await lock_canonical_members(
            session,
            families=all_member_families | fork_families,
            dataset_ids=[dataset.dataset_id],
        )
        await lock_families(session, all_member_families | fork_families)
        mark_dataset_round_registry(session, dataset.dataset_id)
        taxonomy_owners: set[UUID] = set()
        if taxonomy_changed:
            from ge_api.services.analyze_stats import (
                family_owners,
                with_returned_parents,
            )

            taxonomy_owners = {
                owner
                for _, owner in await family_owners(
                    session, await with_returned_parents(session, taxonomy_changed)
                )
            }
        all_owners = {dataset.dataset_id, *taxonomy_owners}

        async def _mark_publish_boards() -> None:
            """Lock dataset and relabeled taxonomy owners sorted before any mark."""
            if taxonomy_changed:
                from ge_api.services.analyze_rebuild import request_rebuilds
                from ge_api.services.analyze_stats import (
                    lock_family_owners,
                    mark_family_boards,
                )
                from ge_api.services.lock_order import PLAN_OWNERS

                previous = session.info.get(PLAN_OWNERS)
                session.info[PLAN_OWNERS] = {dataset.dataset_id, *(previous or ())}
                try:
                    await lock_family_owners(session, taxonomy_changed)
                finally:
                    if previous is None:
                        session.info.pop(PLAN_OWNERS, None)
                    else:
                        session.info[PLAN_OWNERS] = previous
            await mark_dataset_boards(session, dataset.dataset_id)
            if taxonomy_changed and (
                marked := await mark_family_boards(session, taxonomy_changed)
            ):
                request_rebuilds(session, marked, cause="taxonomy")

        # The task inserts queued their family; it is projected before any mark.
        await project_then_mark(session, _mark_publish_boards, owners=all_owners)
        # A publication can become any listed fork's nearest source, which pages name.
        await refresh_listings(session, sa.true())
        from ge_api.services.publication_ranking import refresh_publication_run_counts

        await refresh_publication_run_counts(session, dataset_ids=[dataset.dataset_id])
        await refresh_canonical_task_counts(session, dataset_ids=[dataset.dataset_id])
        await _mark_publication_current(session, manifest.dataset.name)
        return dataset.dataset_id

    async def _update_license_locked(
        self,
        session: AsyncSession,
        validated: ValidatedDatasetImport,
        dataset_id: UUID,
    ) -> UUID:
        """Update only the license columns (ticket 134).
        `manifest_digest` stays put: `run_groups.py` folds it into cohort identity."""
        publication = await session.get(CanonicalDatasetPublication, dataset_id)
        if publication is None:  # pragma: no cover -- classified under this lock
            raise PublicationRefused("identity_conflict")
        provenance = validated.manifest.provenance
        publication.license_expression = provenance.license_expression
        publication.license_source = provenance.license_source
        await session.flush()
        return publication.dataset_id

    async def _publish_license_update(
        self, validated: ValidatedDatasetImport
    ) -> ImportReport:
        """License-only diff path (ticket 134): upload just the new manifest, then
        re-classify under the final lock before touching the row."""
        if validated.source is None:
            manifest_receipt = await self._storage.put_bytes(
                validated.manifest_bytes, content_type=MANIFEST_CONTENT_TYPE
            )
            _require_receipt(manifest_receipt.digest, validated.manifest_digest)
        async with self._session_scope() as session:
            await session.execute(sa.text("SET LOCAL lock_timeout = '30s'"))
            await _lock_publication_identities(session, validated)
            final = await _classify_locked(session, validated, self._storage)
            if final.duplicate:
                dataset_id = final.dataset_id
                status: Literal["accepted", "duplicate", "refused", "unsupported"] = (
                    "duplicate"
                )
                diagnostic = None
            elif final.metadata_updated and final.dataset_id is not None:
                dataset_id = await self._update_license_locked(
                    session, validated, final.dataset_id
                )
                status = "accepted"
                dataset = validated.manifest.dataset
                diagnostic = ImportDiagnostic(
                    code="license_metadata_updated",
                    record_kind="dataset",
                    record_identity=f"{dataset.name}@{dataset.version}",
                    detail=(
                        "license_expression/license_source updated in place; "
                        f"incoming manifest {validated.manifest_digest}"
                    ),
                )
            else:  # pragma: no cover -- see _classify_locked's identity guarantee
                raise PublicationRefused("identity_conflict")
            report = self._report(
                validated,
                status,
                diagnostic,
                private_app_total=final.private_app_total,
            )
            _record_attempt(session, report, dataset_id, self._principal.user_id)
            await session.flush()
            await self._link_run(session, report, dataset_id)
        return report

    def _report(
        self,
        validated: ValidatedDatasetImport,
        status: Literal["accepted", "duplicate", "refused", "unsupported"],
        diagnostic: ImportDiagnostic | None = None,
        private_app_total: int = 0,
    ) -> ImportReport:
        dataset = validated.manifest.dataset
        revision = dataset.source_revision
        return ImportReport(
            status=status,
            manifest_digest=validated.manifest_digest,
            format_version=validated.manifest.format_version,
            dataset_identity=(
                dataset.name,
                dataset.version,
                revision.kind,
                revision.value,
            ),
            task_total=len(validated.tasks),
            app_total=len(validated.components),
            diagnostics=() if diagnostic is None else (diagnostic,),
            private_app_total=private_app_total,
        )

    async def record_terminal(
        self, report: ImportReport, dataset_id: UUID | None = None
    ) -> ImportReport:
        """Record a terminal state that happened outside a publication.

        Its own short transaction, and the report is returned only after that
        transaction commits. Fail-closed on purpose: a refusal whose receipt
        could not be written is not a refusal an operator can read back later,
        and a caller told "refused" with nothing durable behind it has been
        given the one answer 116-C5 exists to prevent.

        Public because the importer refuses before it ever reaches a
        publisher -- a digest mismatch, an unsupported format version, a
        manifest that fails schema validation -- and those refusals are just
        as terminal. The importer holds no session and must not acquire one:
        it is the same code a dry run runs, and a dry run that opened a
        connection would make "verifies without writing" a claim about intent
        rather than about reach. So the caller that owns the write path hands
        the report here instead. `dataset_id` defaults to None because a
        refusal decided before publication has no dataset to point at.
        """
        async with self._session_scope() as session:
            _record_attempt(session, report, dataset_id, self._principal.user_id)
            if self._run_id is not None and report.status == "duplicate":
                await session.flush()
                await self._link_run(session, report, dataset_id)
        return report

    async def publish(self, validated: ValidatedDatasetImport) -> ImportReport:
        """Preflight, upload, then one transaction that writes everything.

        The duplicate short-circuit is before the upload rather than after it
        because an exact replay of a published dataset should cost nothing:
        the bytes are already content-addressed in CAS and the rows are already
        there, so re-uploading them would be work whose only effect is to
        rewrite what it read.

        The preflight's answer is advisory, not final. Its locks end with its
        own transaction, so the publication transaction re-takes the same keys
        in the same order and re-runs the same classification; a changed answer
        the second time is the real one. Canonical publication happens inside that
        second transaction, which is why a failure anywhere in it leaves no
        publication at all -- only content-addressed bytes in CAS, which the
        retry would write again identically.

        That re-run is what stands between a race and a silent private
        registration. An app whose reviewed component landed in the catalog
        between the two phases is classified again here, under this
        transaction's locks, and comes back as the reviewed binding or as the
        conflict its state deserves. The plan the preflight handed back is
        never the plan that gets written.

        **Every terminal report is durable before it is returned.** An
        accepted publication records its receipt inside the same transaction
        that wrote it, so the two commit or roll back together. Everything
        else -- the duplicate short-circuit and every refusal -- records in a
        short transaction of its own, because there is no publication for it
        to ride on and the row is the terminal state rather than a note about
        one. Nothing is recorded for a failure that propagates: an import that
        raised is a retry, not an outcome, and a row describing it would sit
        in an append-only log looking exactly like a terminal state nobody can
        act on.
        """
        self.publish_reached = True
        try:
            initial = await self.precheck(validated)
            dataset = validated.manifest.dataset
            name = f"{dataset.name}@{dataset.version}"
            try:
                if initial.duplicate or initial.metadata_updated:
                    if validated.source is not None:
                        await self._check_inventory(validated, repair=True)
                    elif validated.sparse:
                        await self._require_declared_objects_present(validated)
                if initial.duplicate:
                    return await self.record_terminal(
                        self._report(
                            validated,
                            "duplicate",
                            private_app_total=initial.private_app_total,
                        ),
                        initial.dataset_id,
                    )
                if initial.metadata_updated:
                    return await self._publish_license_update(validated)
                files = len(validated.objects)
                if validated.source is not None:
                    files = (
                        len(validated.manifest.objects)
                        - len(validated.carried_digests)
                        + 1
                    )
                elif not validated.sparse:
                    files += tree_file_total(validated.manifest)
                async with AsyncExitStack() as stack:
                    if self._run_id is not None and isinstance(
                        self._storage, InventoryStorage
                    ):
                        inventory = UploadInventory(
                            self._storage,
                            self._session_scope,
                            validated.manifest_digest,
                            run_id=self._run_id,
                        )
                        if validated.source is not None:
                            await inventory.declare(self._run_id, validated.manifest)
                        else:
                            await stack.enter_async_context(
                                inventory.recording(self._run_id, validated.manifest)
                            )
                    on_files = await stack.enter_async_context(
                        watch_upload(
                            self._run_id,
                            validated.manifest_digest,
                            files,
                            self._session_scope,
                        )
                    )
                    start_pass("object_upload", name, files=files, on_files=on_files)
                    uploaded = await self.upload(validated, initial)
                await self._require_uploaded_inventory(validated, uploaded)
            except InventoryConflict as exc:
                # Keep adapter paths and URLs out of the receipt.
                key = str(exc).rpartition(" ")[2]
                detail = "upload inventory conflict"
                if key == validated.manifest_digest or any(
                    row.digest == key for row in validated.manifest.objects
                ):
                    detail = f"upload inventory conflict for {key}"
                raise PublicationRefused(
                    "publication_conflict", kind="storage", detail=detail
                ) from exc
            async with self._session_scope() as session:
                await session.execute(sa.text("SET LOCAL lock_timeout = '30s'"))
                await _lock_publication_identities(session, validated)
                final = await _classify_locked(session, validated, self._storage)
                diagnostic = None
                if final.duplicate:
                    dataset_id = final.dataset_id
                    status: Literal[
                        "accepted", "duplicate", "refused", "unsupported"
                    ] = "duplicate"
                elif final.metadata_updated and final.dataset_id is not None:
                    # A concurrent UNKNOWN publication landed after precheck: apply
                    # the same in-place backfill, never a second insert (ticket 134).
                    dataset_id = await self._update_license_locked(
                        session, validated, final.dataset_id
                    )
                    status = "accepted"
                    dataset = validated.manifest.dataset
                    diagnostic = ImportDiagnostic(
                        code="license_metadata_updated",
                        record_kind="dataset",
                        record_identity=f"{dataset.name}@{dataset.version}",
                        detail=(
                            "license_expression/license_source updated in place; "
                            f"incoming manifest {validated.manifest_digest}"
                        ),
                    )
                else:
                    dataset_id = await self._publish_locked(
                        session, validated, uploaded, final
                    )
                    status = "accepted"
                report = self._report(
                    validated,
                    status,
                    diagnostic,
                    private_app_total=final.private_app_total,
                )
                _record_attempt(session, report, dataset_id, self._principal.user_id)
                await session.flush()
                await self._link_run(session, report, dataset_id)
            return report
        except asyncio.CancelledError:
            raise
        except PublicationRefused as exc:
            # The only place a refusal returns, so every one of them --
            # precheck, upload receipt, the late `TaskIdentityInAuthoring` --
            # reaches exactly one durable write. A second write inside
            # `_publish_locked` would be a second row for one report.
            return await self.record_terminal(
                self._report(
                    validated,
                    exc.status,
                    ImportDiagnostic(
                        code=exc.code,
                        record_kind=exc.kind,
                        record_identity=exc.kind,
                        detail=exc.detail or f"dataset publication refused: {exc.code}",
                    ),
                ),
                None,
            )
