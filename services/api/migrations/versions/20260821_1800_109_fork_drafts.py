"""109: preserve parent lineage while a fork is an unminted draft.

Revision ID: 109a1b2c3d4e
Revises: 108e1f2a3b4c
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "109a1b2c3d4e"
down_revision: str | None = "108e1f2a3b4c"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "task_drafts", sa.Column("forked_from_digest", sa.Text(), nullable=True)
    )
    op.create_check_constraint(
        op.f("ck_task_drafts_forked_from_digest_format"),
        "task_drafts",
        "forked_from_digest IS NULL OR forked_from_digest ~ '^sha256:[0-9a-f]{64}$'",
    )
    op.create_check_constraint(
        op.f("ck_task_drafts_successor_or_fork"),
        "task_drafts",
        "base_task_id IS NULL OR forked_from_digest IS NULL",
    )
    op.create_foreign_key(
        "fk_task_drafts_forked_from_digest_tasks",
        "task_drafts",
        "tasks",
        ["forked_from_digest"],
        ["digest"],
        ondelete="RESTRICT",
    )
    op.create_index(
        "ix_task_drafts_forked_from_digest",
        "task_drafts",
        ["forked_from_digest"],
        postgresql_where=sa.text("forked_from_digest IS NOT NULL"),
    )
    op.execute(
        """
        CREATE FUNCTION preserve_task_draft_fork_lineage()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF NEW.forked_from_digest IS DISTINCT FROM OLD.forked_from_digest THEN
            RAISE EXCEPTION 'task draft fork lineage is immutable'
              USING ERRCODE = '23000';
          END IF;
          RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_task_drafts_fork_lineage
          BEFORE UPDATE OF forked_from_digest ON task_drafts
          FOR EACH ROW EXECUTE FUNCTION preserve_task_draft_fork_lineage();
        """
    )
    op.execute(
        """
        CREATE FUNCTION validate_task_source_fork_lineage()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE expected_digest text;
        BEGIN
          IF TG_OP = 'UPDATE'
             AND NEW.forked_from_digest IS DISTINCT FROM OLD.forked_from_digest THEN
            RAISE EXCEPTION 'task fork lineage is immutable'
              USING ERRCODE = '23000';
          END IF;
          IF NEW.source_draft_revision_id IS NULL THEN
            RETURN NEW;
          END IF;
          SELECT COALESCE(d.forked_from_digest, parent.forked_from_digest)
            INTO expected_digest
            FROM draft_revisions r
            JOIN task_drafts d ON d.draft_id = r.draft_id
            LEFT JOIN tasks parent ON parent.task_id = d.base_task_id
           WHERE r.revision_id = NEW.source_draft_revision_id;
          IF NEW.forked_from_digest IS DISTINCT FROM expected_digest THEN
            RAISE EXCEPTION 'task fork lineage does not match its source draft'
              USING ERRCODE = '23000';
          END IF;
          RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_tasks_source_fork_lineage
          BEFORE INSERT OR UPDATE OF source_draft_revision_id, forked_from_digest
          ON tasks FOR EACH ROW
          EXECUTE FUNCTION validate_task_source_fork_lineage();
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM task_drafts WHERE forked_from_digest IS NOT NULL
          ) THEN
            RAISE EXCEPTION 'cannot downgrade: fork draft lineage exists';
          END IF;
        END $$
        """
    )
    op.execute("DROP TRIGGER trg_tasks_source_fork_lineage ON tasks")
    op.execute("DROP FUNCTION validate_task_source_fork_lineage()")
    op.execute("DROP TRIGGER trg_task_drafts_fork_lineage ON task_drafts")
    op.execute("DROP FUNCTION preserve_task_draft_fork_lineage()")
    op.drop_index("ix_task_drafts_forked_from_digest", table_name="task_drafts")
    op.drop_constraint(
        "fk_task_drafts_forked_from_digest_tasks",
        "task_drafts",
        type_="foreignkey",
    )
    op.drop_constraint(
        op.f("ck_task_drafts_successor_or_fork"),
        "task_drafts",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_task_drafts_forked_from_digest_format"),
        "task_drafts",
        type_="check",
    )
    op.drop_column("task_drafts", "forked_from_digest")
