"""Store each benchmark model setup's page as its ordinary readers see it (ADR-0056).

It mirrors `analyze_model_stats` plus its evidence parts and the answer it was built
on; Zero publishes neither, so it needs no parts-drop trigger."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

revision: str = "2c0ad28c06cb"
down_revision: str | Sequence[str] | None = "0f5f56b23476"
branch_labels = None
depends_on = None

TABLE = "analyze_reader_model_stats"


def upgrade() -> None:
    """Create the readers' setup page table; its foreign keys lock both owner tables
    against writes until this commits, so it ships in a release of its own."""
    op.create_table(
        TABLE,
        sa.Column("settings_id", sa.Uuid(), nullable=False),
        sa.Column("benchmark_id", sa.Uuid(), nullable=False),
        sa.Column(
            "board_id",
            sa.Uuid(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("trial_ids", ARRAY(sa.Uuid()), nullable=False),
        sa.Column("run_group_ids", ARRAY(sa.Uuid()), nullable=False),
        sa.Column(
            "computed_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("page", JSONB(), nullable=True),
        sa.Column("task_ids", ARRAY(sa.Uuid()), nullable=True),
        sa.Column("named_run_group_ids", ARRAY(sa.Uuid()), nullable=True),
        sa.Column("page_trial_ids", ARRAY(sa.Uuid()), nullable=True),
        sa.Column("page_id", sa.Uuid(), nullable=True),
        sa.Column("page_orders", JSONB(), nullable=True),
        # Review finding shown invalid (add it to the flag triggers): they keep the
        # flags Zero publishes current, Zero does not publish this table, and a read
        # takes its flags from `scores_state`, so nothing reads these two columns.
        sa.Column(
            "scores_updating", sa.Boolean(), server_default=sa.false(), nullable=False
        ),
        sa.Column(
            "scores_stale", sa.Boolean(), server_default=sa.false(), nullable=False
        ),
        sa.Column("evidence_parts", JSONB(), nullable=True),
        sa.Column("reader_generation", sa.BigInteger(), nullable=True),
        sa.Column("base_generation", sa.BigInteger(), nullable=True),
        sa.Column("owner_computed_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("settings_id", name=f"pk_{TABLE}"),
        sa.ForeignKeyConstraint(
            ["settings_id"],
            ["leaderboard_model_settings.id"],
            ondelete="CASCADE",
            name=f"fk_{TABLE}_settings_id",
        ),
        sa.ForeignKeyConstraint(
            ["benchmark_id"],
            ["custom_benchmarks.benchmark_id"],
            ondelete="CASCADE",
            name=f"fk_{TABLE}_benchmark_id",
        ),
        sa.UniqueConstraint("board_id", name=f"uq_{TABLE}_board_id"),
    )
    # A benchmark's deletion finds its rows through the cascade by this column.
    op.create_index(f"ix_{TABLE}_benchmark_id", TABLE, ["benchmark_id"])
    op.create_index(f"ix_{TABLE}_page_id", TABLE, ["page_id"])


def downgrade() -> None:
    """Drop the readers' setup page table; nothing else refers to it."""
    op.drop_table(TABLE)
