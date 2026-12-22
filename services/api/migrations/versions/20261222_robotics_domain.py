"""Store the Robotics domain, so a task's label can refer to it (STA-1079)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "5c0e7d29b1a4"
down_revision: str | None = "8f2b6c41d9e7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TERMS = sa.table(
    "task_taxonomy_registry_terms",
    sa.column("taxonomy_version", sa.Text),
    sa.column("axis", sa.Text),
    sa.column("term_key", sa.Text),
    sa.column("label", sa.Text),
    sa.column("definition", sa.Text),
    sa.column("sort_order", sa.Integer),
)


def upgrade() -> None:
    """Add the term to `v1`; no existing term or label changes."""
    # bounded: one row
    op.bulk_insert(
        _TERMS,
        [
            {
                "taxonomy_version": "v1",
                "axis": "domain",
                "term_key": "robotics",
                "label": "Robotics & Embodied AI",
                "definition": "Robot manipulation, locomotion, navigation, control, "
                "and embodied agents acting in a real or simulated world; designing "
                "the machine itself is engineering.",
                "sort_order": 12,
            }
        ],
    )


def downgrade() -> None:
    """Remove the term; the foreign key refuses it once a task carries the label."""
    # bounded: one row, by its whole key
    op.execute(
        sa.delete(_TERMS).where(
            _TERMS.c.taxonomy_version == "v1",
            _TERMS.c.axis == "domain",
            _TERMS.c.term_key == "robotics",
        )
    )
