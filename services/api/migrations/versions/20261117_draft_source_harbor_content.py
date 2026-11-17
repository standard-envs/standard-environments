"""Tie a version saved from a draft to its revision's Harbor content, not its manifest,
so a fork update can write the origin's modes onto it. Revision ID: cfba8154769b."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "cfba8154769b"
down_revision: str | None = "c8e4a1d7b2f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

EXACT = "fk_tasks_source_draft_revision_exact"
CONTENT = "fk_tasks_source_draft_revision_digest"


def _exists(name: str) -> bool:
    """Whether the FK *name* is on tasks: an upgrade rerun after a failed VALIDATE finds
    the autocommitted swap already made."""
    return bool(
        op.get_bind().scalar(
            sa.text(
                "SELECT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = :name "
                "AND conrelid = 'tasks'::regclass)"
            ),
            {"name": name},
        )
    )


def upgrade() -> None:
    """Replace the FK on (revision, digest, manifest) with one on (revision, digest),
    which every row already meets."""
    op.execute(f"ALTER TABLE tasks DROP CONSTRAINT IF EXISTS {EXACT}")
    if not _exists(CONTENT):
        op.create_foreign_key(
            CONTENT,
            "tasks",
            "draft_revisions",
            ["source_draft_revision_id", "digest"],
            ["revision_id", "harbor_digest"],
            ondelete="RESTRICT",
            postgresql_not_valid=True,
        )
    # The NOT VALID add's exclusive lock ends at this commit,
    # so the validating scan then blocks no writes.
    with op.get_context().autocommit_block():
        op.execute(f"ALTER TABLE tasks VALIDATE CONSTRAINT {CONTENT}")


def downgrade() -> None:
    """Restore the FK that also covers the manifest; refused once a fork update has
    written new modes onto a version saved from a draft."""
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM tasks AS task
            JOIN draft_revisions AS revision
              ON revision.revision_id = task.source_draft_revision_id
            WHERE task.archive_digest IS DISTINCT FROM revision.manifest_digest
          ) THEN
            RAISE EXCEPTION 'cannot downgrade: a draft-saved version was re-pointed';
          END IF;
        END $$
        """
    )
    op.drop_constraint(CONTENT, "tasks", type_="foreignkey")
    # Review finding shown invalid: a downgrade stays in one transaction so a refusal
    # further down the chain rolls it all back (test_no_downgrade_commits_part_way);
    # a VALIDATE inside it would still scan under the drop's exclusive lock.
    op.create_foreign_key(
        EXACT,
        "tasks",
        "draft_revisions",
        ["source_draft_revision_id", "digest", "archive_digest"],
        ["revision_id", "harbor_digest", "manifest_digest"],
        ondelete="RESTRICT",
    )
