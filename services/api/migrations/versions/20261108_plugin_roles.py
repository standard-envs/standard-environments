"""A plugin may declare roles: each role's pick, a launch's picks, and a gateway route
per role."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "c4a8f1d27e93"
down_revision = "7b2e9c41a5d8"
branch_labels = None
depends_on = None

ROUTES = "plugin_run_gateway_routes"


def upgrade() -> None:
    """Add the role tables; key routes by (run, role) and name each by its own id."""
    op.create_table(
        "plugin_role_settings",
        sa.Column("plugin", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("agent", sa.Text(), nullable=True),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("picked_model", sa.Text(), nullable=True),
        sa.Column(
            "agent_options",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("credential_id", sa.Uuid(), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["plugin"],
            ["plugin_settings.plugin"],
            name=op.f("fk_plugin_role_settings_plugin"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["credential_id"],
            ["user_credentials.credential_id"],
            name=op.f("fk_plugin_role_settings_credential_id"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("plugin", "role", name=op.f("pk_plugin_role_settings")),
    )
    op.create_table(
        "analysis_role_picks",
        sa.Column("analysis_id", sa.Uuid(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("agent", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("picked_model", sa.Text(), nullable=True),
        sa.Column("effort", sa.Text(), nullable=True),
        sa.Column("credential_id", sa.Uuid(), nullable=True),
        sa.ForeignKeyConstraint(
            ["analysis_id"],
            ["analyses.analysis_id"],
            name=op.f("fk_analysis_role_picks_analysis_id"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["credential_id"],
            ["user_credentials.credential_id"],
            name=op.f("fk_analysis_role_picks_credential_id"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint(
            "analysis_id", "role", name=op.f("pk_analysis_role_picks")
        ),
    )
    op.create_index(
        "ix_analysis_role_picks_credential", "analysis_role_picks", ["credential_id"]
    )
    # Every route so far is the default role's, named by its run's own id.
    op.add_column(
        ROUTES,
        sa.Column("role", sa.Text(), server_default="default", nullable=False),
    )
    op.add_column(ROUTES, sa.Column("route_id", sa.Uuid(), nullable=True))
    op.execute(f"UPDATE {ROUTES} SET route_id = run_id")
    op.alter_column(ROUTES, "route_id", nullable=False)
    # The API still running when this lands writes routes with no `route_id`.
    op.execute(
        """
        CREATE FUNCTION plugin_route_id_from_run() RETURNS trigger AS $$
        BEGIN
            NEW.route_id := COALESCE(NEW.route_id, NEW.run_id);
            RETURN NEW;
        END
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        f"""
        CREATE TRIGGER plugin_route_id_from_run BEFORE INSERT ON {ROUTES}
        FOR EACH ROW EXECUTE FUNCTION plugin_route_id_from_run()
        """
    )
    op.create_unique_constraint(
        op.f("uq_plugin_run_gateway_routes_route_id"), ROUTES, ["route_id"]
    )
    op.drop_constraint(op.f("pk_plugin_run_gateway_routes"), ROUTES, type_="primary")
    op.create_primary_key(
        op.f("pk_plugin_run_gateway_routes"), ROUTES, ["run_id", "role"]
    )


def downgrade() -> None:
    """Drop the roles' rows, keep each run's default route, and drop the new tables."""
    op.execute(f"DROP TRIGGER plugin_route_id_from_run ON {ROUTES}")
    op.execute("DROP FUNCTION plugin_route_id_from_run()")
    op.execute(f"DELETE FROM {ROUTES} WHERE role <> 'default'")
    op.drop_constraint(op.f("pk_plugin_run_gateway_routes"), ROUTES, type_="primary")
    op.create_primary_key(op.f("pk_plugin_run_gateway_routes"), ROUTES, ["run_id"])
    op.drop_constraint(
        op.f("uq_plugin_run_gateway_routes_route_id"), ROUTES, type_="unique"
    )
    op.drop_column(ROUTES, "route_id")
    op.drop_column(ROUTES, "role")
    op.drop_table("analysis_role_picks")
    op.drop_table("plugin_role_settings")
