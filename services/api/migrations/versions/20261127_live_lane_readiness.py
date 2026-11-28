"""Wake open lane pickers when a deployment's Batch readiness changes."""

from alembic import op

revision = "8a4841b9ac79"
down_revision = "e91a76c4b2d8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Notify on committed policy selections and visible check changes."""
    op.execute("""
        CREATE FUNCTION live_lane_readiness() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_notify(
                'ge_live_changes',
                'lane_readiness:' || CASE WHEN TG_OP = 'DELETE'
                                         THEN OLD.deployment ELSE NEW.deployment END
            );
            RETURN NULL;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER live_lane_policy_write
        AFTER INSERT OR DELETE ON runner_preparation_policies
        FOR EACH ROW EXECUTE FUNCTION live_lane_readiness()
    """)
    op.execute("""
        CREATE TRIGGER live_lane_policy_update
        AFTER UPDATE ON runner_preparation_policies
        FOR EACH ROW WHEN (
            (OLD.preparation_identity, OLD.configured_reference, OLD.updated_at)
            IS DISTINCT FROM
            (NEW.preparation_identity, NEW.configured_reference, NEW.updated_at)
        )
        EXECUTE FUNCTION live_lane_readiness()
    """)
    op.execute("""
        CREATE TRIGGER live_lane_check_insert AFTER INSERT ON runner_contract_checks
        FOR EACH ROW WHEN (NEW.checked_at IS NOT NULL)
        EXECUTE FUNCTION live_lane_readiness()
    """)
    op.execute("""
        CREATE TRIGGER live_lane_check_delete AFTER DELETE ON runner_contract_checks
        FOR EACH ROW WHEN (OLD.checked_at IS NOT NULL)
        EXECUTE FUNCTION live_lane_readiness()
    """)
    op.execute("""
        CREATE TRIGGER live_lane_check_update AFTER UPDATE ON runner_contract_checks
        FOR EACH ROW WHEN (
            (OLD.checked_at IS NOT NULL OR NEW.checked_at IS NOT NULL)
            AND (OLD.checked_at IS NOT NULL, OLD.reason,
                 OLD.preparation_identity, OLD.policy_updated_at)
            IS DISTINCT FROM (NEW.checked_at IS NOT NULL, NEW.reason,
                              NEW.preparation_identity, NEW.policy_updated_at)
        )
        EXECUTE FUNCTION live_lane_readiness()
    """)


def downgrade() -> None:
    """Remove the readiness notifications and keep the stored results."""
    op.execute("DROP TRIGGER live_lane_check_update ON runner_contract_checks")
    op.execute("DROP TRIGGER live_lane_check_delete ON runner_contract_checks")
    op.execute("DROP TRIGGER live_lane_check_insert ON runner_contract_checks")
    op.execute("DROP TRIGGER live_lane_policy_update ON runner_preparation_policies")
    op.execute("DROP TRIGGER live_lane_policy_write ON runner_preparation_policies")
    op.execute("DROP FUNCTION live_lane_readiness()")
