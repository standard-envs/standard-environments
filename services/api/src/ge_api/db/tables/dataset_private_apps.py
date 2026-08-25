"""Ticket 116 M3: the private, dataset-scoped app aggregate (SPEC 7.1).

An import can carry a manifest app we have never reviewed. M3's answer is not
"reject the dataset" and not "quietly add it to the shared catalog": it is a
third place to put it -- this aggregate -- which belongs to exactly one
published dataset and to nothing else.

**Why a separate table rather than a scope column on `catalog_apps`.** A scope
column is a flag, and a flag can be forgotten by the next writer, the next
query, or the next selector. There is no column here an import could set to
publish into the shared catalog and no foreign key a catalog reader could join
through, so `GET /catalog/apps` and ticket 113's selector cannot see these rows
by construction rather than by remembering to filter. Promotion is a separate
INSERT through the existing security-review path and it leaves these rows
alone, as the historical record of what the import actually observed.

`CanonicalDatasetPrivateComponent` is the private half of a publication's
component binding, deliberately a sibling of M2's
`canonical_dataset_components` rather than a nullable column on it: the two
carry different foreign keys -- one into the reviewed registry, one into this
dataset's own private aggregate -- and answer to different lifecycles. A
deferred constraint trigger (in migration `116b1c2d3e4f`) proves an app
identity appears in exactly one of the two per dataset.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at, digest_check


class DatasetPrivateApp(Base):
    """One unknown-but-complete manifest app, bound to one published dataset.

    Deliberately not a `catalog_apps` row with a scope column. There is no
    field here an import could set to publish this into the shared catalog,
    and no foreign key a catalog reader could join through -- so
    `GET /catalog/apps` and ticket 113's selector cannot see it by
    construction rather than by remembering to filter. Promotion is a
    separate INSERT through the existing security-review path, and it leaves
    this row alone as the historical record of what the import observed.
    """

    __tablename__ = "dataset_private_apps"
    __table_args__ = (
        sa.UniqueConstraint(
            "dataset_id",
            "app_identity",
            "component_digest",
            name="uq_dataset_private_apps_exact",
        ),
        sa.CheckConstraint(
            "transport IN ('stdio','sse','streamable-http')",
            name="transport_closed",
        ),
        sa.CheckConstraint(
            "source_commit ~ '^[0-9a-f]{40}$'", name="source_commit_shape"
        ),
        sa.CheckConstraint(
            "source_repo_url LIKE 'https://%'", name="source_repo_https"
        ),
        sa.CheckConstraint(
            "(transport = 'stdio' AND command IS NOT NULL AND url IS NULL) OR "
            "(transport <> 'stdio' AND command IS NULL AND url IS NOT NULL)",
            name="endpoint_matches_transport",
        ),
        sa.CheckConstraint(
            "NOT is_stateful OR (state_dump_command IS NOT NULL "
            "AND state_dump_path IS NOT NULL AND seed_data_digest IS NOT NULL)",
            name="stateful_contract_complete",
        ),
        # `cardinality`, not `array_length(install_lines, 1) >= 1`: for an
        # empty array `array_length` returns NULL, the comparison is NULL, and
        # a CHECK that evaluates to NULL is *satisfied* -- so the obvious
        # spelling admits exactly the value it was written to reject.
        # `cardinality` returns 0 and the check bites.
        sa.CheckConstraint(
            "cardinality(install_lines) >= 1", name="install_lines_present"
        ),
        sa.CheckConstraint(
            "component_digest <> layer_manifest_digest",
            name="component_distinct_digests",
        ),
        sa.CheckConstraint(
            "length(app_identity) > 0 AND length(app_slug) > 0 "
            "AND length(app_version) > 0 AND length(name) > 0 "
            "AND length(license_expression) > 0 AND length(component_path) > 0",
            name="private_app_text_nonempty",
        ),
        digest_check("component_digest"),
        digest_check("layer_manifest_digest"),
        digest_check("seed_data_digest"),
    )

    dataset_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="CASCADE"),
        primary_key=True,
    )
    app_identity: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    app_slug: Mapped[str] = mapped_column(sa.Text, nullable=False)
    app_version: Mapped[str] = mapped_column(sa.Text, nullable=False)
    component_path: Mapped[str] = mapped_column(sa.Text, nullable=False)
    component_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    layer_manifest_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    description: Mapped[str | None] = mapped_column(sa.Text)
    source_repo_url: Mapped[str] = mapped_column(sa.Text, nullable=False)
    source_commit: Mapped[str] = mapped_column(sa.Text, nullable=False)
    license_expression: Mapped[str] = mapped_column(sa.Text, nullable=False)
    transport: Mapped[str] = mapped_column(sa.Text, nullable=False)
    command: Mapped[str | None] = mapped_column(sa.Text)
    args: Mapped[list[str]] = mapped_column(ARRAY(sa.Text), nullable=False)
    url: Mapped[str | None] = mapped_column(sa.Text)
    image_ref: Mapped[str | None] = mapped_column(sa.Text)
    install_lines: Mapped[list[str]] = mapped_column(ARRAY(sa.Text), nullable=False)
    is_stateful: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    seed_data_digest: Mapped[str | None] = mapped_column(sa.Text)
    state_dump_command: Mapped[str | None] = mapped_column(sa.Text)
    state_dump_path: Mapped[str | None] = mapped_column(sa.Text)
    created_by: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False
    )
    created_at: Mapped[datetime] = created_at()


class DatasetPrivateAppTool(Base):
    """The exact tool surface the proposal declared.

    `is_destructive` is imported as declared and never inferred. M3 ruling 3
    keeps the manual destructive-tool review mandatory even while the app is
    private, and this row is what that review points at.

    There is deliberately no minimum-cardinality rule anywhere: an unknown app
    that declares zero tools is complete and accepted, so "no tools" must be
    representable as the absence of rows rather than as a refusal.
    """

    __tablename__ = "dataset_private_app_tools"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("dataset_id", "app_identity"),
            ("dataset_private_apps.dataset_id", "dataset_private_apps.app_identity"),
            name="fk_dataset_private_app_tools_owner",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("length(name) > 0", name="tool_name_nonempty"),
    )

    dataset_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    app_identity: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    name: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    description: Mapped[str | None] = mapped_column(sa.Text)
    is_destructive: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)


class DatasetPrivateAppCredential(Base):
    """A secret the proposal says the app needs. Declared, never stored.

    There is no value column and there will not be one: the closed M1
    `AppCredential` model has no field to carry a value, and this table has
    no column to receive one, so 116-D4 holds at both ends of the seam.
    """

    __tablename__ = "dataset_private_app_credentials"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("dataset_id", "app_identity"),
            ("dataset_private_apps.dataset_id", "dataset_private_apps.app_identity"),
            name="fk_dataset_private_app_credentials_owner",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("length(env_var) > 0", name="env_var_nonempty"),
    )

    dataset_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    app_identity: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    env_var: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    description: Mapped[str | None] = mapped_column(sa.Text)
    required: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    third_party_api: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)


class CanonicalDatasetPrivateComponent(Base):
    """The private half of a publication's component binding.

    Deliberately a separate table from M2's `canonical_dataset_components`
    rather than a nullable column on it: the two carry different foreign
    keys (one into the reviewed registry, one into this dataset's own private
    aggregate) and answer to different lifecycles. A deferred trigger proves
    an app identity appears in exactly one of them per dataset.
    """

    __tablename__ = "canonical_dataset_private_components"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("dataset_id", "app_identity", "component_digest"),
            (
                "dataset_private_apps.dataset_id",
                "dataset_private_apps.app_identity",
                "dataset_private_apps.component_digest",
            ),
            name="fk_private_component_exact",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "length(app_slug) > 0 AND length(app_version) > 0",
            name="text_nonempty",
        ),
        sa.CheckConstraint(
            "component_digest <> layer_manifest_digest", name="distinct_digests"
        ),
        sa.CheckConstraint(
            "component_digest ~ '^sha256:[a-f0-9]{64}$'", name="comp_digest_fmt"
        ),
        sa.CheckConstraint(
            "layer_manifest_digest ~ '^sha256:[a-f0-9]{64}$'", name="layer_digest_fmt"
        ),
    )

    dataset_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="CASCADE"),
        primary_key=True,
    )
    app_identity: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    app_slug: Mapped[str] = mapped_column(sa.Text, nullable=False)
    app_version: Mapped[str] = mapped_column(sa.Text, nullable=False)
    component_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    layer_manifest_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
