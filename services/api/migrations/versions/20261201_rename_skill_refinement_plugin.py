"""Move the trace-to-skill plugin's rows to skill-refinement, its new manifest name."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "7ed01c51b572"
down_revision: str | Sequence[str] | None = "a3b7d01f9e26"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD, NEW = "trace-to-skill", "skill-refinement"
COLUMNS = (
    "launch, agent, model, picked_model, agent_options, credential_id,"
    " updated_by, updated_at"
)


# Review note (pre-push, shown invalid): activations and refinement targets name the
# plugin being refined; this one has no editable files, so none name it (0 rows on
# 2026-12-01). A settings row already under the new name should abort the migration,
# so the insert has no ON CONFLICT.
def _rename(old: str, new: str) -> None:
    """Move every row keyed by plugin *old* to *new*; the settings row goes first
    because `plugin_role_settings` references it, and producers keep their version."""
    names = {"old": old, "new": new}
    op.execute(
        sa.text(
            f"INSERT INTO plugin_settings (plugin, {COLUMNS})"
            f" SELECT :new, {COLUMNS} FROM plugin_settings WHERE plugin = :old"
        ).bindparams(**names)
    )
    for table in ("plugin_role_settings", "user_plugin_picks"):
        op.execute(
            sa.text(f"UPDATE {table} SET plugin = :new WHERE plugin = :old").bindparams(
                **names
            )
        )
    op.execute(
        sa.text("DELETE FROM plugin_settings WHERE plugin = :old").bindparams(old=old)
    )
    # Review note (pre-push, shown invalid): queued rows are renamed too, so a 0.5.0 run
    # stops on the version mismatch ("launch it again"), not on a missing plugin; none
    # were queued on 2026-12-01. Checked by an up/down round trip on a ge_test database,
    # since tests never run migrations (Tests rule 9).
    op.execute(
        sa.text(
            "UPDATE analyses SET producer = :new || substr(producer, length(:old) + 1)"
            " WHERE starts_with(producer, :old || '@')"
        ).bindparams(**names)
    )


def upgrade() -> None:
    """Rename the plugin's settings, personal picks and run producers."""
    _rename(OLD, NEW)


def downgrade() -> None:
    """Give the rows their old name back."""
    _rename(NEW, OLD)
