"""116 M3: private dataset apps, private component bindings, import attempts.

Revision ID: 116b1c2d3e4f
Revises: 116a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
# Imported by name rather than reached through `sa.dialects.postgresql`:
# that attribute resolves only because something earlier in alembic's own
# import chain happens to have imported the subpackage, which makes this
# migration's correctness a property of an unrelated module's imports.
from sqlalchemy.dialects import postgresql

revision: str = "116b1c2d3e4f"
down_revision: str | None = "116a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DIGEST_REGEX = r"^sha256:[a-f0-9]{64}$"


def _digest_check(column: str) -> sa.CheckConstraint:
    return sa.CheckConstraint(
        f"{column} IS NULL OR {column} ~ '{_DIGEST_REGEX}'",
        name=f"{column}_format",
    )


def upgrade() -> None:
    # --- the private app aggregate ---------------------------------------
    # No `review_state`, no `visibility`, no foreign key into `catalog_apps`
    # or `registry_components`: a raw INSERT that bypasses the service cannot
    # produce a shared app, because the schema has nowhere to put the claim.
    op.create_table(
        "dataset_private_apps",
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
        sa.Column("component_path", sa.Text(), nullable=False),
        sa.Column("component_digest", sa.Text(), nullable=False),
        sa.Column("layer_manifest_digest", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("description", sa.Text()),
        sa.Column("source_repo_url", sa.Text(), nullable=False),
        sa.Column("source_commit", sa.Text(), nullable=False),
        sa.Column("license_expression", sa.Text(), nullable=False),
        sa.Column("transport", sa.Text(), nullable=False),
        sa.Column("command", sa.Text()),
        sa.Column("args", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("url", sa.Text()),
        sa.Column("image_ref", sa.Text()),
        sa.Column(
            "install_lines", postgresql.ARRAY(sa.Text()), nullable=False
        ),
        sa.Column("is_stateful", sa.Boolean(), nullable=False),
        sa.Column("seed_data_digest", sa.Text()),
        sa.Column("state_dump_command", sa.Text()),
        sa.Column("state_dump_path", sa.Text()),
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
        # empty array `array_length` returns NULL and a CHECK that evaluates
        # to NULL is satisfied, so the obvious spelling admits exactly the
        # value it rejects on paper.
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
        _digest_check("component_digest"),
        _digest_check("layer_manifest_digest"),
        _digest_check("seed_data_digest"),
    )

    # No minimum-cardinality rule on tools anywhere: an unknown app that
    # declares zero tools is complete and accepted, so "no tools" is the
    # absence of rows rather than a refusal.
    op.create_table(
        "dataset_private_app_tools",
        sa.Column("dataset_id", sa.Uuid(), primary_key=True),
        sa.Column("app_identity", sa.Text(), primary_key=True),
        sa.Column("name", sa.Text(), primary_key=True),
        sa.Column("description", sa.Text()),
        sa.Column("is_destructive", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ("dataset_id", "app_identity"),
            ("dataset_private_apps.dataset_id", "dataset_private_apps.app_identity"),
            name="fk_dataset_private_app_tools_owner",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("length(name) > 0", name="tool_name_nonempty"),
    )

    # Declared, never stored: there is no `value` column here and there will
    # not be one (116-D4).
    op.create_table(
        "dataset_private_app_credentials",
        sa.Column("dataset_id", sa.Uuid(), primary_key=True),
        sa.Column("app_identity", sa.Text(), primary_key=True),
        sa.Column("env_var", sa.Text(), primary_key=True),
        sa.Column("description", sa.Text()),
        sa.Column("required", sa.Boolean(), nullable=False),
        sa.Column("third_party_api", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ("dataset_id", "app_identity"),
            ("dataset_private_apps.dataset_id", "dataset_private_apps.app_identity"),
            name="fk_dataset_private_app_credentials_owner",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("length(env_var) > 0", name="env_var_nonempty"),
    )

    op.create_table(
        "canonical_dataset_private_components",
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
        sa.Column("component_digest", sa.Text(), nullable=False),
        sa.Column("layer_manifest_digest", sa.Text(), nullable=False),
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
        # Short names throughout: this table's naming-convention prefix
        # (`ck_canonical_dataset_private_components_`) is already 40 bytes of
        # Postgres's 63-byte identifier limit, and a truncated name diverges
        # from what `Base.metadata` expects -- the drift
        # `test_schema_matches_models` exists to catch.
        sa.CheckConstraint(
            "length(app_slug) > 0 AND length(app_version) > 0",
            name="text_nonempty",
        ),
        sa.CheckConstraint(
            "component_digest <> layer_manifest_digest", name="distinct_digests"
        ),
        sa.CheckConstraint(
            f"component_digest ~ '{_DIGEST_REGEX}'", name="comp_digest_fmt"
        ),
        sa.CheckConstraint(
            f"layer_manifest_digest ~ '{_DIGEST_REGEX}'", name="layer_digest_fmt"
        ),
    )

    # --- the durable attempt log ------------------------------------------
    op.create_table(
        "import_attempts",
        sa.Column(
            "attempt_id",
            sa.Uuid(),
            primary_key=True,
            server_default=sa.func.gen_random_uuid(),
        ),
        sa.Column("manifest_digest", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("format_version", sa.Text()),
        sa.Column("dataset_name", sa.Text()),
        sa.Column("dataset_version", sa.Text()),
        sa.Column("source_revision_kind", sa.Text()),
        sa.Column("source_revision_value", sa.Text()),
        sa.Column(
            "dataset_id",
            sa.Uuid(),
            sa.ForeignKey(
                "canonical_dataset_publications.dataset_id", ondelete="RESTRICT"
            ),
        ),
        sa.Column("task_total", sa.Integer(), nullable=False),
        sa.Column("app_total", sa.Integer(), nullable=False),
        sa.Column("private_app_total", sa.Integer(), nullable=False),
        sa.Column(
            "diagnostics",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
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
        _digest_check("manifest_digest"),
    )
    op.create_index(
        "ix_import_attempts_manifest_digest", "import_attempts", ["manifest_digest"]
    )

    # --- deferred set-valued integrity ------------------------------------
    # An app identity binds to exactly one of the reviewed or the private
    # component table per dataset, and every identity a task references binds
    # exactly one of them. Both statements are about *other rows*, which a
    # CHECK cannot express; both are DEFERRABLE INITIALLY DEFERRED so a bulk
    # import may build the publication in any order and be validated once, as
    # a coherent whole, at commit.
    op.execute(
        """
        CREATE FUNCTION validate_canonical_app_binding_exclusive() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
          IF EXISTS (
            SELECT 1 FROM canonical_dataset_components reviewed
              JOIN canonical_dataset_private_components private
                ON private.dataset_id = reviewed.dataset_id
               AND private.app_identity = reviewed.app_identity
             WHERE reviewed.dataset_id = NEW.dataset_id
               AND reviewed.app_identity = NEW.app_identity
          ) THEN
            RAISE EXCEPTION
              'app identity must bind to exactly one of reviewed or private components'
              USING ERRCODE = '23514';
          END IF;
          RETURN NEW;
        END $$;
        CREATE CONSTRAINT TRIGGER trg_canonical_app_binding_reviewed
        AFTER INSERT OR UPDATE ON canonical_dataset_components
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        EXECUTE FUNCTION validate_canonical_app_binding_exclusive();
        CREATE CONSTRAINT TRIGGER trg_canonical_app_binding_private
        AFTER INSERT OR UPDATE ON canonical_dataset_private_components
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        EXECUTE FUNCTION validate_canonical_app_binding_exclusive();

        CREATE FUNCTION validate_canonical_task_app_binding() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
          target_dataset uuid;
          unbound text;
        BEGIN
          target_dataset := CASE
            WHEN TG_OP = 'DELETE' THEN OLD.dataset_id ELSE NEW.dataset_id
          END;
          SELECT string_agg(DISTINCT referenced.app_identity, ',')
            INTO unbound
            FROM (
              SELECT unnest(member.app_identities) AS app_identity
                FROM canonical_dataset_tasks member
               WHERE member.dataset_id = target_dataset
            ) referenced
           WHERE 1 <> (
             SELECT count(*) FROM (
               SELECT 1 FROM canonical_dataset_components reviewed
                WHERE reviewed.dataset_id = target_dataset
                  AND reviewed.app_identity = referenced.app_identity
               UNION ALL
               SELECT 1 FROM canonical_dataset_private_components private
                WHERE private.dataset_id = target_dataset
                  AND private.app_identity = referenced.app_identity
             ) bindings
           );
          IF unbound IS NOT NULL THEN
            RAISE EXCEPTION
              'task app identities must each bind one component in this dataset: %',
              unbound
              USING ERRCODE = '23514';
          END IF;
          RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
        END $$;
        CREATE CONSTRAINT TRIGGER trg_canonical_task_app_binding_tasks
        AFTER INSERT OR UPDATE ON canonical_dataset_tasks
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        EXECUTE FUNCTION validate_canonical_task_app_binding();
        CREATE CONSTRAINT TRIGGER trg_canonical_task_app_binding_reviewed
        AFTER INSERT OR UPDATE OR DELETE ON canonical_dataset_components
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        EXECUTE FUNCTION validate_canonical_task_app_binding();
        CREATE CONSTRAINT TRIGGER trg_canonical_task_app_binding_private
        AFTER INSERT OR UPDATE OR DELETE ON canonical_dataset_private_components
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        EXECUTE FUNCTION validate_canonical_task_app_binding();

        CREATE FUNCTION forbid_import_attempt_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
          RAISE EXCEPTION 'import_attempts is append-only'
            USING ERRCODE = '23514';
        END $$;
        CREATE TRIGGER trg_import_attempts_append_only_row
        BEFORE UPDATE OR DELETE ON import_attempts
        FOR EACH ROW EXECUTE FUNCTION forbid_import_attempt_mutation();
        CREATE TRIGGER trg_import_attempts_append_only_truncate
        BEFORE TRUNCATE ON import_attempts
        FOR EACH STATEMENT EXECUTE FUNCTION forbid_import_attempt_mutation();
        """
    )
    # The row trigger is BEFORE, not a constraint trigger, because a deferred
    # refusal to delete would fire at commit and be attributed to whatever
    # statement ended the transaction. The TRUNCATE statement trigger is
    # separate because TRUNCATE does not fire row triggers -- without it,
    # "append-only" would have a hole exactly the size of the fastest way to
    # empty a table.


def downgrade() -> None:
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM import_attempts) THEN
            RAISE EXCEPTION 'cannot downgrade: import attempts exist';
          END IF;
        END $$
        """
    )
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM dataset_private_apps) THEN
            RAISE EXCEPTION 'cannot downgrade: private dataset apps exist';
          END IF;
        END $$
        """
    )

    op.execute(
        "DROP TRIGGER trg_import_attempts_append_only_truncate ON import_attempts"
    )
    op.execute("DROP TRIGGER trg_import_attempts_append_only_row ON import_attempts")
    op.execute("DROP FUNCTION forbid_import_attempt_mutation()")

    op.execute(
        "DROP TRIGGER trg_canonical_task_app_binding_private "
        "ON canonical_dataset_private_components"
    )
    op.execute(
        "DROP TRIGGER trg_canonical_task_app_binding_reviewed "
        "ON canonical_dataset_components"
    )
    op.execute(
        "DROP TRIGGER trg_canonical_task_app_binding_tasks ON canonical_dataset_tasks"
    )
    op.execute("DROP FUNCTION validate_canonical_task_app_binding()")

    op.execute(
        "DROP TRIGGER trg_canonical_app_binding_private "
        "ON canonical_dataset_private_components"
    )
    op.execute(
        "DROP TRIGGER trg_canonical_app_binding_reviewed "
        "ON canonical_dataset_components"
    )
    op.execute("DROP FUNCTION validate_canonical_app_binding_exclusive()")

    op.drop_index("ix_import_attempts_manifest_digest", table_name="import_attempts")
    op.drop_table("import_attempts")
    op.drop_table("canonical_dataset_private_components")
    op.drop_table("dataset_private_app_credentials")
    op.drop_table("dataset_private_app_tools")
    op.drop_table("dataset_private_apps")
