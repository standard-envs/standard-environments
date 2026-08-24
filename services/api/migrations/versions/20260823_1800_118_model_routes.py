"""118 S2: immutable normalized admitted model routes.

Revision ID: 118b1c2d3e4f
Revises: 118a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "118b1c2d3e4f"
down_revision: str | None = "118a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MONEY = sa.Numeric(30, 18)


def upgrade() -> None:
    postgresql.ENUM("direct_openrouter", name="gateway_kind").create(
        op.get_bind(), checkfirst=True
    )
    gateway_kind = postgresql.ENUM(name="gateway_kind", create_type=False)
    credential_provider = postgresql.ENUM(name="credential_provider", create_type=False)
    credential_source = postgresql.ENUM(name="credential_source", create_type=False)

    op.create_table(
        "job_model_routes",
        sa.Column("route_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "job_id",
            sa.Uuid(),
            sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("gateway_kind", gateway_kind, nullable=False),
        sa.Column("provider", credential_provider, nullable=False),
        sa.Column(
            "credential_id",
            sa.Uuid(),
            sa.ForeignKey("user_credentials.credential_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("credential_source", credential_source, nullable=False),
        sa.Column("endpoint", sa.Text(), nullable=False),
        sa.Column("api_key_env", sa.Text(), nullable=False),
        sa.Column("base_url_env", sa.Text(), nullable=False),
        sa.Column("catalog_observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("fresh_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("total_estimated_usd", _MONEY, nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "length(endpoint) BETWEEN 1 AND 2048",
            name="endpoint_bounded",
        ),
        sa.CheckConstraint(
            "api_key_env = 'OPENROUTER_API_KEY' AND base_url_env = 'OPENROUTER_BASE_URL'",
            name="runtime_names_exact",
        ),
        sa.CheckConstraint(
            "gateway_kind::text = 'direct_openrouter' "
            "AND provider::text = 'openrouter' "
            "AND credential_source::text = 'byo_api_key'",
            name="gateway_provider_source_exact",
        ),
        sa.CheckConstraint(
            "fresh_until > catalog_observed_at",
            name="freshness_ordered",
        ),
        sa.CheckConstraint(
            "total_estimated_usd >= 0",
            name="estimate_non_negative",
        ),
    )
    op.create_table(
        "job_model_targets",
        sa.Column(
            "route_id",
            sa.Uuid(),
            sa.ForeignKey("job_model_routes.route_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("ordinal", sa.SmallInteger(), primary_key=True),
        sa.Column("harness_name", sa.Text(), nullable=False),
        sa.Column("provider_model_id", sa.Text(), nullable=False),
        sa.Column("harbor_model_name", sa.Text(), nullable=False),
        sa.Column("input_usd_per_token", _MONEY, nullable=False),
        sa.Column("output_usd_per_token", _MONEY, nullable=False),
        sa.Column("request_usd", _MONEY),
        sa.Column("image_usd", _MONEY),
        sa.Column("web_search_usd", _MONEY),
        sa.Column("internal_reasoning_usd", _MONEY),
        sa.Column("input_cache_read_usd_per_token", _MONEY),
        sa.Column("input_cache_write_usd_per_token", _MONEY),
        sa.Column("price_observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("currency", sa.Text(), nullable=False, server_default="USD"),
        sa.Column("token_unit", sa.Text(), nullable=False, server_default="token"),
        sa.Column("request_unit", sa.Text(), nullable=False, server_default="request"),
        sa.Column("image_unit", sa.Text(), nullable=False, server_default="image"),
        sa.UniqueConstraint(
            "route_id",
            "harness_name",
            "provider_model_id",
            name="uq_job_model_targets_identity",
        ),
        sa.CheckConstraint("ordinal BETWEEN 0 AND 31", name="ordinal_bounded"),
        sa.CheckConstraint(
            "length(harness_name) BETWEEN 1 AND 200",
            name="harness_bounded",
        ),
        sa.CheckConstraint(
            "length(provider_model_id) BETWEEN 1 AND 200",
            name="provider_model_bounded",
        ),
        sa.CheckConstraint(
            "length(harbor_model_name) BETWEEN 1 AND 211",
            name="harbor_model_bounded",
        ),
        sa.CheckConstraint(
            "input_usd_per_token >= 0 AND output_usd_per_token >= 0 "
            "AND (request_usd IS NULL OR request_usd >= 0) "
            "AND (image_usd IS NULL OR image_usd >= 0) "
            "AND (web_search_usd IS NULL OR web_search_usd >= 0) "
            "AND (internal_reasoning_usd IS NULL OR internal_reasoning_usd >= 0) "
            "AND (input_cache_read_usd_per_token IS NULL OR input_cache_read_usd_per_token >= 0) "
            "AND (input_cache_write_usd_per_token IS NULL OR input_cache_write_usd_per_token >= 0)",
            name="prices_non_negative",
        ),
        sa.CheckConstraint(
            "currency = 'USD' AND token_unit = 'token' AND request_unit = 'request' "
            "AND image_unit = 'image'",
            name="price_units_exact",
        ),
    )

    op.execute(
        """
        CREATE FUNCTION reject_model_route_update() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
          IF TG_OP = 'DELETE' THEN
            IF TG_TABLE_NAME = 'job_model_routes' THEN
              IF NOT EXISTS (
                SELECT 1 FROM job_submissions WHERE job_id = OLD.job_id
              ) THEN
                RETURN OLD;
              END IF;
            ELSIF TG_TABLE_NAME = 'job_model_targets' THEN
              IF NOT EXISTS (
                SELECT 1 FROM job_model_routes WHERE route_id = OLD.route_id
              ) THEN
                RETURN OLD;
              END IF;
            END IF;
          END IF;
          RAISE EXCEPTION 'admitted model routes are immutable' USING ERRCODE = '23000';
        END $$;
        CREATE TRIGGER trg_job_model_routes_immutable
          BEFORE UPDATE OR DELETE ON job_model_routes FOR EACH ROW
          EXECUTE FUNCTION reject_model_route_update();
        CREATE TRIGGER trg_job_model_targets_immutable
          BEFORE UPDATE OR DELETE ON job_model_targets FOR EACH ROW
          EXECUTE FUNCTION reject_model_route_update();
        """
    )
    op.execute(
        """
        CREATE FUNCTION validate_model_route() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE credential_provider_text text; credential_kind_text text;
        BEGIN
          SELECT provider::text, kind::text
            INTO credential_provider_text, credential_kind_text
            FROM user_credentials WHERE credential_id = NEW.credential_id;
          IF credential_provider_text IS NULL
             OR credential_provider_text <> NEW.provider::text
             OR credential_kind_text <> 'api_key'
             OR NEW.credential_source::text <> 'byo_api_key'
             OR NOT EXISTS (
               SELECT 1 FROM job_credentials
               WHERE job_id = NEW.job_id AND role::text = 'agent'
                 AND credential_id = NEW.credential_id
             )
             OR NOT EXISTS (
               SELECT 1 FROM job_model_targets
               WHERE route_id = NEW.route_id
               HAVING count(*) BETWEEN 1 AND 32
                  AND min(ordinal) = 0 AND max(ordinal) = count(*) - 1
             ) THEN
            RAISE EXCEPTION 'model route credential/provider/source binding is incoherent'
              USING ERRCODE = '23514';
          END IF;
          RETURN NEW;
        END $$;
        CREATE CONSTRAINT TRIGGER trg_job_model_routes_coherent
          AFTER INSERT ON job_model_routes DEFERRABLE INITIALLY DEFERRED
          FOR EACH ROW EXECUTE FUNCTION validate_model_route();
        """
    )
    op.execute(
        """
        CREATE FUNCTION protect_model_route_credential() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM job_model_routes WHERE credential_id = OLD.credential_id
          ) THEN
            RAISE EXCEPTION 'credential identity is bound by an immutable model route'
              USING ERRCODE = '23000';
          END IF;
          RETURN NEW;
        END $$;
        CREATE TRIGGER trg_user_credentials_model_route_immutable
          BEFORE UPDATE OF provider, kind ON user_credentials FOR EACH ROW
          EXECUTE FUNCTION protect_model_route_credential();

        CREATE FUNCTION protect_model_route_job_binding() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
          IF OLD.role::text = 'agent'
             AND EXISTS (
               SELECT 1 FROM job_model_routes
               WHERE job_id = OLD.job_id AND credential_id = OLD.credential_id
             ) THEN
            IF TG_OP <> 'DELETE' OR EXISTS (
              SELECT 1 FROM job_submissions WHERE job_id = OLD.job_id
            ) THEN
              RAISE EXCEPTION 'job credential is bound by an immutable model route'
                USING ERRCODE = '23000';
            END IF;
          END IF;
          IF TG_OP = 'DELETE' THEN
            RETURN OLD;
          END IF;
          RETURN NEW;
        END $$;
        CREATE TRIGGER trg_job_credentials_model_route_immutable
          BEFORE UPDATE OR DELETE ON job_credentials FOR EACH ROW
          EXECUTE FUNCTION protect_model_route_job_binding();
        """
    )
    op.execute(
        """
        CREATE FUNCTION validate_model_target() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE route_provider text; route_observed timestamptz; target_count integer;
        BEGIN
          SELECT provider::text, catalog_observed_at
            INTO route_provider, route_observed
            FROM job_model_routes WHERE route_id = NEW.route_id;
          SELECT count(*) INTO target_count FROM job_model_targets
            WHERE route_id = NEW.route_id;
          IF NEW.harbor_model_name <> route_provider || '/' || NEW.provider_model_id
             OR NEW.price_observed_at <> route_observed
             OR target_count > 32
             OR NOT EXISTS (
               SELECT 1 FROM job_model_targets t
               WHERE t.route_id = NEW.route_id
               HAVING min(t.ordinal) = 0 AND max(t.ordinal) = count(*) - 1
             ) THEN
            RAISE EXCEPTION 'model target order/provider/snapshot is incoherent'
              USING ERRCODE = '23514';
          END IF;
          RETURN NEW;
        END $$;
        CREATE CONSTRAINT TRIGGER trg_job_model_targets_coherent
          AFTER INSERT ON job_model_targets DEFERRABLE INITIALLY DEFERRED
          FOR EACH ROW EXECUTE FUNCTION validate_model_target();
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM job_model_routes)
             OR EXISTS (SELECT 1 FROM job_model_targets) THEN
            RAISE EXCEPTION 'cannot downgrade: admitted model routes exist';
          END IF;
        END $$
        """
    )
    op.execute(
        "DROP TRIGGER trg_job_credentials_model_route_immutable ON job_credentials"
    )
    op.execute("DROP FUNCTION protect_model_route_job_binding()")
    op.execute(
        "DROP TRIGGER trg_user_credentials_model_route_immutable ON user_credentials"
    )
    op.execute("DROP FUNCTION protect_model_route_credential()")
    op.execute("DROP TRIGGER trg_job_model_targets_coherent ON job_model_targets")
    op.execute("DROP FUNCTION validate_model_target()")
    op.execute("DROP TRIGGER trg_job_model_routes_coherent ON job_model_routes")
    op.execute("DROP FUNCTION validate_model_route()")
    op.execute("DROP TRIGGER trg_job_model_targets_immutable ON job_model_targets")
    op.execute("DROP TRIGGER trg_job_model_routes_immutable ON job_model_routes")
    op.execute("DROP FUNCTION reject_model_route_update()")
    op.drop_table("job_model_targets")
    op.drop_table("job_model_routes")
    postgresql.ENUM(name="gateway_kind").drop(op.get_bind(), checkfirst=True)
