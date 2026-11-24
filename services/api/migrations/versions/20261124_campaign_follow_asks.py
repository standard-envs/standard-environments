"""Keep a campaign follow that failed after its score committed until the worker
finishes it."""

import sqlalchemy as sa
from alembic import op

revision = "c2f0a5b1d7e3"
down_revision = "56b0c2d7e491"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the follow ask queue and the wake its inserts send the worker."""
    op.create_table(
        "campaign_follow_asks",
        sa.Column(
            "ask_id", sa.BigInteger(), sa.Identity(always=True), primary_key=True
        ),
        sa.Column("job_ids", sa.ARRAY(sa.Uuid()), nullable=False),
        sa.Column("campaign_ids", sa.ARRAY(sa.Uuid()), nullable=False),
    )
    op.execute("""
        CREATE FUNCTION wake_campaign_follows() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_notify('ge_live_changes', 'queue:campaign-follows');
            RETURN NULL;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER campaign_follow_asks_wake
        AFTER INSERT ON campaign_follow_asks
        FOR EACH ROW EXECUTE FUNCTION wake_campaign_follows()
    """)


def downgrade() -> None:
    """Drop the follow ask queue and its wake."""
    op.drop_table("campaign_follow_asks")
    op.execute("DROP FUNCTION wake_campaign_follows()")
