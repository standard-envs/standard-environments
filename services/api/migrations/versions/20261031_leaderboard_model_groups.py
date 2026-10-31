"""Keep model-group settings and stable rows separate from legacy comparisons."""

from pathlib import Path
from runpy import run_path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "f34c1d9e7a62"
down_revision = "b3e8f17a4d26"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create independent owner settings and ordered exact-model groups."""
    op.create_table(
        "leaderboard_model_settings",
        sa.Column(
            "id",
            sa.Uuid(),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "custom_benchmark_id",
            sa.Uuid(),
            sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"),
        ),
        sa.Column(
            "dataset_id",
            sa.Uuid(),
            sa.ForeignKey(
                "canonical_dataset_publications.dataset_id", ondelete="CASCADE"
            ),
        ),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column(
            "created_by",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="SET NULL"),
        ),
        sa.Column("definition", JSONB(), nullable=False),
        sa.Column("aggregate_page", JSONB()),
        sa.Column("aggregate_fingerprint", sa.Text()),
        sa.Column("computed_at", sa.DateTime(timezone=True)),
        sa.Column("dirty", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "num_nonnulls(custom_benchmark_id, dataset_id) = 1", name="one_owner"
        ),
        sa.CheckConstraint("kind IN ('benchmark', 'public', 'custom')", name="kind"),
        sa.CheckConstraint(
            "dataset_id IS NULL OR kind != 'custom' OR created_by IS NOT NULL",
            name="custom_creator",
        ),
        sa.CheckConstraint(
            "(kind = 'benchmark') = (custom_benchmark_id IS NOT NULL)",
            name="benchmark_kind",
        ),
    )
    op.create_index(
        "uq_model_settings_benchmark",
        "leaderboard_model_settings",
        ["custom_benchmark_id"],
        unique=True,
        postgresql_where=sa.text("custom_benchmark_id IS NOT NULL"),
    )
    op.create_index(
        "uq_model_settings_public",
        "leaderboard_model_settings",
        ["dataset_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'public'"),
    )
    op.create_index(
        "uq_model_settings_custom",
        "leaderboard_model_settings",
        ["dataset_id", "created_by"],
        unique=True,
        postgresql_where=sa.text("kind = 'custom'"),
    )
    op.create_table(
        "leaderboard_model_groups",
        sa.Column(
            "id",
            sa.Uuid(),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "settings_id",
            sa.Uuid(),
            sa.ForeignKey("leaderboard_model_settings.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("definition", JSONB(), nullable=False),
        sa.UniqueConstraint("settings_id", "group_id"),
    )
    op.create_index(
        "ix_leaderboard_model_groups_settings_id",
        "leaderboard_model_groups",
        ["settings_id"],
    )

    run_path(str(Path(__file__).parents[1] / "model_group_refresh.py"))[
        "upgrade_model_refresh"
    ]()


def downgrade() -> None:
    """Remove independent model setup without changing legacy leaderboard groups."""
    run_path(str(Path(__file__).parents[1] / "model_group_refresh.py"))[
        "downgrade_model_refresh"
    ]()
    op.drop_table("leaderboard_model_groups")
    op.drop_table("leaderboard_model_settings")
