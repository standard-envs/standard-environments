"""150: retain pipeline Git revisions as optional historical evidence.

Revision ID: 150a1b2c3d4e
Revises: 149a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "150a1b2c3d4e"
down_revision: str | None = "149a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column("dataset_pipeline_definitions", "catalog_commit", nullable=True)
    op.alter_column("dataset_pipeline_definitions", "plugin_commit", nullable=True)


def downgrade() -> None:
    op.execute(
        "UPDATE dataset_pipeline_definitions "
        "SET catalog_commit = COALESCE(catalog_commit, 'legacy-unavailable'), "
        "plugin_commit = COALESCE(plugin_commit, 'legacy-unavailable')"
    )
    op.alter_column("dataset_pipeline_definitions", "plugin_commit", nullable=False)
    op.alter_column("dataset_pipeline_definitions", "catalog_commit", nullable=False)
