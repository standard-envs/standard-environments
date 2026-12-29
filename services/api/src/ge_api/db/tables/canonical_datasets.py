"""Ticket 116 M2: the canonical publication of an imported dataset (SPEC 7.1).

A `Dataset` row is Harbor's `DatasetManifest`, and it says nothing about where
the tasks it names came from or whether the components they depend on are
components we have reviewed. `CanonicalDatasetPublication` is that extra
layer: it pins one dataset version to the exact upstream revision it was
converted from, the exact converter that did the conversion, and the licence
terms it was published under -- the provenance record SPEC's canonical-import
requirement (P1-116) asks for.

`CanonicalDatasetTask` and `CanonicalDatasetComponent` are its two children.
Both carry an *exact* foreign key -- `(task_id, task_digest)` and
`(component_id, component_digest)` -- rather than a bare id, because a
canonical publication claims not just "this task" but "this task, at these
exact bytes". An id alone would let the referenced row drift out from under
the publication without the publication ever noticing.

**Why membership and component binding are triggers, not CHECKs.** Both rules
are set-valued: "every task from 0 to task_count-1 is present, with no gaps"
and "this component is the one approved, non-superseded row for this app" are
statements about *other rows*, which a `CHECK` constraint -- evaluated against
one row in isolation -- cannot express. `CONSTRAINT TRIGGER ... DEFERRABLE
INITIALLY DEFERRED` is what lets a multi-row bulk insert build up an
incomplete-looking state mid-transaction and still be validated as a whole at
commit.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import PG_DIGEST_REGEX, Base, Timestamp, created_at, digest_check
from ge_api.services.dataset_source_metadata import SOURCE_PUBLISHED_AT_KINDS

_PUBLISHED_AT_KINDS_SQL = ",".join(repr(kind) for kind in SOURCE_PUBLISHED_AT_KINDS)


class DatasetCasGenerationProof(Base):
    """One GCS object generation whose live bytes were verified against SHA-256."""

    __tablename__ = "dataset_cas_generation_proofs"
    __table_args__ = (
        digest_check("digest"),
        sa.CheckConstraint("generation > 0", name="generation_positive"),
        sa.CheckConstraint("size_bytes >= 0", name="size_nonnegative"),
    )

    namespace: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    digest: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    generation: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True)
    size_bytes: Mapped[int] = mapped_column(sa.BigInteger)


class CanonicalDatasetPublication(Base):
    """The provenance record for one canonical publication of a dataset.

    Keyed by `dataset_id` itself (not a separate surrogate) because a
    publication *is* the canonical projection of exactly one legacy `datasets`
    row -- never zero, never two -- and a shared primary key is what makes
    that a fact the schema states rather than a convention someone follows.
    """

    __tablename__ = "canonical_dataset_publications"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("dataset_id", "name", "version"),
            ("datasets.dataset_id", "datasets.name", "datasets.version"),
            name="fk_canonical_publication_legacy_projection",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "name",
            "version",
            "source_revision_kind",
            "source_revision_value",
            name="uq_canonical_dataset_identity",
        ),
        sa.CheckConstraint(
            "source_revision_kind IN ('git_commit','release','sha256','opaque')",
            name="source_revision_kind_closed",
        ),
        sa.CheckConstraint(
            "manifest_format = 'ge.harbor-dataset-manifest/v1'",
            name="manifest_format_v1",
        ),
        sa.CheckConstraint(
            "length(name) > 0 AND length(version) > 0 "
            "AND length(source_revision_value) > 0 "
            "AND length(converter_name) > 0 AND length(converter_version) > 0 "
            "AND length(harbor_version) > 0 AND length(source_upstream) > 0 "
            "AND length(license_expression) > 0",
            # Named short rather than `canonical_publication_text_nonempty`:
            # the naming convention's `ck_canonical_dataset_publications_`
            # prefix is 33 bytes, and the full name must stay <= Postgres's
            # 63-byte identifier limit or the reflected name silently
            # truncates and diverges from what `Base.metadata` expects --
            # exactly the drift `test_schema_matches_models` exists to catch.
            name="publication_text_nonempty",
        ),
        sa.CheckConstraint(
            "source_upstream LIKE 'https://%' OR source_upstream LIKE 'urn:%'",
            name="source_upstream_absolute",
        ),
        sa.CheckConstraint(
            "(license_expression = 'UNKNOWN' AND license_source IS NULL) OR "
            "(license_expression <> 'UNKNOWN' AND "
            "(license_source LIKE 'https://%' OR license_source LIKE 'urn:%'))",
            name="license_source_coherent",
        ),
        sa.CheckConstraint(
            "converter_source_commit IS NULL "
            "OR converter_source_commit ~ '^[0-9a-f]{40}$'",
            name="converter_commit_shape",
        ),
        sa.CheckConstraint(
            "harbor_source_commit IS NULL OR harbor_source_commit ~ '^[0-9a-f]{40}$'",
            name="harbor_commit_shape",
        ),
        digest_check("manifest_digest"),
        # Not `digest_check("converter_mapping_digest")`: that helper's
        # default `{column}_format` name is too long for the 63-byte
        # identifier limit once prefixed for this table (see the note on
        # `publication_text_nonempty` above). Same check, shorter name.
        sa.CheckConstraint(
            "converter_mapping_digest IS NULL "
            f"OR converter_mapping_digest ~ '{PG_DIGEST_REGEX}'",
            name="mapping_digest_format",
        ),
        digest_check("source_digest"),
        sa.CheckConstraint(
            "source_published_at_kind IS NULL "
            f"OR source_published_at_kind IN ({_PUBLISHED_AT_KINDS_SQL})",
            name="published_at_kind_closed",
        ),
        sa.CheckConstraint(
            "(source_published_at IS NOT NULL OR "
            "(source_published_at_kind IS NULL AND source_published_at_source IS NULL))"
            " AND (source_published_at_source IS NULL OR "
            "(source_published_at_kind IS NOT NULL AND "
            "(source_published_at_source LIKE 'https://%' "
            "OR source_published_at_source LIKE 'urn:%')))",
            name="published_at_source_coherent",
        ),
        sa.CheckConstraint(
            "signed_in_scored_run_count >= 0", name="signed_in_runs_nonnegative"
        ),
        sa.CheckConstraint(
            "public_scored_run_count >= 0", name="public_runs_nonnegative"
        ),
        sa.Index(
            "uq_canonical_dataset_publications_current_name",
            "name",
            unique=True,
            postgresql_where=sa.text("is_current"),
        ),
    )

    dataset_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("datasets.dataset_id", ondelete="RESTRICT"),
        primary_key=True,
    )
    name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    version: Mapped[str] = mapped_column(sa.Text, nullable=False)
    source_revision_kind: Mapped[str] = mapped_column(sa.Text, nullable=False)
    source_revision_value: Mapped[str] = mapped_column(sa.Text, nullable=False)
    manifest_digest: Mapped[str] = mapped_column(sa.Text, nullable=False, unique=True)
    manifest_format: Mapped[str] = mapped_column(sa.Text, nullable=False)
    converter_name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    converter_version: Mapped[str] = mapped_column(sa.Text, nullable=False)
    converter_source_commit: Mapped[str | None] = mapped_column(sa.Text)
    converter_mapping_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    harbor_version: Mapped[str] = mapped_column(sa.Text, nullable=False)
    harbor_source_commit: Mapped[str | None] = mapped_column(sa.Text)
    source_upstream: Mapped[str] = mapped_column(sa.Text, nullable=False)
    source_digest: Mapped[str | None] = mapped_column(sa.Text)
    source_published_at: Mapped[datetime | None] = mapped_column(Timestamp)
    source_published_at_source: Mapped[str | None] = mapped_column(sa.Text)
    source_published_at_kind: Mapped[str | None] = mapped_column(sa.Text)
    license_expression: Mapped[str] = mapped_column(sa.Text, nullable=False)
    license_source: Mapped[str | None] = mapped_column(sa.Text)
    notices: Mapped[list[str]] = mapped_column(ARRAY(sa.Text), nullable=False)
    created_by: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False
    )
    created_at: Mapped[datetime] = created_at()
    signed_in_scored_run_count: Mapped[int] = mapped_column(
        sa.BigInteger, server_default=sa.text("0"), nullable=False
    )
    public_scored_run_count: Mapped[int] = mapped_column(
        sa.BigInteger, server_default=sa.text("0"), nullable=False
    )
    is_current: Mapped[bool] = mapped_column(
        sa.Boolean, server_default=sa.text("false"), nullable=False
    )


class CanonicalDatasetTask(Base):
    """One task in a canonical publication's membership, in corpus order.

    `ordinal` is part of the primary key alongside `dataset_id` because
    membership is checked as a set -- dense, zero-based, exactly `task_count`
    rows -- by `validate_canonical_dataset_membership()`, and that check reads
    `min(ordinal)`/`max(ordinal)`/`count(*)` directly off this table.
    """

    __tablename__ = "canonical_dataset_tasks"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("task_id", "task_digest"),
            ("tasks.task_id", "tasks.digest"),
            name="fk_canonical_dataset_task_exact",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "dataset_id", "source_task_id", name="uq_canonical_task_source"
        ),
        sa.UniqueConstraint(
            "dataset_id", "harbor_name", name="uq_canonical_task_harbor"
        ),
        sa.UniqueConstraint("dataset_id", "bundle_path", name="uq_canonical_task_path"),
        sa.CheckConstraint("ordinal >= 0", name="canonical_task_ordinal_nonnegative"),
        sa.CheckConstraint(
            "length(source_task_id) > 0 AND length(harbor_name) > 0 "
            "AND length(bundle_path) > 0",
            name="canonical_task_text_nonempty",
        ),
        sa.CheckConstraint(
            "step_count > 0 AND criterion_count >= 0", name="canonical_task_counts"
        ),
        sa.CheckConstraint(
            "verifier_environment_mode IN ('separate','shared')",
            name="verifier_environment_mode_closed",
        ),
        sa.CheckConstraint(
            "environment_type IN ('docker','non_docker')",
            name="environment_type_closed",
        ),
        sa.Index("ix_canonical_dataset_tasks_task_dataset", "task_id", "dataset_id"),
        digest_check("task_digest"),
        digest_check("bundle_manifest_digest"),
    )

    dataset_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="CASCADE"),
        primary_key=True,
    )
    ordinal: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    source_task_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    harbor_name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    bundle_path: Mapped[str] = mapped_column(sa.Text, nullable=False)
    task_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    task_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    bundle_manifest_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    step_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    verifier_environment_mode: Mapped[str] = mapped_column(sa.Text, nullable=False)
    environment_type: Mapped[str] = mapped_column(sa.Text, nullable=False)
    criterion_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    dimensions: Mapped[list[str]] = mapped_column(ARRAY(sa.Text), nullable=False)
    app_identities: Mapped[list[str]] = mapped_column(ARRAY(sa.Text), nullable=False)


class CanonicalDatasetComponent(Base):
    """One app a canonical publication depends on, bound to an approved
    catalog component.

    `validate_canonical_component_binding()` re-checks this binding on every
    insert or update: the component must still be an approved, non-superseded
    `catalog_app` component of an approved app matching `app_slug`/
    `app_version` exactly, and must itself carry that slug as its `name` and
    that version as its `version` -- ticket 113's binding, so the raw-SQL
    backstop admits exactly what the authoring selector and the publisher's
    preflight would pick and nothing wider. Deferred, like the membership
    trigger, so a bulk import can insert publication, tasks, and components in
    any order and be validated once as a coherent whole.
    """

    __tablename__ = "canonical_dataset_components"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("component_id", "component_digest"),
            ("registry_components.component_id", "registry_components.digest"),
            name="fk_canonical_dataset_component_exact",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "length(app_identity) > 0 AND length(app_slug) > 0 "
            "AND length(app_version) > 0",
            # Short names, same reason as `publication_text_nonempty` above:
            # this table's naming-convention prefix leaves only 31 bytes of
            # the 63-byte identifier budget.
            name="component_text_nonempty",
        ),
        sa.CheckConstraint(
            "component_digest <> layer_manifest_digest",
            name="component_distinct_digests",
        ),
        digest_check("component_digest"),
        digest_check("layer_manifest_digest"),
    )

    dataset_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="CASCADE"),
        primary_key=True,
    )
    app_identity: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    app_slug: Mapped[str] = mapped_column(sa.Text, nullable=False)
    app_version: Mapped[str] = mapped_column(sa.Text, nullable=False)
    component_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    component_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    layer_manifest_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)


class ImportAttempt(Base):
    """One append-only receipt per write-mode terminal import report.

    Written in the publication transaction where there is one, so an accepted
    dataset and the row saying it was accepted commit or roll back together.
    A refusal reached before that transaction gets its own short one, because
    the alternative is a terminal state nobody can read back.

    Append-only in V1 and never rewritten by a replay: an exact replay appends
    a second `duplicate` row rather than updating the first. The log is a
    receipt, not a memoization cache -- the classification is re-derived from
    `canonical_dataset_publications` every time. Retention belongs to ticket
    110's state machine (M3 ruling 2); nothing here deletes.

    `ondelete="RESTRICT"` on `dataset_id` is intentional: an attempt row pins
    the publication it names, so a dataset cannot be deleted out from under
    its own receipt. M2's downgrade already refuses while publications exist,
    and retention is ticket 110's problem to solve for both.
    """

    __tablename__ = "import_attempts"
    __table_args__ = (
        sa.CheckConstraint(
            "status IN ('accepted','duplicate','refused','unsupported')",
            name="status_closed",
        ),
        sa.CheckConstraint(
            "dataset_id IS NULL OR status IN ('accepted','duplicate')",
            name="dataset_only_when_published",
        ),
        sa.CheckConstraint(
            "(dataset_name IS NULL AND dataset_version IS NULL "
            "AND source_revision_kind IS NULL AND source_revision_value IS NULL) OR "
            "(dataset_name IS NOT NULL AND dataset_version IS NOT NULL "
            "AND source_revision_kind IS NOT NULL "
            "AND source_revision_value IS NOT NULL)",
            name="identity_all_or_nothing",
        ),
        sa.CheckConstraint(
            "task_total >= 0 AND app_total >= 0 AND private_app_total >= 0 "
            "AND private_app_total <= app_total",
            name="totals_coherent",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(diagnostics) = 'array'", name="diagnostics_array"
        ),
        digest_check("manifest_digest"),
        sa.Index("ix_import_attempts_manifest_digest", "manifest_digest"),
    )

    attempt_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    manifest_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    status: Mapped[str] = mapped_column(sa.Text, nullable=False)
    format_version: Mapped[str | None] = mapped_column(sa.Text)
    dataset_name: Mapped[str | None] = mapped_column(sa.Text)
    dataset_version: Mapped[str | None] = mapped_column(sa.Text)
    source_revision_kind: Mapped[str | None] = mapped_column(sa.Text)
    source_revision_value: Mapped[str | None] = mapped_column(sa.Text)
    dataset_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="RESTRICT"),
    )
    task_total: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    app_total: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    private_app_total: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    diagnostics: Mapped[list[dict[str, str]]] = mapped_column(
        JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")
    )
    created_by: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False
    )
    created_at: Mapped[datetime] = created_at()


class CanonicalDatasetTaskMember(Base):
    """Denormalized member projection synced to Zero for benchmark Tasks pages."""

    __tablename__ = "canonical_dataset_task_members"
    __table_args__ = (
        sa.CheckConstraint("signed_in_run_count >= 0", name="si_runs_nonneg"),
        sa.CheckConstraint(
            "signed_in_graded_trial_count >= 0", name="si_trials_nonneg"
        ),
        sa.CheckConstraint("public_run_count >= 0", name="pub_runs_nonneg"),
        sa.CheckConstraint("public_graded_trial_count >= 0", name="pub_trials_nonneg"),
        sa.Index("ix_canonical_task_members_task", "task_id"),
        sa.Index("ix_canonical_task_members_family", "org", "name"),
        sa.Index(
            "ix_canonical_task_members_pending_readiness",
            "dataset_id",
            postgresql_where=sa.text("run_readiness IS NULL"),
        ),
    )

    dataset_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="CASCADE"),
        primary_key=True,
    )
    ordinal: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    task_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    task_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    org: Mapped[str] = mapped_column(sa.Text, nullable=False)
    name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    title: Mapped[str] = mapped_column(sa.Text, nullable=False)
    domain: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    category: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    difficulty: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    tags: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    app_slugs: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    primary_domain_key: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    primary_capability_key: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    visibility: Mapped[str] = mapped_column(sa.Text, nullable=False)
    provenance: Mapped[str] = mapped_column(sa.Text, nullable=False)
    state: Mapped[str] = mapped_column(sa.Text, nullable=False)
    version: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    forked_from_digest: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )
    search_text: Mapped[str] = mapped_column(sa.Text, nullable=False)
    signed_in_run_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default=sa.text("0")
    )
    signed_in_graded_trial_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default=sa.text("0")
    )
    public_run_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default=sa.text("0")
    )
    public_graded_trial_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default=sa.text("0")
    )
    run_readiness: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )


class CanonicalTaskViewerCount(Base):
    """Sparse per-viewer or evidence-audience task counts where a viewer differs
    from their role's baseline on a canonical task family."""

    __tablename__ = "canonical_task_viewer_counts"
    __table_args__ = (
        sa.CheckConstraint("run_count >= 0", name="runs_nonneg"),
        sa.CheckConstraint("graded_trial_count >= 0", name="trials_nonneg"),
        sa.Index("ix_canonical_task_viewer_counts_family", "task_org", "task_name"),
    )

    key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    task_org: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    task_name: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    run_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    graded_trial_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
