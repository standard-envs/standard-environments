"""148: durable benchmark summaries, source dates, and AA category backfill.

Revision ID: 148a1b2c3d4e
Revises: 147a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "148a1b2c3d4e"
down_revision: str | None = "147a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "canonical_dataset_publications",
        sa.Column("source_published_at", sa.DateTime(timezone=True)),
    )
    op.add_column(
        "dataset_pipeline_runs",
        sa.Column("source_published_at", sa.DateTime(timezone=True)),
    )
    op.execute(
        """
        UPDATE canonical_dataset_publications
        SET source_published_at = CASE name
          WHEN 'aa-briefcase/lite' THEN TIMESTAMPTZ '2026-06-18 21:09:53+00'
          WHEN 'biomysterybench-preview/biomysterybench-preview'
            THEN TIMESTAMPTZ '2026-04-28 00:00:00+00'
        END
        WHERE name IN (
          'aa-briefcase/lite',
          'biomysterybench-preview/biomysterybench-preview'
        )
        """
    )
    op.execute(
        """
        UPDATE tasks AS task
        SET domain = 'Private Equity'
        FROM canonical_dataset_tasks AS member
        JOIN canonical_dataset_publications AS publication
          ON publication.dataset_id = member.dataset_id
        WHERE task.task_id = member.task_id
          AND publication.name = 'aa-briefcase/lite'
          AND task.domain IN ('uncategorized', 'aa-briefcase')
        """
    )
    op.execute(
        """
        UPDATE tasks AS task
        SET tags = array_append(task.tags, 'commercial-due-diligence')
        FROM canonical_dataset_tasks AS member
        JOIN canonical_dataset_publications AS publication
          ON publication.dataset_id = member.dataset_id
        WHERE task.task_id = member.task_id
          AND publication.name = 'aa-briefcase/lite'
          AND NOT ('commercial-due-diligence' = ANY(task.tags))
        """
    )


def downgrade() -> None:
    op.drop_column("dataset_pipeline_runs", "source_published_at")
    op.drop_column("canonical_dataset_publications", "source_published_at")
