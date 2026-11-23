"""Store a dataset's leaderboard rounds, to be built beside the live read.
Revision ID: 86641f090fe7."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

revision = "86641f090fe7"
down_revision = "d1a7c3e59b24"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the header and its rows; the header's delete drops its board parts."""
    op.create_table(
        "stored_dataset_rounds",
        sa.Column("dataset_id", sa.Uuid(), nullable=False),
        sa.Column(
            "board_id",
            sa.Uuid(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "computed_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("stored_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("task_count", sa.Integer(), nullable=True),
        sa.Column("task_ids", ARRAY(sa.Uuid()), nullable=False),
        sa.Column("trial_ids", ARRAY(sa.Uuid()), nullable=False),
        sa.ForeignKeyConstraint(
            ["dataset_id"],
            ["canonical_dataset_publications.dataset_id"],
            name=op.f("fk_stored_dataset_rounds_dataset_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("dataset_id", name=op.f("pk_stored_dataset_rounds")),
        sa.UniqueConstraint("board_id", name=op.f("uq_stored_dataset_rounds_board_id")),
    )
    op.execute(
        "CREATE TRIGGER analyze_board_parts_drop AFTER DELETE ON stored_dataset_rounds "
        "REFERENCING OLD TABLE AS gone FOR EACH STATEMENT "
        "EXECUTE FUNCTION analyze_board_parts_drop()"
    )
    op.create_table(
        "stored_dataset_round_rows",
        sa.Column("dataset_id", sa.Uuid(), nullable=False),
        sa.Column("config_digest", sa.Text(), nullable=False),
        sa.Column("round_pool", sa.Text(), nullable=False),
        sa.Column("round_number", sa.Integer(), nullable=False),
        sa.Column("complete", sa.Boolean(), nullable=False),
        sa.Column("score", sa.Float(), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("covered_tasks", sa.Integer(), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column("missing_ordinals", ARRAY(sa.Integer()), nullable=True),
        sa.ForeignKeyConstraint(
            ["dataset_id"],
            ["stored_dataset_rounds.dataset_id"],
            name=op.f("fk_stored_dataset_round_rows_dataset_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "dataset_id",
            "config_digest",
            "round_pool",
            "round_number",
            name=op.f("pk_stored_dataset_round_rows"),
        ),
    )
    op.create_index(
        "ix_stored_dataset_round_rows_ranked",
        "stored_dataset_round_rows",
        [
            "dataset_id",
            sa.text("score DESC"),
            sa.text("completed_at DESC"),
            "config_digest",
            "round_pool",
            "round_number",
        ],
        postgresql_where=sa.text("complete"),
    )
    op.create_index(
        "ix_stored_dataset_round_rows_nearest",
        "stored_dataset_round_rows",
        [
            "dataset_id",
            sa.text("covered_tasks DESC"),
            "round_number",
            sa.text("completed_at DESC"),
            "config_digest",
            "round_pool",
        ],
        postgresql_where=sa.text("NOT complete"),
    )


def downgrade() -> None:
    """Drop the rows, then the header and its trigger."""
    op.drop_table("stored_dataset_round_rows")
    op.drop_table("stored_dataset_rounds")
