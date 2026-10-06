"""Keep one gateway entry per login and model: a registration table, and job routes may share an entry."""

import sqlalchemy as sa
from alembic import op

revision = "e6a1c4d8b702"
down_revision = "d3f4a7b9c015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the registration table; an entry name is no longer one job's."""
    op.create_table(
        "gateway_login_models",
        sa.Column("deployment_alias", sa.Text(), nullable=False),
        sa.Column("gateway_id", sa.Text(), nullable=False),
        sa.Column("credential_id", sa.Uuid(), nullable=False),
        sa.Column("upstream_model", sa.Text(), nullable=False),
        sa.Column("api_base", sa.Text(), nullable=False),
        sa.Column("credential_secret_ref", sa.Text(), nullable=False),
        sa.Column("input_cost_per_token", sa.Float(), nullable=False),
        sa.Column("output_cost_per_token", sa.Float(), nullable=False),
        sa.Column("cache_read_input_token_cost", sa.Float(), nullable=True),
        sa.Column("cache_creation_input_token_cost", sa.Float(), nullable=True),
        sa.Column("registered_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["credential_id"],
            ["user_credentials.credential_id"],
            name=op.f("fk_gateway_login_models_credential_id_user_credentials"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint(
            "deployment_alias", name=op.f("pk_gateway_login_models")
        ),
    )
    op.create_index(
        "ix_gateway_login_models_credential_id",
        "gateway_login_models",
        ["credential_id"],
    )
    op.drop_constraint(
        op.f("uq_job_gateway_routes_deployment_alias"),
        "job_gateway_routes",
        type_="unique",
    )


def downgrade() -> None:
    """Give each own-key route a per-job entry name again and drop the table; refused
    while the gateway still holds a login's entry or an own-key run is unreleased."""
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM gateway_login_models WHERE removed_at IS NULL
          ) OR EXISTS (
            SELECT 1 FROM job_gateway_routes
            WHERE funding_route = 'byo_api_key' AND released_at IS NULL
          ) THEN
            RAISE EXCEPTION 'cannot downgrade: own-key gateway entries exist';
          END IF;
        END $$
        """
    )
    op.execute(
        "UPDATE job_gateway_routes SET deployment_alias = 'ge-ci-' || "
        "replace(job_id::text, '-', '') WHERE deployment_alias IS NOT NULL"
    )
    op.create_unique_constraint(
        op.f("uq_job_gateway_routes_deployment_alias"),
        "job_gateway_routes",
        ["deployment_alias"],
    )
    op.drop_index(
        "ix_gateway_login_models_credential_id", table_name="gateway_login_models"
    )
    op.drop_table("gateway_login_models")
