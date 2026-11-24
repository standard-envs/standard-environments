"""Keep a comparison measure that failed or found no event until the worker finishes
it."""

import sqlalchemy as sa
from alembic import op

revision = "d5a31c7e9b24"
down_revision = "c2f0a5b1d7e3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the comparison ask queue and the wake its inserts send the worker."""
    op.create_table(
        "comparison_asks",
        sa.Column(
            "ask_id", sa.BigInteger(), sa.Identity(always=True), primary_key=True
        ),
        sa.Column("job_ids", sa.ARRAY(sa.Uuid()), nullable=False),
        sa.Column("comparison_ids", sa.ARRAY(sa.Uuid()), nullable=False),
    )
    op.execute("""
        CREATE FUNCTION wake_comparison_asks() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_notify('ge_live_changes', 'queue:comparison-asks');
            RETURN NULL;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER comparison_asks_wake
        AFTER INSERT ON comparison_asks
        FOR EACH ROW EXECUTE FUNCTION wake_comparison_asks()
    """)


def downgrade() -> None:
    """Drop the comparison ask queue and its wake."""
    op.drop_table("comparison_asks")
    op.execute("DROP FUNCTION wake_comparison_asks()")
