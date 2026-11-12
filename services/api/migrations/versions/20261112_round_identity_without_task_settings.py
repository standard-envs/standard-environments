"""One setup is one round: continuation and image kind leave the round identity."""

from pathlib import Path
from runpy import run_path

from alembic import op

revision = "e7b2c9d4a1f6"
down_revision = "c4e8a1f2b7d3"
branch_labels = None
depends_on = None

#: Frozen copies of `ROUND_EXCLUDED_PATHS` before and after this migration.
_BEFORE = (("judge",), ("credential_source",))
_AFTER = (
    *_BEFORE,
    ("agent_options", "continue_until_budget"),
    ("environment", "source_build"),
)


def _rekey(paths: tuple[tuple[str, ...], ...]) -> None:
    """Run the shared re-key (`migrations/round_identity_rekey.py`) for `paths`."""
    helper = run_path(str(Path(__file__).parents[1] / "round_identity_rekey.py"))
    helper["rekey"](op.get_bind(), paths)


def upgrade() -> None:
    """Merge the rounds one setup held per continuation setting and image kind."""
    _rekey(_AFTER)


def downgrade() -> None:
    """Split them again by each trial's own stored document."""
    _rekey(_BEFORE)
