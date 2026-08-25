"""Category B -- the app catalog, component registry, and MCP intake
(SPEC 5.3, 5.4, 8.4).

**Where the array/child-table line falls.** Category B says no jsonb, and that
rule is about not recreating `world_settings`. It is not an argument against
Postgres arrays, which are typed, constrainable, and indexable. The line used
here:

* **Child table** when the value is joined, filtered from the other direction,
  or carries attributes of its own -- domains, tools, credentials.
* **`text[]` column** when the value is an ordered opaque scalar list that is
  only ever read back whole -- `args`, `install_lines`. Those are rendered into
  a Dockerfile in order and nothing ever queries into them; a child table with
  a position column would buy no integrity and cost real ergonomics.

An `AppDefinition` carries enough to generate *both* the
`[[environment.mcp_servers]]` entry and the Dockerfile install lines, which is
why transport, command, and image are explicit columns rather than free text.

Apps live inside the agent container, never as sidecars (D9). `is_stateful` and
`state_dump_command` exist because of the constraint on the other side: a
separate verifier container sees only copied artifacts, so a task that grades
application state must dump it to an artifact path first (SPEC 5.2a).
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp, created_at, digest_check, pg_enum
from ge_core.models.catalog import (
    ComponentKind,
    ContractVerbStatus,
    ImageBuildStatus,
    ImageDigestSource,
    ImageOrigin,
    McpSourceKind,
    McpTransport,
    SecurityReviewState,
)


class CatalogApp(Base):
    """A curated application in the catalog."""

    __tablename__ = "catalog_apps"
    __table_args__ = (
        sa.UniqueConstraint("slug", "version"),
        digest_check("seed_data_digest"),
        # stdio needs something to execute; a URL transport needs somewhere to
        # reach. An app that declares neither cannot be started, and finding
        # that out at trial time wastes a metered run.
        sa.CheckConstraint(
            "(transport = 'stdio' AND command IS NOT NULL) "
            "OR (transport <> 'stdio' AND url IS NOT NULL)",
            name="transport_has_endpoint",
        ),
        # A stateful app that cannot dump its state cannot be graded by a
        # separate verifier -- it would pass review and then fail every task
        # that tried to use it.
        sa.CheckConstraint(
            "NOT is_stateful OR state_dump_command IS NOT NULL",
            name="stateful_app_dumps_state",
        ),
    )

    app_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    #: Stable id used inside task bundles and image cache keys. Unique on its
    #: own so `tasks.app_slugs` and `rfq_required_apps` can reference it.
    slug: Mapped[str] = mapped_column(sa.Text, nullable=False, unique=True)
    name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    description: Mapped[str | None] = mapped_column(sa.Text)
    version: Mapped[str] = mapped_column(sa.Text, nullable=False)

    # --- provenance: we rebuild from source, never promote a supplied binary --
    source_repo_url: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: Pinned. A new upstream release re-enters review (SPEC 5.4).
    source_commit: Mapped[str] = mapped_column(sa.Text, nullable=False)
    license: Mapped[str] = mapped_column(sa.Text, nullable=False)
    license_allows_commercial_redistribution: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )

    # --- how it runs, mirroring [[environment.mcp_servers]] ---------------
    transport: Mapped[McpTransport] = mapped_column(
        pg_enum(McpTransport, "mcp_transport"),
        nullable=False,
        default=McpTransport.STDIO,
    )
    command: Mapped[str | None] = mapped_column(sa.Text)
    args: Mapped[list[str]] = mapped_column(
        ARRAY(sa.Text), nullable=False, server_default="{}"
    )
    #: localhost inside the container for sse / streamable-http. Never a remote
    #: host: an app the agent reaches over the network is a sidecar wearing a
    #: different hat (D9).
    url: Mapped[str | None] = mapped_column(sa.Text)
    #: Prebuilt layer, which is what keeps image builds fast for popular
    #: combinations.
    image_ref: Mapped[str | None] = mapped_column(sa.Text)
    install_lines: Mapped[list[str]] = mapped_column(
        ARRAY(sa.Text), nullable=False, server_default="{}"
    )

    # --- state, which is what makes an app gradeable ----------------------
    is_stateful: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    seed_data_digest: Mapped[str | None] = mapped_column(sa.Text)
    state_dump_command: Mapped[str | None] = mapped_column(sa.Text)
    state_dump_path: Mapped[str | None] = mapped_column(sa.Text)

    review_state: Mapped[SecurityReviewState] = mapped_column(
        pg_enum(SecurityReviewState, "security_review_state"),
        nullable=False,
        default=SecurityReviewState.SUBMITTED,
        index=True,
    )
    reviewed_by: Mapped[str | None] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="SET NULL")
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(Timestamp)
    submitted_by: Mapped[str | None] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = created_at()


class CatalogAppDomain(Base):
    __tablename__ = "catalog_app_domains"

    app_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("catalog_apps.app_id", ondelete="CASCADE"),
        primary_key=True,
    )
    domain: Mapped[str] = mapped_column(sa.Text, primary_key=True, index=True)


class CatalogAppTool(Base):
    """One tool the app's MCP server exposes.

    Recorded at review time, not discovered at run time: the manual read of the
    tool surface for destructive or exfiltrating capability is a review step,
    and it needs something durable to point at afterwards.
    """

    __tablename__ = "catalog_app_tools"

    app_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("catalog_apps.app_id", ondelete="CASCADE"),
        primary_key=True,
    )
    name: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    description: Mapped[str | None] = mapped_column(sa.Text)
    is_destructive: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false(), index=True
    )


class CatalogAppCredential(Base):
    """A secret the app needs at run time.

    Declared, never stored. The platform prompts and injects per run, so a
    contributor's key never enters an image and never becomes ours to leak.
    """

    __tablename__ = "catalog_app_credentials"

    app_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("catalog_apps.app_id", ondelete="CASCADE"),
        primary_key=True,
    )
    env_var: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    description: Mapped[str | None] = mapped_column(sa.Text)
    required: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.true()
    )
    #: True when grading depends on a live third-party API. Such tasks are
    #: inherently less reproducible and are flagged at submission (SPEC 5.4).
    third_party_api: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )


class RegistryComponent(Base):
    """A published, versioned, content-hashed component (SPEC 8.4).

    One publishing flow for all four kinds. It deliberately does *not* embed a
    per-kind manifest blob: kind-specific content is content-addressed in
    object storage and referenced by digest, which keeps this table normalized
    while letting each kind's manifest evolve on its own schedule.
    """

    __tablename__ = "registry_components"
    __table_args__ = (
        sa.UniqueConstraint("org", "name", "version"),
        # Referenced by `CanonicalDatasetComponent`'s exact FK: a canonical
        # binding pins a component by id *and* digest, so the pair has to be
        # a real, checkable key on this side rather than an id alone.
        sa.UniqueConstraint(
            "component_id", "digest", name="uq_registry_components_id_digest"
        ),
        digest_check("digest"),
        sa.CheckConstraint(
            "NOT is_paid OR price_usd_cents IS NOT NULL",
            name="paid_component_has_price",
        ),
        sa.CheckConstraint(
            "price_usd_cents IS NULL OR price_usd_cents >= 0",
            name="price_non_negative",
        ),
        sa.CheckConstraint(
            "kind <> 'catalog_app' OR app_id IS NOT NULL",
            name="catalog_app_has_app",
        ),
    )

    component_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    kind: Mapped[ComponentKind] = mapped_column(
        pg_enum(ComponentKind, "component_kind"), nullable=False, index=True
    )
    org: Mapped[str] = mapped_column(sa.Text, nullable=False, index=True)
    name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    version: Mapped[str] = mapped_column(sa.Text, nullable=False)
    digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    publisher_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    app_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("catalog_apps.app_id", ondelete="SET NULL")
    )
    description: Mapped[str | None] = mapped_column(sa.Text)
    license: Mapped[str | None] = mapped_column(sa.Text)
    is_paid: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    price_usd_cents: Mapped[int | None] = mapped_column(sa.BigInteger)
    review_state: Mapped[SecurityReviewState] = mapped_column(
        pg_enum(SecurityReviewState, "security_review_state"),
        nullable=False,
        default=SecurityReviewState.SUBMITTED,
        index=True,
    )
    superseded_by_component_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("registry_components.component_id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = created_at()


class McpIntake(Base):
    """A contributed MCP server working through the SPEC 5.4 two-stage flow.

    `task_scoped` is a terminal, legal state -- not an unreviewed backlog item.
    A server pinned to a commit and built into one task's image needs no review
    because the blast radius is a task that contributor already controls, and
    the image is reproducible from the pin. Review is the price of becoming
    available to *everyone else*.

    Each review step from SPEC 5.4 is its own column rather than a free-text
    note, so "what has actually been checked" is queryable and a promotion that
    skipped the CVE scan is visible rather than buried in prose.

    `ge_core` has no model for this record; the columns are read off SPEC 5.4
    directly. See the report note on the gap.
    """

    __tablename__ = "mcp_intake"
    __table_args__ = (
        sa.CheckConstraint(
            "scope <> 'task_scoped' OR task_id IS NOT NULL",
            name="task_scoped_intake_has_task",
        ),
        # We never promote a contributor-supplied binary: an approved catalog
        # entry must point at an image we rebuilt from the pinned commit.
        sa.CheckConstraint(
            "review_state <> 'approved' OR signed_image_ref IS NOT NULL",
            name="approved_intake_has_signed_image",
        ),
        sa.UniqueConstraint("repo_url", "source_commit", "scope"),
    )

    intake_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    submitted_by: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    repo_url: Mapped[str] = mapped_column(sa.Text, nullable=False)
    source_commit: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: "task_scoped" (stage 1) or "catalog" (stage 2). A plain text column
    #: rather than an enum because `ge_core` does not define one and inventing
    #: a second vocabulary for a two-valued field is not worth a migration.
    scope: Mapped[str] = mapped_column(sa.Text, nullable=False, default="task_scoped")
    task_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("tasks.task_id", ondelete="CASCADE")
    )
    review_state: Mapped[SecurityReviewState] = mapped_column(
        pg_enum(SecurityReviewState, "security_review_state"),
        nullable=False,
        default=SecurityReviewState.TASK_SCOPED,
        index=True,
    )
    reviewer_id: Mapped[str | None] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="SET NULL")
    )

    # --- the SPEC 5.4 checklist, one column per check ---------------------
    dependency_scan_passed: Mapped[bool | None] = mapped_column(sa.Boolean)
    secrets_scan_passed: Mapped[bool | None] = mapped_column(sa.Boolean)
    license_check_passed: Mapped[bool | None] = mapped_column(sa.Boolean)
    declared_egress_matches_actual: Mapped[bool | None] = mapped_column(sa.Boolean)
    tool_surface_reviewed: Mapped[bool | None] = mapped_column(sa.Boolean)
    filesystem_scope_notes: Mapped[str | None] = mapped_column(sa.Text)
    review_notes: Mapped[str | None] = mapped_column(sa.Text)

    #: Set on approval: the image *we* built from the pinned commit.
    signed_image_ref: Mapped[str | None] = mapped_column(sa.Text)
    promoted_app_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("catalog_apps.app_id", ondelete="SET NULL")
    )
    submitted_at: Mapped[datetime] = created_at()
    decided_at: Mapped[datetime | None] = mapped_column(Timestamp)


class EnvironmentImage(Base):
    """One container image a task declares, pinned to the bytes it resolved to.

    SPEC 5.3e: the apex conversion builds **one** 5.42 GB agent image shared by
    all 480 tasks, and varies per task by staging the bundle's own
    `environment/` directory at container start. So a bundle names an image it
    does not contain, and a package that carries only `tasks/` cannot be run by
    whoever receives it.

    **One shared image *per corpus*, not one shared image.** The rule above is
    a property of a corpus, not of the index: every corpus converted after apex
    brings its own, every authoring session may compose one, and we build our
    own alongside both. `image_origin` is the column that keeps those three
    apart, and without it "which images must I ship to run this suite" and
    "which images are ours to patch when a CVE lands" are the same
    unanswerable grep.

    **The bytes are deliberately not ours to store.** This table records
    *identity and provenance only*; the image lives in a container registry.
    Twenty gigabytes per image in object storage would make the storage layer
    about images rather than about task content, and buy nothing a registry does
    not already do better.

    **Why the tag is not enough.** `apex-agents-env:0.2.0` is mutable -- the same
    string can name different bytes next month, which silently voids the
    reproducibility that digest-addressed bundles exist to provide. So the tag
    is resolved to a digest at ingest, and both are kept: the tag is what the
    task says, the digest is what it meant.

    **`registry_host` is the honest portability signal**, and it carries more
    weight here than it looks like it should. `digest_source` is meant to
    separate "pullable by anyone" from "a hash local to one laptop", but on a
    containerd image store `docker image inspect` reports the same sha256 in
    `RepoDigests[0]` and `.Id` for pulled and locally-built images alike
    (verified on Docker 29.6.2 against `postgres:16`). That defeats the obvious
    test. What still discriminates is the reference itself: a name with no
    registry component -- `apex-agents-env`, not `ghcr.io/org/apex-agents-env`
    -- was never pushed anywhere and cannot be obtained off the machine that
    built it. NULL here therefore means "this package is not yet portable",
    which is a finding worth surfacing rather than a field worth defaulting.
    """

    __tablename__ = "environment_images"
    __table_args__ = (
        # The identity is (reference, digest): the same tag resolved to
        # different bytes is a different image and must not overwrite the row
        # the earlier trials were run against.
        sa.UniqueConstraint("reference", "resolved_digest"),
        sa.Index("ix_environment_images_repository", "repository"),
        sa.CheckConstraint(
            "size_bytes IS NULL OR size_bytes >= 0", name="size_non_negative"
        ),
        # An image cannot be recorded as certified without a check behind it
        # (SPEC 5.3f, D16). In the database rather than in the service, because
        # the value of this rule is that it holds against a backfill, a psql
        # session, and a future writer that has not read `image_contract.py`.
        # NULL stays legal and means "never checked", which is what every row
        # written before certification existed honestly is.
        sa.CheckConstraint(
            "contract_ok IS NOT TRUE "
            "OR (contract_checked_at IS NOT NULL AND contract_version IS NOT NULL)",
            name="certified_has_a_check_behind_it",
        ),
        # Corpus attribution belongs only to images a corpus brought. A
        # `platform` image is one we build from `images/`, and a `composed` one
        # is built from a contributor's MCP selection -- neither can have been
        # introduced by a dataset manifest, so a dataset on either is not a
        # richer record, it is a false one. In the database because the column
        # is written by a migration backfill and by an ingest post-pass, and a
        # rule enforced only in the writer that happens to be reading this file
        # is not enforced.
        sa.CheckConstraint(
            "imported_from_dataset_id IS NULL OR image_origin = 'imported'",
            name="only_imported_images_have_a_corpus",
        ),
    )

    image_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    #: Exactly what `task.toml` declared, e.g. `apex-agents-env:0.2.0`.
    reference: Mapped[str] = mapped_column(sa.Text, nullable=False)
    repository: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: `latest` when the reference omitted one, matching docker's own default
    #: rather than storing NULL and re-deriving the rule at every read.
    tag: Mapped[str] = mapped_column(sa.Text, nullable=False, server_default="latest")
    #: NULL when the reference names no registry -- see the class docstring.
    registry_host: Mapped[str | None] = mapped_column(sa.Text, index=True)

    #: `sha256:<hex>`. NULL only when resolution failed entirely, which is
    #: recorded rather than fatal: an unresolvable image is a fact about the
    #: package, not a reason to abandon 480 tasks.
    resolved_digest: Mapped[str | None] = mapped_column(sa.Text)
    #: Defaulted at the server as well as in Python: a row inserted by a
    #: backfill or by psql must not be able to claim a resolution it never did.
    digest_source: Mapped[ImageDigestSource] = mapped_column(
        pg_enum(ImageDigestSource, "image_digest_source"),
        nullable=False,
        default=ImageDigestSource.UNRESOLVED,
        server_default=ImageDigestSource.UNRESOLVED.value,
        index=True,
    )
    size_bytes: Mapped[int | None] = mapped_column(sa.BigInteger)

    # --- lineage: whose image is this (SPEC 5.3e) -------------------------
    #: `imported` | `platform` | `composed`. **NOT NULL with no default of any
    #: kind**, unlike `digest_source` directly above it, and the difference is
    #: deliberate. `digest_source` can default because `unresolved` is the
    #: honest answer for a row nobody resolved -- the default *is* the fact.
    #: Origin has no such value: every image genuinely has an origin at the
    #: moment it is recorded, so a default would not be describing an unknown,
    #: it would be asserting a guess. Every insert path states which it is
    #: (`ImageCache(origin=...)`, `record_contract_check(origin=...)`), and a
    #: new one cannot be written without deciding, because there is no
    #: keyword to omit.
    image_origin: Mapped[ImageOrigin] = mapped_column(
        pg_enum(ImageOrigin, "image_origin"), nullable=False, index=True
    )
    #: The corpus manifest that brought this image in, for `imported` rows.
    #: **This points at one dataset *version*, not at "the apex corpus".**
    #: `datasets` is unique on `(name, content_hash)`, so regenerating a
    #: manifest writes a second row for the same corpus; what this FK records
    #: is the manifest version that *introduced* the image, which is the more
    #: precise fact and the one ingest can actually witness.
    #:
    #: NULL is legal on an imported row and means "came to us built, with no
    #: corpus behind it" -- an upstream base image, or one recorded by a
    #: contract check rather than by ingest. Required on nothing; see the
    #: `only_imported_images_have_a_corpus` constraint for what it forbids.
    #:
    #: This is the only path to the apex *grader*: it was interned via
    #: `extra_images` and no task declares it, so `task_environment_images` --
    #: the obvious answer to "what does this suite need" -- does not contain
    #: it. Without this column the grader is unreachable by any query.
    imported_from_dataset_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("datasets.dataset_id", ondelete="SET NULL"),
        index=True,
    )

    #: The build context that produces this image (SPEC 5.3e requirement 2), so
    #: it can be rebuilt from source rather than only pulled. One context builds
    #: several images here -- agent and grader come out of the same `build.sh`
    #: -- which is why this is a foreign key rather than a shared primary key.
    build_context_component_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("registry_components.component_id", ondelete="SET NULL"),
        index=True,
    )

    #: Where the resolution ran. A local image ID is only meaningful next to the
    #: hostname that produced it, and without this the row would assert an
    #: identity nobody can check.
    resolved_on_host: Mapped[str | None] = mapped_column(sa.Text)
    resolution_error: Mapped[str | None] = mapped_column(sa.Text)
    resolved_at: Mapped[datetime] = created_at()

    # --- the five-verb contract (SPEC 5.3f, D16) --------------------------
    # The columns above answer "which bytes is this"; these answer "can it run
    # a task". Nothing else here says anything about capability, which is how
    # an image missing `collect` could have been indexed, exported, and run
    # before anyone noticed that every task against it graded empty.
    #
    # All three are nullable and every pre-existing row stays uncertified. A
    # backfill would have had to invent a result it never measured, and the
    # ingest path deliberately does not certify: resolution runs over 480
    # tasks and certification starts containers.
    #: Which revision of the contract was checked. Stored rather than assumed,
    #: so a row certified under version 1 does not silently read as certified
    #: under version 2 once a sixth verb exists.
    contract_version: Mapped[str | None] = mapped_column(sa.Text)
    contract_checked_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: NULL means never checked, which is not the same as failed and must not
    #: be flattened into one. Per-verb detail lives in
    #: `environment_image_contract_checks`.
    contract_ok: Mapped[bool | None] = mapped_column(sa.Boolean, index=True)


class TaskEnvironmentImage(Base):
    """Which images a task version needs in order to run.

    This is the table that turns "what does this package require" from an
    inspection into a query -- the point of recording images at all. Exporting a
    suite becomes: select the bundles, join here, and hand over the image
    references alongside them.

    A join table rather than a column on `tasks` because the mapping is
    genuinely many-to-many and already 1:2 in principle: a task declares an
    agent image and may declare its own verifier image. `role` keeps them
    distinguishable, since "the image the agent ran in" and "the image that
    graded it" answer different questions and only one of them is what a
    contributor picks.
    """

    __tablename__ = "task_environment_images"

    task_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("tasks.task_id", ondelete="CASCADE"),
        primary_key=True,
    )
    image_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("environment_images.image_id", ondelete="CASCADE"),
        primary_key=True,
    )
    #: "agent" | "verifier". Free text rather than an enum: Harbor may grow a
    #: third phase, and a migration to record one is a poor trade against a
    #: string this table never branches on.
    role: Mapped[str] = mapped_column(sa.Text, primary_key=True, server_default="agent")


class EnvironmentImageContractCheck(Base):
    """One verb's result from the most recent contract check of one image.

    A child table rather than a jsonb blob, per category B: `verb` and `status`
    are both queried from this direction -- "which images fail `collect`" is the
    review question this table exists to answer, and it is a `WHERE`, not a
    `->>`.

    **Latest run only, by construction.** The primary key is `(image_id, verb)`,
    so re-checking an image replaces its rows instead of accumulating them.
    History would need a `check_run_id` and a different uniqueness rule, and
    nothing asks how an image did last month; what a reviewer asks is whether it
    is certified now. That is a deliberate trade and the migration says so.

    **Why `detail` is text and not structured.** The most valuable thing this
    table has ever held is a sentence: *"SILENT FAILURE: exited 0 having written
    nothing to an unwritable declared path."* Structuring that into codes would
    have meant enumerating failure modes before finding them, and the one that
    mattered was not on anybody's list.
    """

    __tablename__ = "environment_image_contract_checks"
    __table_args__ = (
        sa.Index("ix_environment_image_contract_checks_verb_status", "verb", "status"),
    )

    image_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("environment_images.image_id", ondelete="CASCADE"),
        primary_key=True,
    )
    #: `entrypoint` | `stage` | `mcp` | `collect` | `import`. Text rather than an
    #: enum: the verb set is the contract, and a sixth verb should be a version
    #: bump and a new row, not a type migration in the middle of a release.
    verb: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    status: Mapped[ContractVerbStatus] = mapped_column(
        pg_enum(ContractVerbStatus, "contract_verb_status"), nullable=False
    )
    #: Where the executable was found. Recorded because SPEC 5.3f renames the
    #: verbs per image family and every `task.toml` names them by absolute path,
    #: so this column is what a `task.toml` generator reads.
    verb_path: Mapped[str | None] = mapped_column(sa.Text)
    detail: Mapped[str | None] = mapped_column(sa.Text)
    checked_at: Mapped[datetime] = created_at()


class ImageBuildSpec(Base):
    """A composed image's requirement, as data, addressed by its content (018).

    A task's agent image used to be a hand-written Dockerfile: apex's is one
    file, eleven MCP servers baked in, 5.42 GB. That does not survive contact
    with the product -- a contributor who picks three MCPs should not wait on a
    human, and we should not accumulate one bespoke image per author. This row
    is what makes the build a *function of the selection* instead.

    **`spec_digest` is the identity and the cache key.** It is the sha256 of a
    canonical serialization of the selection (`services/image_spec.py`), and
    `tag` is derived from it. Two contributors selecting the same MCPs on the
    same base resolve to the same digest, so the second build is a lookup. The
    alternative is image count growing with task count, which is ticket 005's
    storage mistake one layer up.

    **Category B, no jsonb.** `system_packages` is a `text[]` for the same
    reason `AppDefinition.install_lines` is: an ordered opaque scalar list that
    is only ever read back whole and rendered into a Dockerfile in order.
    Nothing queries into it. The MCP selection is the opposite case -- "which
    specs pin this component" is a real question with a real answer -- so it is
    a child table.

    **R32 lives in `is_shareable`, and it is a generated column on purpose.** A
    composed image stays private until its author publishes it *and* the
    submission clears security review -- both conditions, never either. The
    review itself is P3 and undesigned, so nothing here implements it; what is
    implemented is that publication alone cannot make an image shareable. As a
    stored generated column the rule is not something an application path can
    forget, a backfill can bypass, or a `psql` session can set by hand: the only
    way to flip it is to satisfy both halves.
    """

    __tablename__ = "image_build_specs"
    __table_args__ = (
        digest_check("spec_digest"),
        digest_check("base_digest"),
        # A spec cannot claim it built something and not say what. The reverse
        # is deliberately allowed: a `failed` spec keeps its image row, because
        # a composed image that fails certification is evidence and deleting it
        # would leave the reviewer with a status and nothing to read.
        sa.CheckConstraint(
            "status <> 'built' OR built_image_id IS NOT NULL",
            name="built_spec_has_an_image",
        ),
        # Publishing an image that was never built is not a state anything
        # should be able to reach; it would put a row one review away from
        # shareable with no bytes behind it.
        sa.CheckConstraint(
            "published_at IS NULL OR status = 'built'",
            name="only_a_built_spec_is_published",
        ),
    )

    spec_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    #: `sha256:<hex>` over the canonical serialization of the selection. Unique:
    #: the same selection is the same spec, and a second row for it would mean
    #: the cache had two answers.
    spec_digest: Mapped[str] = mapped_column(sa.Text, nullable=False, unique=True)
    #: Which serialization produced the digest. Stored rather than assumed, so a
    #: digest taken under schema 1 does not read as one taken under schema 2.
    schema_version: Mapped[str] = mapped_column(sa.Text, nullable=False)

    #: What the spec named, e.g. `ge-minimal:0.1.0` ...
    base_reference: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: ... and the bytes it meant. Inside the digest preimage, so rebuilding the
    #: base changes the spec digest -- which is the correct and expensive
    #: answer, and the only one that is not the mutable-tag failure SPEC 5.3e
    #: exists to prevent, one layer up.
    base_digest: Mapped[str | None] = mapped_column(sa.Text)
    #: `ge-composed:<first 32 hex of spec_digest>`. Derived, stored so a query
    #: can find the image without re-deriving the truncation rule -- and never
    #: parsed back into a digest, so changing the rule cannot break lookups.
    tag: Mapped[str] = mapped_column(sa.Text, nullable=False, index=True)
    #: apt packages, unioned across the selection and sorted. See the class
    #: docstring for why this is an array rather than a table.
    system_packages: Mapped[list[str]] = mapped_column(
        ARRAY(sa.Text), nullable=False, server_default="{}"
    )

    status: Mapped[ImageBuildStatus] = mapped_column(
        pg_enum(ImageBuildStatus, "image_build_status"),
        nullable=False,
        default=ImageBuildStatus.PENDING,
        index=True,
    )
    #: The image this spec produced. Points at a row that may well have
    #: `contract_ok = false` -- see `built_spec_has_an_image`.
    built_image_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("environment_images.image_id", ondelete="SET NULL"),
        index=True,
    )
    #: Why `status` is `failed`, in the words the builder or the certifier used.
    build_error: Mapped[str | None] = mapped_column(sa.Text)

    #: The contributor whose selection this is. NULL for a platform-side
    #: composition; `composed` is the only origin with a person behind it,
    #: which is why R32 has anything to say about it at all.
    author_id: Mapped[str | None] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="SET NULL"), index=True
    )
    #: Half of R32. The author's own act.
    published_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: The other half. Reuses the SPEC 5.4 vocabulary rather than minting a
    #: second one: `task_scoped` is a terminal, legal state for an image built
    #: into one contributor's own container, and `approved` is the price of
    #: becoming available to everyone else.
    review_state: Mapped[SecurityReviewState] = mapped_column(
        pg_enum(SecurityReviewState, "security_review_state"),
        nullable=False,
        default=SecurityReviewState.TASK_SCOPED,
        index=True,
    )
    #: R32, enforced by Postgres rather than by whoever remembers it.
    is_shareable: Mapped[bool] = mapped_column(
        sa.Boolean,
        sa.Computed(
            "published_at IS NOT NULL AND review_state = 'approved'", persisted=True
        ),
        nullable=False,
        index=True,
    )

    created_at: Mapped[datetime] = created_at()
    built_at: Mapped[datetime | None] = mapped_column(Timestamp)


class ImageBuildSpecMcp(Base):
    """One MCP server in a build spec's selection, pinned to its source.

    A child table rather than an array because it is queried from this
    direction and the question is operational: *which composed images pin this
    component at this commit* is what a CVE in a contributor's MCP turns into,
    and it is a `WHERE`, not a `->>`.

    **`position` is the layer order, and it is derived, not chosen.** The
    builder sorts the selection by name before rendering the Dockerfile, so the
    same set of MCPs always produces the same layer sequence and docker's cache
    can reuse the prefix. Storing the position makes the built image's layout
    reconstructable from the row rather than only from re-running the sort.

    **Two source kinds, pinned differently, and both pin completely** (R4, R28).
    A catalog component is pinned by a content digest over its tree; a git
    component by a 40-character commit. Neither pin requires fetching anything,
    which is what lets `compose` answer "already built" from the digest without
    a clone.
    """

    __tablename__ = "image_build_spec_mcps"
    __table_args__ = (
        digest_check("content_digest"),
        sa.UniqueConstraint("spec_id", "position"),
        # A pin that does not pin is worse than no pin: it would let two
        # different byte sets share one spec digest, which is the one thing
        # content addressing exists to prevent.
        sa.CheckConstraint(
            "(source_kind = 'catalog' AND source_path IS NOT NULL "
            " AND content_digest IS NOT NULL) "
            "OR (source_kind = 'git' AND source_repo IS NOT NULL "
            " AND source_commit IS NOT NULL)",
            name="source_is_fully_pinned",
        ),
    )

    spec_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("image_build_specs.spec_id", ondelete="CASCADE"),
        primary_key=True,
    )
    #: The `mcp <name>` token, and the directory under `/opt/ge/mcp`. Part of
    #: the primary key: one name is one directory, so selecting it twice is not
    #: a richer selection, it is an overwrite.
    name: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    position: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    version: Mapped[str | None] = mapped_column(sa.Text)
    source_kind: Mapped[McpSourceKind] = mapped_column(
        pg_enum(McpSourceKind, "mcp_source_kind"), nullable=False, index=True
    )
    #: CATALOG: the component directory, and the digest of its tree.
    source_path: Mapped[str | None] = mapped_column(sa.Text)
    content_digest: Mapped[str | None] = mapped_column(sa.Text)
    #: GIT: the clone, the commit, and the subdirectory inside it (R28).
    source_repo: Mapped[str | None] = mapped_column(sa.Text, index=True)
    source_commit: Mapped[str | None] = mapped_column(sa.Text)
    source_subdir: Mapped[str | None] = mapped_column(sa.Text)
