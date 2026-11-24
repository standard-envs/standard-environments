"""Wake the control worker when a campaign deadline becomes pending."""

from alembic import op

revision = "f6d09b4e8c21"
down_revision = "d5a31c7e9b24"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Send a committed wake only for a new start or claim deadline."""
    op.execute("""
        CREATE FUNCTION wake_campaign_expiry() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                IF OLD.group_id IS NULL AND OLD.state <> 'open'
                   AND OLD.claimed_at IS NOT DISTINCT FROM NEW.claimed_at
                   AND OLD.join_key IS NOT DISTINCT FROM NEW.join_key THEN
                    RETURN NULL;
                END IF;
            END IF;
            PERFORM pg_notify('ge_live_changes', 'queue:campaign-expiry');
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER campaign_expiry_wake
        AFTER INSERT ON campaigns FOR EACH ROW
        WHEN (NEW.status = 'starting') EXECUTE FUNCTION wake_campaign_expiry()
    """)
    op.execute("""
        CREATE TRIGGER campaign_expiry_wake
        AFTER INSERT OR UPDATE OF group_id, state, claimed_at, join_key
        ON campaign_tasks FOR EACH ROW
        WHEN (
            NEW.group_id IS NULL AND NEW.state <> 'open' AND NEW.claimed_at IS NOT NULL
        ) EXECUTE FUNCTION wake_campaign_expiry()
    """)


def downgrade() -> None:
    """Remove the wake triggers without altering pending work."""
    op.execute("DROP TRIGGER campaign_expiry_wake ON campaign_tasks")
    op.execute("DROP TRIGGER campaign_expiry_wake ON campaigns")
    op.execute("DROP FUNCTION wake_campaign_expiry()")
