"""Persist Studio load identities and outcomes with owner-scoped change events."""

import sqlalchemy as sa
from alembic import op

revision = "c8204f59a7e6"
down_revision = "9e4b7a1c3d62"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create one load row per endpoint and notify only when its stored facts change."""
    op.create_table(
        "studio_load_jobs",
        sa.Column("endpoint_id", sa.Uuid(), primary_key=True),
        sa.Column("load_request_id", sa.Text(), nullable=False),
        sa.Column("gateway_alias", sa.Text(), nullable=False),
        sa.Column("model_id", sa.Text(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column(
            "started_by_worker", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column("failure_consumed_by_job_id", sa.Uuid(), nullable=True),
        sa.ForeignKeyConstraint(
            ["endpoint_id"], ["model_endpoints.endpoint_id"], ondelete="CASCADE"
        ),
        sa.CheckConstraint(
            "state IN ('loading', 'loaded', 'failed')", name="state_valid"
        ),
    )
    # A parent deletion already notifies its owner; its cascaded child delete
    # cannot find the parent row and needs no second owner lookup path.
    op.execute(
        """
        CREATE FUNCTION live_change_studio_load_jobs() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            old_endpoint uuid;
            new_endpoint uuid;
            subject text;
        BEGIN
            IF TG_OP <> 'INSERT' THEN old_endpoint := OLD.endpoint_id; END IF;
            IF TG_OP <> 'DELETE' THEN new_endpoint := NEW.endpoint_id; END IF;
            FOR subject IN
                SELECT DISTINCT 'endpoints:' || e.user_id
                FROM model_endpoints e
                WHERE e.endpoint_id IN (old_endpoint, new_endpoint)
            LOOP
                PERFORM pg_notify('ge_live_changes', subject);
            END LOOP;
            RETURN NULL;
        END $$
        """
    )
    op.execute(
        """CREATE TRIGGER live_change_write
        AFTER INSERT OR DELETE ON studio_load_jobs
        FOR EACH ROW EXECUTE FUNCTION live_change_studio_load_jobs()"""
    )
    op.execute(
        """CREATE TRIGGER live_change_update AFTER UPDATE ON studio_load_jobs
        FOR EACH ROW WHEN (
            (OLD.endpoint_id, OLD.load_request_id, OLD.gateway_alias, OLD.model_id,
             OLD.started_at, OLD.state, OLD.error) IS DISTINCT FROM
            (NEW.endpoint_id, NEW.load_request_id, NEW.gateway_alias, NEW.model_id,
             NEW.started_at, NEW.state, NEW.error)
        ) EXECUTE FUNCTION live_change_studio_load_jobs()"""
    )


def downgrade() -> None:
    """Drop the load rows and their change notifications."""
    op.drop_table("studio_load_jobs")
    op.execute("DROP FUNCTION live_change_studio_load_jobs()")
