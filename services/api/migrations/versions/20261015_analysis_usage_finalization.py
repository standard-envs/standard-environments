"""Retain first observed final token counts independently of deleted reports."""

import sqlalchemy as sa
from alembic import op

revision = "a928f610c015"
down_revision = "f928d610b154"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create an immutable final-usage record without a cascading parent key."""
    op.create_table(
        "analysis_usage_finalizations",
        sa.Column("analysis_id", sa.Uuid(), primary_key=True),
        sa.Column("input_tokens", sa.BigInteger()),
        sa.Column("cached_input_tokens", sa.BigInteger()),
        sa.Column("output_tokens", sa.BigInteger()),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.execute("""
        CREATE FUNCTION protect_analysis_usage_finalization() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'analysis final usage is immutable';
        END;
        $$ LANGUAGE plpgsql;
        CREATE TRIGGER analysis_usage_finalization_immutable BEFORE UPDATE OR DELETE
        ON analysis_usage_finalizations FOR EACH ROW
        EXECUTE FUNCTION protect_analysis_usage_finalization();
    """)


def downgrade() -> None:
    """Remove final-usage records and their immutability guard."""
    op.drop_table("analysis_usage_finalizations")
    op.execute("DROP FUNCTION protect_analysis_usage_finalization()")
