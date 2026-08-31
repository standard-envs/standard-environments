"""159: backfill source publication dates for admitted benchmark datasets.

Revision ID: 159a1b2c3d4e; revises: 154c1b2c3d4e.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "159a1b2c3d4e"
down_revision: str | Sequence[str] | None = "154c1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "UPDATE canonical_dataset_publications "
        "SET source_published_at = CASE name "
        "WHEN 'ace-bench/ace-bench' THEN TIMESTAMPTZ '2025-02-26 08:50:50+00' "
        "WHEN 'aime/aime' THEN TIMESTAMPTZ '2025-11-26 11:28:14+00' "
        "WHEN 'arcprize/arc-agi-2' THEN TIMESTAMPTZ '2025-12-09 00:16:20+00' "
        "WHEN 'bigcodebench-hard/bigcodebench-hard' "
        "THEN TIMESTAMPTZ '2024-06-05 08:03:11+00' "
        "WHEN 'bird-bench/bird-bench' THEN TIMESTAMPTZ '2025-11-07 14:26:36+00' "
        "WHEN 'facebook/principia-bench' THEN TIMESTAMPTZ '2025-12-18 18:33:01+00' "
        "WHEN 'hil-bench/hil-bench' THEN TIMESTAMPTZ '2026-03-27 21:37:36+00' "
        "WHEN 'lab-bench/lab-bench' THEN TIMESTAMPTZ '2024-07-13 02:48:45+00' "
        "WHEN 'kumo/kumo' THEN TIMESTAMPTZ '2026-03-02 04:25:10+00' "
        "WHEN 'mercor/apex-v1-extended' THEN TIMESTAMPTZ '2025-11-18 19:39:30+00' "
        "WHEN 'octobench/octobench' THEN TIMESTAMPTZ '2026-01-15 07:33:25+00' "
        "WHEN 'omnimath/omnimath' THEN TIMESTAMPTZ '2024-09-14 06:45:45+00' "
        "WHEN 'rar-medicine/rar-medicine' THEN TIMESTAMPTZ '2026-02-23 23:31:36+00' "
        "WHEN 'rar-science/rar-science' THEN TIMESTAMPTZ '2026-02-23 23:34:24+00' "
        "WHEN 'spreadsheetbench-verified/spreadsheetbench-verified' "
        "THEN TIMESTAMPTZ '2024-06-07 05:53:15+00' "
        "WHEN 'surgeai/chartography' THEN TIMESTAMPTZ '2026-07-14 15:38:20+00' "
        "WHEN 'surgeai/complex-constraints' THEN TIMESTAMPTZ '2026-06-03 16:25:21+00' "
        "WHEN 'tutorbench/tutorbench' THEN TIMESTAMPTZ '2025-10-07 18:58:54+00' "
        "WHEN 'yale-nlp/financemath' THEN TIMESTAMPTZ '2024-08-10 23:13:08+00' "
        "END "
        "WHERE source_published_at IS NULL AND name IN ("
        "'ace-bench/ace-bench','aime/aime','arcprize/arc-agi-2',"
        "'bigcodebench-hard/bigcodebench-hard','bird-bench/bird-bench',"
        "'facebook/principia-bench','hil-bench/hil-bench','lab-bench/lab-bench',"
        "'kumo/kumo',"
        "'mercor/apex-v1-extended','octobench/octobench','omnimath/omnimath',"
        "'rar-medicine/rar-medicine','rar-science/rar-science',"
        "'spreadsheetbench-verified/spreadsheetbench-verified',"
        "'surgeai/chartography','surgeai/complex-constraints',"
        "'tutorbench/tutorbench','yale-nlp/financemath')"
    )


def downgrade() -> None:
    # Publication dates are source facts, not schema state. Do not erase a value
    # that may also have been resolved independently after this migration ran.
    pass
