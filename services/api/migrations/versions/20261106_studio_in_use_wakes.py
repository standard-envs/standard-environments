"""Wake Studio loads after committed job, route, or endpoint-model changes."""

from alembic import op

revision = "9f3d7a2c4e61"
down_revision = "4f7c2a9e1b63"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Notify the affected waiters without querying another transaction's rows."""
    op.execute(
        """
        CREATE FUNCTION studio_in_use_dependency() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
          PERFORM pg_notify('ge_live_changes', 'studio-in-use:jobs');
          RETURN NULL;
        END $$
        """
    )
    op.execute(
        """
        CREATE FUNCTION studio_in_use_model() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF TG_OP <> 'INSERT' THEN
            PERFORM pg_notify('ge_live_changes', 'studio-in-use:' || OLD.endpoint_id);
          END IF;
          IF TG_OP <> 'DELETE' THEN
            PERFORM pg_notify('ge_live_changes', 'studio-in-use:' || NEW.endpoint_id);
          END IF;
          RETURN NULL;
        END $$
        """
    )
    for table, function in (
        ("job_submissions", "dependency"),
        ("job_gateway_routes", "dependency"),
        ("endpoint_models", "model"),
    ):
        op.execute(
            f"CREATE TRIGGER studio_in_use_write AFTER INSERT OR DELETE ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION studio_in_use_{function}()"
        )
    for table, function, columns in (
        ("job_submissions", "dependency", ("status", "terminal_status")),
        (
            "job_gateway_routes",
            "dependency",
            ("job_id", "model", "deployment_alias", "judge_model"),
        ),
        (
            "endpoint_models",
            "model",
            ("endpoint_id", "gateway_alias", "legacy_gateway_alias"),
        ),
    ):
        old = ", ".join(f"OLD.{column}" for column in columns)
        new = ", ".join(f"NEW.{column}" for column in columns)
        op.execute(
            f"CREATE TRIGGER studio_in_use_update AFTER UPDATE OF {', '.join(columns)} "
            f"ON {table} "
            f"FOR EACH ROW WHEN (({old}) IS DISTINCT FROM ({new})) "
            f"EXECUTE FUNCTION studio_in_use_{function}()"
        )


def downgrade() -> None:
    """Remove the endpoint-use notifications."""
    for table in ("job_submissions", "job_gateway_routes", "endpoint_models"):
        op.execute(f"DROP TRIGGER studio_in_use_update ON {table}")
        op.execute(f"DROP TRIGGER studio_in_use_write ON {table}")
    for function in ("dependency", "model"):
        op.execute(f"DROP FUNCTION studio_in_use_{function}()")
