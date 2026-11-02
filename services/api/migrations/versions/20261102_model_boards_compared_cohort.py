"""Mark each stored model setup board, so its next read rebuilds it over every group
with attempts rather than complete groups only; a definition mark stays one."""

from alembic import op

revision = "e4a9c7d21f58"
down_revision = "b8c2d4e6f1a3"
branch_labels = None
depends_on = None

#: The tables holding a model setup's stored board.
_TABLES = ("analyze_model_stats", "analyze_dataset_model_stats")


def upgrade() -> None:
    """Write a data mark on every stored model setup board, keeping a definition one."""
    for table in _TABLES:
        op.execute(
            "INSERT INTO analyze_board_parts (board_id, part, digest, value) "
            f"SELECT board_id, '[\"stale\"]', clock_timestamp()::text, "
            f'\'{{"why": "data"}}\'::jsonb FROM {table} '
            "ON CONFLICT (board_id, part) DO UPDATE SET digest = EXCLUDED.digest"
        )


def downgrade() -> None:
    """Leave the marks: each only asks for a rebuild, which the older code also runs."""
