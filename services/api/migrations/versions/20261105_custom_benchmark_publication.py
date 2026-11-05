"""Record who published a custom benchmark and when; public means published."""

import sqlalchemy as sa
from alembic import op

revision = "cbcb6d8445ff"
down_revision = "738f52e4241a"
branch_labels = None
depends_on = None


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


def downgrade() -> None:
    """Drop the check, make every benchmark private again, then drop the index and
    columns."""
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
