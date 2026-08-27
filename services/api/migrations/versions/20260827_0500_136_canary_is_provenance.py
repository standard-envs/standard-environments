"""136*: canary is provenance, not a gate conjunct.

Principal ruling (2026-08-27, closing ticket 135 item 5): `canary_present`
is contamination provenance, not a check. Counting it in the generated
`passed` column made `GateOutcome.PASSING` unreachable for every imported
benchmark task -- imports legitimately carry no canary of ours. The field
stays recorded and displayed; it just stops deciding anything.

A generated column cannot be altered in place, so both `passed` columns
(task and draft gate results) are dropped and recreated without the canary
conjunct. `ge_core.models.task.gate_passed`/`gate_outcome` changed in the
same commit; `test_generated_passed_matches_ge_core` holds the pair.

(*numbered after migration 135a1b2c3d4e, not ticket 136.)

Revision ID: 136a1b2c3d4e
Revises: 135a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "136a1b2c3d4e"
down_revision: str | None = "135a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BASE = (
    "gate_error IS NULL "
    "AND COALESCE(nop_exceptions, 0) = 0 "
    "AND COALESCE(oracle_exceptions, 0) = 0 "
    "AND COALESCE(nop_reward = 0.0, false) "
    "AND COALESCE(oracle_reward = 1.0, false) "
)

_AFTER = _BASE + "AND schema_valid AND quality_check_passed"
_BEFORE = _BASE + "AND canary_present AND schema_valid AND quality_check_passed"

_TABLES = ("validity_gate_results", "draft_revision_gate_results")


def _swap(expression: str) -> None:
    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} DROP COLUMN passed")
        op.execute(
            f"ALTER TABLE {table} ADD COLUMN passed boolean "
            f"GENERATED ALWAYS AS ({expression}) STORED NOT NULL"
        )


def upgrade() -> None:
    _swap(_AFTER)


def downgrade() -> None:
    _swap(_BEFORE)
