"""116 M2: canonical dataset publication schema and raw-SQL integrity.

Revision ID: 116a1b2c3d4e
Revises: 118b1c2d3e4f
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "116a1b2c3d4e"
down_revision: str | None = "118b1c2d3e4f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DIGEST_REGEX = r"^sha256:[a-f0-9]{64}$"


def _digest_check(column: str) -> sa.CheckConstraint:
    return sa.CheckConstraint(
        f"{column} IS NULL OR {column} ~ '{_DIGEST_REGEX}'",
        name=f"{column}_format",
    )


def upgrade() -> None:
    # --- legacy `datasets`: replace (name, content_hash) with the version-
    # aware, nulls-not-distinct identity, and add the exact-reference key the
    # new publication FK needs. ------------------------------------------
    op.drop_constraint("uq_datasets_name_content_hash", "datasets", type_="unique")
    op.create_unique_constraint(
        "uq_datasets_name_version_content_hash",
        "datasets",
        ["name", "version", "content_hash"],
        postgresql_nulls_not_distinct=True,
    )
    op.create_unique_constraint(
        "uq_datasets_id_name_version", "datasets", ["dataset_id", "name", "version"]
    )

    # --- `registry_components`: the exact-reference key `CanonicalDataset
    # Component` binds to. ---------------------------------------------
    op.create_unique_constraint(
        "uq_registry_components_id_digest",
        "registry_components",
        ["component_id", "digest"],
    )

    # --- the three extension tables ---------------------------------------
    op.create_table(
        "canonical_dataset_publications",
        sa.Column("dataset_id", sa.Uuid(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("version", sa.Text(), nullable=False),
        sa.Column("source_revision_kind", sa.Text(), nullable=False),
        sa.Column("source_revision_value", sa.Text(), nullable=False),
        sa.Column("manifest_digest", sa.Text(), nullable=False, unique=True),
        sa.Column("manifest_format", sa.Text(), nullable=False),
        sa.Column("converter_name", sa.Text(), nullable=False),
        sa.Column("converter_version", sa.Text(), nullable=False),
        sa.Column("converter_source_commit", sa.Text()),
        sa.Column("converter_mapping_digest", sa.Text(), nullable=False),
        sa.Column("harbor_version", sa.Text(), nullable=False),
        sa.Column("harbor_source_commit", sa.Text()),
        sa.Column("source_upstream", sa.Text(), nullable=False),
        sa.Column("source_digest", sa.Text()),
        sa.Column("license_expression", sa.Text(), nullable=False),
        sa.Column("license_source", sa.Text()),
        sa.Column("notices", sa.dialects.postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column(
            "created_by",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(
            ("dataset_id", "name", "version"),
            ("datasets.dataset_id", "datasets.name", "datasets.version"),
            name="fk_canonical_publication_legacy_projection",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ("dataset_id",),
            ("datasets.dataset_id",),
            name="fk_canonical_dataset_publications_dataset_id",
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
            # Short name: this table's naming-convention prefix
            # (`ck_canonical_dataset_publications_`) is already 33 bytes,
            # and the full name must fit Postgres's 63-byte identifier
            # limit or the reflected name silently truncates and diverges
            # from what `Base.metadata` expects.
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
        _digest_check("manifest_digest"),
        # Not `_digest_check("converter_mapping_digest")`: that helper's
        # default `{column}_format` name is too long for the 63-byte
        # identifier limit once prefixed for this table. Same check,
        # shorter name -- mirrors the ORM model exactly.
        sa.CheckConstraint(
            "converter_mapping_digest IS NULL "
            f"OR converter_mapping_digest ~ '{_DIGEST_REGEX}'",
            name="mapping_digest_format",
        ),
        _digest_check("source_digest"),
    )

    op.create_table(
        "canonical_dataset_tasks",
        sa.Column(
            "dataset_id",
            sa.Uuid(),
            sa.ForeignKey(
                "canonical_dataset_publications.dataset_id", ondelete="CASCADE"
            ),
            primary_key=True,
        ),
        sa.Column("ordinal", sa.Integer(), primary_key=True),
        sa.Column("source_task_id", sa.Text(), nullable=False),
        sa.Column("harbor_name", sa.Text(), nullable=False),
        sa.Column("bundle_path", sa.Text(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("task_digest", sa.Text(), nullable=False),
        sa.Column("bundle_manifest_digest", sa.Text(), nullable=False),
        sa.Column("step_count", sa.Integer(), nullable=False),
        sa.Column("verifier_environment_mode", sa.Text(), nullable=False),
        sa.Column("environment_type", sa.Text(), nullable=False),
        sa.Column("criterion_count", sa.Integer(), nullable=False),
        sa.Column(
            "dimensions", sa.dialects.postgresql.ARRAY(sa.Text()), nullable=False
        ),
        sa.Column(
            "app_identities", sa.dialects.postgresql.ARRAY(sa.Text()), nullable=False
        ),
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
        _digest_check("task_digest"),
        _digest_check("bundle_manifest_digest"),
    )

    op.create_table(
        "canonical_dataset_components",
        sa.Column(
            "dataset_id",
            sa.Uuid(),
            sa.ForeignKey(
                "canonical_dataset_publications.dataset_id", ondelete="CASCADE"
            ),
            primary_key=True,
        ),
        sa.Column("app_identity", sa.Text(), primary_key=True),
        sa.Column("app_slug", sa.Text(), nullable=False),
        sa.Column("app_version", sa.Text(), nullable=False),
        sa.Column("component_id", sa.Uuid(), nullable=False),
        sa.Column("component_digest", sa.Text(), nullable=False),
        sa.Column("layer_manifest_digest", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ("component_id", "component_digest"),
            ("registry_components.component_id", "registry_components.digest"),
            name="fk_canonical_dataset_component_exact",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "length(app_identity) > 0 AND length(app_slug) > 0 "
            "AND length(app_version) > 0",
            # Short name: same 63-byte identifier budget note as
            # `publication_text_nonempty` above.
            name="component_text_nonempty",
        ),
        sa.CheckConstraint(
            "component_digest <> layer_manifest_digest",
            name="component_distinct_digests",
        ),
        _digest_check("component_digest"),
        _digest_check("layer_manifest_digest"),
    )

    # --- deferred set-valued integrity: membership completeness and
    # component binding freshness. Both are CONSTRAINT TRIGGERs rather than
    # CHECKs because both statements are about *other rows*, which a CHECK
    # (evaluated against one row in isolation) cannot express. --------------
    op.execute(
        """
        CREATE FUNCTION validate_canonical_dataset_membership() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
          target_dataset uuid;
          expected_count integer;
          actual_count integer;
          min_ordinal integer;
          max_ordinal integer;
        BEGIN
          target_dataset := CASE
            WHEN TG_OP = 'DELETE' THEN OLD.dataset_id ELSE NEW.dataset_id
          END;
          SELECT task_count INTO expected_count
            FROM datasets WHERE dataset_id = target_dataset;
          SELECT count(*), min(ordinal), max(ordinal)
            INTO actual_count, min_ordinal, max_ordinal
            FROM canonical_dataset_tasks WHERE dataset_id = target_dataset;
          IF expected_count IS NULL OR actual_count <> expected_count
             OR (actual_count > 0
                 AND (min_ordinal <> 0 OR max_ordinal <> actual_count - 1)) THEN
            RAISE EXCEPTION
              'canonical dataset membership must be complete and densely ordered'
              USING ERRCODE = '23514';
          END IF;
          RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
        END $$;
        CREATE CONSTRAINT TRIGGER trg_canonical_dataset_membership_publication
        AFTER INSERT OR UPDATE ON canonical_dataset_publications
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        EXECUTE FUNCTION validate_canonical_dataset_membership();
        CREATE CONSTRAINT TRIGGER trg_canonical_dataset_membership_tasks
        AFTER INSERT OR UPDATE OR DELETE ON canonical_dataset_tasks
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        EXECUTE FUNCTION validate_canonical_dataset_membership();

        CREATE FUNCTION validate_canonical_component_binding() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
          IF NOT EXISTS (
            SELECT 1
              FROM registry_components component
              JOIN catalog_apps app ON app.app_id = component.app_id
             WHERE component.component_id = NEW.component_id
               AND component.digest = NEW.component_digest
               AND component.kind::text = 'catalog_app'
               AND component.review_state::text = 'approved'
               AND component.superseded_by_component_id IS NULL
               AND app.review_state::text = 'approved'
               AND app.slug = NEW.app_slug
               AND app.version = NEW.app_version
               -- Ticket 113's binding, not merely the foreign key: the
               -- component names the app's slug and carries the app's
               -- version. Without these two the raw-SQL backstop would admit
               -- a binding no selector could ever produce -- the authoring
               -- selector and the publisher's preflight both require them,
               -- so a drifted component is one the application refuses and
               -- only a direct INSERT could introduce.
               AND component.name = NEW.app_slug
               AND component.version = NEW.app_version
          ) THEN
            RAISE EXCEPTION
              'canonical component must bind one active approved catalog app'
              USING ERRCODE = '23514';
          END IF;
          RETURN NEW;
        END $$;
        CREATE CONSTRAINT TRIGGER trg_canonical_component_binding
        AFTER INSERT OR UPDATE ON canonical_dataset_components
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        EXECUTE FUNCTION validate_canonical_component_binding();
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM canonical_dataset_publications) THEN
            RAISE EXCEPTION 'cannot downgrade: canonical dataset publications exist';
          END IF;
        END $$
        """
    )
    op.execute(
        "DROP TRIGGER trg_canonical_component_binding ON canonical_dataset_components"
    )
    op.execute("DROP FUNCTION validate_canonical_component_binding()")
    op.execute(
        "DROP TRIGGER trg_canonical_dataset_membership_tasks ON canonical_dataset_tasks"
    )
    op.execute(
        "DROP TRIGGER trg_canonical_dataset_membership_publication "
        "ON canonical_dataset_publications"
    )
    op.execute("DROP FUNCTION validate_canonical_dataset_membership()")

    op.drop_table("canonical_dataset_components")
    op.drop_table("canonical_dataset_tasks")
    op.drop_table("canonical_dataset_publications")

    op.drop_constraint(
        "uq_registry_components_id_digest", "registry_components", type_="unique"
    )

    op.drop_constraint("uq_datasets_id_name_version", "datasets", type_="unique")
    op.drop_constraint(
        "uq_datasets_name_version_content_hash", "datasets", type_="unique"
    )
    op.create_unique_constraint(
        "uq_datasets_name_content_hash", "datasets", ["name", "content_hash"]
    )
