"""Keep private run provenance separate from the uploaded version."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "6ed66c5b7f3e"
down_revision = "f10cb31e7a65"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Existing jobs and uploads have no imported provenance."""
    op.add_column("job_submissions", sa.Column("imported_history", JSONB()))
    op.add_column("upload_sessions", sa.Column("history_task_id", sa.Uuid()))
    op.add_column("upload_sessions", sa.Column("history_summary", JSONB()))
    op.add_column("repo_import_tasks", sa.Column("history_summary", JSONB()))


def downgrade() -> None:
    """Remove the import markers and per-source summaries."""
    op.drop_column("repo_import_tasks", "history_summary")
    op.drop_column("upload_sessions", "history_summary")
    op.drop_column("upload_sessions", "history_task_id")
    op.drop_column("job_submissions", "imported_history")
