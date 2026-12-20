"""A model's window and when its agent compacts leave the round identity."""

from pathlib import Path
from runpy import run_path

from alembic import op

revision = "1ae50c8d0c40"
down_revision = "f471c0a9e28b"
branch_labels = None
depends_on = None

#: Frozen copies of `ROUND_EXCLUDED_PATHS` (and `ROUND_OPTIONAL_KEYS`) before and after.
_BEFORE = (
    ("judge",),
    ("credential_source",),
    ("agent_options", "continue_until_budget"),
    ("environment", "source_build"),
)
_AFTER = (
    *_BEFORE,
    ("model_parameters", "context_length"),
    ("model_parameters", "compact_at"),
)


def _rekey(paths: tuple[tuple[str, ...], ...], optional: tuple[str, ...]) -> None:
    """Run the shared re-key (`migrations/round_identity_rekey.py`) for `paths`."""
    helper = run_path(str(Path(__file__).parents[1] / "round_identity_rekey.py"))
    helper["rekey"](op.get_bind(), paths, optional)


def upgrade() -> None:
    """Merge the rounds one setup held per model window and compaction point."""
    _rekey(_AFTER, ("model_parameters",))


def downgrade() -> None:
    """Split them again by each trial's own stored document."""
    _rekey(_BEFORE, ())
