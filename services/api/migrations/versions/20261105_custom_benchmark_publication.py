"""Record who published a custom benchmark and when; public means published. A change
to a published row wakes open Community lists."""

import sqlalchemy as sa
from alembic import op

revision = "cbcb6d8445ff"
down_revision = "738f52e4241a"
branch_labels = None
depends_on = None

#: Sends the open `community` live subject: a Community list re-reads on it.
_COMMUNITY_FUNCTION = """
CREATE FUNCTION live_change_community() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('ge_live_changes', 'community');
    RETURN NULL;
END;
$$;
"""


def upgrade() -> None:
    """Add the two nullable columns, the check pairing them with `public`, and the
    index the Community list reads; no benchmark is public before this."""
    op.add_column(
        "custom_benchmarks",
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "custom_benchmarks",
        sa.Column(
            "published_by",
            sa.Text(),
            sa.ForeignKey(
                "users.user_id",
                name=op.f("fk_custom_benchmarks_published_by"),
                ondelete="SET NULL",
            ),
            nullable=True,
        ),
    )
    op.create_check_constraint(
        op.f("ck_custom_benchmarks_published_when_public"),
        "custom_benchmarks",
        "(visibility = 'public') = (published_at IS NOT NULL)",
    )
    op.create_index(
        op.f("ix_custom_benchmarks_published_at"),
        "custom_benchmarks",
        ["published_at"],
        postgresql_where=sa.text("visibility = 'public'"),
    )
    # Only a row that is or was public wakes anyone: creates are private, and a member
    # write stamps `updated_at`, so the card's task count re-reads too.
    op.execute(_COMMUNITY_FUNCTION)
    op.execute(
        """CREATE TRIGGER live_change_community AFTER UPDATE ON custom_benchmarks
            FOR EACH ROW WHEN ((OLD.visibility = 'public' OR NEW.visibility = 'public')
                AND OLD IS DISTINCT FROM NEW)
            EXECUTE FUNCTION live_change_community()"""
    )
    op.execute(
        """CREATE TRIGGER live_change_community_delete AFTER DELETE ON custom_benchmarks
            FOR EACH ROW WHEN (OLD.visibility = 'public')
            EXECUTE FUNCTION live_change_community()"""
    )


def downgrade() -> None:
    """Drop the Community triggers and the check, make every benchmark private again,
    then drop the index and columns."""
    op.execute("DROP TRIGGER live_change_community_delete ON custom_benchmarks")
    op.execute("DROP TRIGGER live_change_community ON custom_benchmarks")
    op.execute("DROP FUNCTION live_change_community()")
    op.drop_constraint(
        op.f("ck_custom_benchmarks_published_when_public"),
        "custom_benchmarks",
        type_="check",
    )
    op.execute(
        "UPDATE custom_benchmarks SET visibility = 'private'"
        " WHERE visibility = 'public'"
    )
    op.drop_index(
        op.f("ix_custom_benchmarks_published_at"), table_name="custom_benchmarks"
    )
    op.drop_column("custom_benchmarks", "published_by")
    op.drop_column("custom_benchmarks", "published_at")
