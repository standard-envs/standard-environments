"""Store private Standard group partitions and evidence (STA-879a)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

revision: str = "879a6b3e4d21"
down_revision: str | Sequence[str] | None = "1034ad5e001a"
branch_labels = None
depends_on = None

TABLE = "analyze_reader_group_stats"


def upgrade() -> None:
    """Create the readers' group pages. The foreign key locks custom_benchmarks
    against writes until this commits, so it ships in a release of its own."""
    op.create_table(
        TABLE,
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("partition_id", sa.Text(), nullable=False),
        sa.Column("group_position", sa.Integer(), nullable=False),
        sa.Column("revision", sa.Text(), nullable=True),
        sa.Column("is_default", sa.Boolean(), nullable=False),
        sa.Column("partition_count", sa.Integer(), nullable=False),
        sa.Column("definition_digest", sa.Text(), nullable=False),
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
        sa.Column(
            "scores_updating", sa.Boolean(), server_default=sa.false(), nullable=False
        ),
        sa.Column(
            "scores_stale", sa.Boolean(), server_default=sa.false(), nullable=False
        ),
        sa.Column("evidence_parts", JSONB(), nullable=True),
        sa.Column("reader_generation", sa.BigInteger(), nullable=True),
        sa.Column("base_generation", sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint(
            "benchmark_id", "group_id", "partition_id", name=f"pk_{TABLE}"
        ),
        sa.ForeignKeyConstraint(
            ["benchmark_id"],
            ["custom_benchmarks.benchmark_id"],
            ondelete="CASCADE",
            name=f"fk_{TABLE}_benchmark_id",
        ),
        sa.UniqueConstraint("board_id", name=f"uq_{TABLE}_board_id"),
    )
    op.create_index(f"ix_{TABLE}_page_id", TABLE, ["page_id"])


def downgrade() -> None:
    """Drop the readers' Standard pages and their evidence."""
    op.drop_table(TABLE)
