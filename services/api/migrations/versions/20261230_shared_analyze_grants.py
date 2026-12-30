"""Withdraw organization Analyze grants and waits on archive (STA-1034)."""

from pathlib import Path
from runpy import run_path

from alembic import op

revision = "1034b6d2a8c3"
down_revision = "ca20e829f1a4"
branch_labels = None
depends_on = None

_PREVIOUS = run_path(
    str(Path(__file__).with_name("20261230_authorized_analyze_board_grants.py"))
)
_SETTLE_BEFORE: str = _PREVIOUS["_SETTLE_AFTER"]
_SETTLE_AFTER = _SETTLE_BEFORE.replace("LIKE 'member:%'", "LIKE 'org_member:%'")


def upgrade() -> None:
    """Match the permission key in each archive branch of settle_public_analyze."""
    # bounded: replace one trigger function before the worker emits member keys.
    op.execute(_SETTLE_AFTER)


def downgrade() -> None:
    """Retire shared outcomes before restoring the earlier archive rule."""
    # bounded: take the single pass-five transaction lock.
    op.execute("SELECT pg_advisory_xact_lock(1034, 1)")
    # bounded: at most one share and one member grant per custom board.
    op.execute(
        "DELETE FROM analyze_board_grants "
        "WHERE owner_kind = 'benchmark' AND priority IN (3, 4)"
    )
    # bounded: the corresponding two possible non-grant outcomes per custom board.
    op.execute(
        "DELETE FROM analyze_board_states "
        "WHERE owner_kind = 'benchmark' AND priority IN (3, 4)"
    )
    # bounded: restore one trigger function.
    op.execute(_SETTLE_BEFORE)
