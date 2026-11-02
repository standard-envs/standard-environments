"""Mark every stored model setup as `mark_setups` does, and each Standard board that
compares an incomplete run group (`RECORDED` changes it); definition marks stay."""

from alembic import op

revision = "e4a9c7d21f58"
down_revision = "b8c2d4e6f1a3"
branch_labels = None
depends_on = None

#: The tables holding a model setup's stored board.
_TABLES = ("analyze_model_stats", "analyze_dataset_model_stats")
#: The tables holding a Standard group's stored board.
_STANDARD = ("analyze_group_stats", "analyze_dataset_stats")
#: A Standard board's stored document names an incomplete run group in its compared set;
#: one comparing only complete ones has a reward on every task, so `RECORDED` adds none.
_PARTLY_COMPLETE = """EXISTS (
  SELECT 1 FROM jsonb_array_elements(p.value -> 'configurations') c
   WHERE NOT coalesce((c ->> 'complete')::boolean, false)
     AND c ->> 'key' IN (
       SELECT jsonb_array_elements_text(p.value -> 'compared' -> 'configs')))"""


def upgrade() -> None:
    """Dirty every stored model setup and mark its board for data, and mark the Standard
    boards `RECORDED` changes, keeping a definition mark."""
    for table in _TABLES:
        op.execute(
            "UPDATE leaderboard_model_settings SET dirty = true, "
            "updated_at = clock_timestamp() "
            f"WHERE id IN (SELECT settings_id FROM {table})"
        )
        op.execute(
            "INSERT INTO analyze_board_parts (board_id, part, digest, value) "
            f"SELECT board_id, '[\"stale\"]', clock_timestamp()::text, "
            f'\'{{"why": "data"}}\'::jsonb FROM {table} '
            "ON CONFLICT (board_id, part) DO UPDATE SET digest = EXCLUDED.digest"
        )
    for table in _STANDARD:
        op.execute(
            "INSERT INTO analyze_board_parts (board_id, part, digest, value) "
            "SELECT p.board_id, '[\"stale\"]', clock_timestamp()::text, "
            '\'{"why": "data"}\'::jsonb FROM analyze_board_parts p '
            f"WHERE p.part = '[\"board\"]' AND p.board_id IN "
            f"(SELECT board_id FROM {table}) AND {_PARTLY_COMPLETE} "
            "ON CONFLICT (board_id, part) DO UPDATE SET digest = EXCLUDED.digest"
        )


def downgrade() -> None:
    """Leave the marks: each only asks for a rebuild, which the older code also runs."""
