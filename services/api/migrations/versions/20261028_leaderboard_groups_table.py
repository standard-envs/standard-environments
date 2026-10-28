"""Move each custom benchmark's saved leaderboard groups from its JSONB list into
`leaderboard_groups` rows, one per group in the list's order."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "5e1b7c2d9a40"
down_revision = "1c4cfda5fa5c"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the table, copy every saved list into rows, then drop the column."""
    op.create_table(
        "leaderboard_groups",
        sa.Column(
            "id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("custom_benchmark_id", sa.Uuid(), nullable=True),
        sa.Column("dataset_id", sa.Uuid(), nullable=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("created_by", sa.Text(), nullable=True),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("definition", JSONB(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "num_nonnulls(custom_benchmark_id, dataset_id) = 1",
            name=op.f("ck_leaderboard_groups_one_owner"),
        ),
        sa.CheckConstraint(
            "kind IN ('benchmark', 'public', 'custom')",
            name=op.f("ck_leaderboard_groups_kind"),
        ),
        sa.CheckConstraint(
            "(kind = 'benchmark') = (custom_benchmark_id IS NOT NULL)",
            name=op.f("ck_leaderboard_groups_benchmark_kind"),
        ),
        sa.ForeignKeyConstraint(
            ["custom_benchmark_id"],
            ["custom_benchmarks.benchmark_id"],
            name=op.f("fk_leaderboard_groups_custom_benchmark_id"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["dataset_id"],
            ["canonical_dataset_publications.dataset_id"],
            name=op.f("fk_leaderboard_groups_dataset_id"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.user_id"],
            name=op.f("fk_leaderboard_groups_created_by"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_leaderboard_groups")),
        sa.UniqueConstraint(
            "custom_benchmark_id",
            "group_id",
            name=op.f("uq_leaderboard_groups_custom_benchmark_id_group_id"),
        ),
        sa.UniqueConstraint(
            "dataset_id",
            "group_id",
            name=op.f("uq_leaderboard_groups_dataset_id_group_id"),
        ),
    )
    op.execute(
        "INSERT INTO leaderboard_groups"
        " (group_id, custom_benchmark_id, kind, position, definition)"
        " SELECT CAST(e.entry ->> 'group_id' AS uuid), b.benchmark_id, 'benchmark',"
        " e.ordinal - 1, e.entry"
        " FROM custom_benchmarks b, jsonb_array_elements(b.leaderboard_groups)"
        " WITH ORDINALITY AS e(entry, ordinal)"
        " WHERE b.leaderboard_groups IS NOT NULL"
    )
    op.drop_column("custom_benchmarks", "leaderboard_groups")


def downgrade() -> None:
    """Rebuild each benchmark's list from its rows in order, then drop the table."""
    op.add_column(
        "custom_benchmarks",
        sa.Column("leaderboard_groups", JSONB(), nullable=True),
    )
    op.execute(
        "UPDATE custom_benchmarks b SET leaderboard_groups = g.listed"
        " FROM (SELECT custom_benchmark_id,"
        " jsonb_agg(definition ORDER BY position) AS listed"
        " FROM leaderboard_groups WHERE custom_benchmark_id IS NOT NULL"
        " GROUP BY custom_benchmark_id) g"
        " WHERE g.custom_benchmark_id = b.benchmark_id"
    )
    op.drop_table("leaderboard_groups")
