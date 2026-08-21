"""108: review-submitted authoring revisions seal into immutable tasks.

Revision ID: 108e1f2a3b4c
Revises: 108d1e2f3a4b
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "108e1f2a3b4c"
down_revision: str | None = "108d1e2f3a4b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_draft_revisions_revision_harbor_manifest",
        "draft_revisions",
        ["revision_id", "harbor_digest", "manifest_digest"],
    )
    op.add_column(
        "tasks", sa.Column("source_draft_revision_id", sa.Uuid(), nullable=True)
    )
    op.create_unique_constraint(
        "uq_tasks_source_draft_revision_id", "tasks", ["source_draft_revision_id"]
    )
    op.create_unique_constraint(
        "uq_tasks_task_source_draft_digest",
        "tasks",
        ["task_id", "source_draft_revision_id", "digest"],
    )
    op.create_check_constraint(
        op.f("ck_tasks_source_draft_requires_archive"),
        "tasks",
        "source_draft_revision_id IS NULL OR archive_digest IS NOT NULL",
    )
    op.create_index(
        "uq_gate_history_promoted_task",
        "gate_history",
        ["task_id"],
        unique=True,
        postgresql_where=sa.text("draft_revision_id IS NOT NULL"),
    )
    op.create_foreign_key(
        "fk_tasks_source_draft_revision_exact",
        "tasks",
        "draft_revisions",
        ["source_draft_revision_id", "digest", "archive_digest"],
        ["revision_id", "harbor_digest", "manifest_digest"],
        ondelete="RESTRICT",
    )

    op.drop_constraint(
        "fk_submissions_evidence_history_task", "submissions", type_="foreignkey"
    )
    op.alter_column("submissions", "task_id", nullable=True)
    op.add_column(
        "submissions", sa.Column("draft_revision_id", sa.Uuid(), nullable=True)
    )
    op.create_unique_constraint(
        "uq_submissions_draft_revision_id", "submissions", ["draft_revision_id"]
    )
    op.create_foreign_key(
        "fk_submissions_draft_revision",
        "submissions",
        "draft_revisions",
        ["draft_revision_id"],
        ["revision_id"],
        ondelete="RESTRICT",
    )
    op.create_check_constraint(
        op.f("ck_submissions_exactly_one_subject"),
        "submissions",
        "num_nonnulls(task_id, draft_revision_id) = 1",
    )
    op.create_foreign_key(
        "fk_gate_history_promoted_task_source",
        "gate_history",
        "tasks",
        ["task_id", "draft_revision_id", "digest"],
        ["task_id", "source_draft_revision_id", "digest"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_submissions_evidence_history_task",
        "submissions",
        "gate_history",
        ["evidence_history_id", "task_id"],
        ["history_id", "task_id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_submissions_evidence_history_draft_revision",
        "submissions",
        "gate_history",
        ["evidence_history_id", "draft_revision_id"],
        ["history_id", "draft_revision_id"],
        ondelete="RESTRICT",
    )

    op.drop_constraint(
        op.f("ck_gate_history_exactly_one_subject"),
        "gate_history",
        type_="check",
    )
    op.create_check_constraint(
        op.f("ck_gate_history_one_or_two_subjects"),
        "gate_history",
        "num_nonnulls(task_id, draft_revision_id) BETWEEN 1 AND 2",
    )
    op.execute("DROP TRIGGER trg_gate_history_append_only ON gate_history")
    op.execute(
        """
        CREATE FUNCTION gate_history_immutable_except_promotion() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
          IF TG_OP = 'INSERT' THEN
            IF NEW.task_id IS NOT NULL AND NEW.draft_revision_id IS NOT NULL THEN
              RAISE EXCEPTION 'gate history dual subject requires promotion'
                USING ERRCODE = '23000';
            END IF;
            RETURN NEW;
          END IF;
          IF TG_OP = 'DELETE' THEN
            RAISE EXCEPTION 'gate history is append-only' USING ERRCODE = '23000';
          END IF;
          IF OLD.task_id IS NULL AND NEW.task_id IS NOT NULL
             AND OLD.history_id = NEW.history_id
             AND OLD.outcome = 'passing'
             AND OLD.draft_revision_id = NEW.draft_revision_id
             AND OLD.digest = NEW.digest
             AND OLD.checked_at IS NOT DISTINCT FROM NEW.checked_at
             AND OLD.outcome IS NOT DISTINCT FROM NEW.outcome
             AND OLD.canary_present IS NOT DISTINCT FROM NEW.canary_present
             AND OLD.schema_valid IS NOT DISTINCT FROM NEW.schema_valid
             AND OLD.quality_check_passed IS NOT DISTINCT FROM NEW.quality_check_passed
             AND OLD.quality_check_notes IS NOT DISTINCT FROM NEW.quality_check_notes
             AND OLD.gate_error IS NOT DISTINCT FROM NEW.gate_error
             AND OLD.gate_error_detail IS NOT DISTINCT FROM NEW.gate_error_detail
             AND OLD.n_rungs IS NOT DISTINCT FROM NEW.n_rungs
             AND OLD.recorded_at IS NOT DISTINCT FROM NEW.recorded_at
             AND EXISTS (
                SELECT 1 FROM tasks AS task
                JOIN draft_revisions AS revision
                  ON revision.revision_id = OLD.draft_revision_id
                 AND revision.harbor_digest = OLD.digest
                 AND revision.manifest_digest = task.archive_digest
                WHERE task.task_id = NEW.task_id
                  AND task.source_draft_revision_id = OLD.draft_revision_id
                  AND task.digest = OLD.digest
             ) THEN
            RETURN NEW;
          END IF;
          RAISE EXCEPTION 'gate history is append-only except exact draft promotion'
            USING ERRCODE = '23000';
        END;
        $$;
        CREATE TRIGGER trg_gate_history_append_only
        BEFORE INSERT OR UPDATE OR DELETE ON gate_history FOR EACH ROW
        EXECUTE FUNCTION gate_history_immutable_except_promotion();
        """
    )
    # A promoted history keeps its draft-origin gate runs.  Comparing task_id
    # literally would reject those immutable rows after the parent gains the
    # task subject, so accept that one monotonic parent shape only.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION validate_gate_history_rung() RETURNS trigger AS $$
        BEGIN
          PERFORM 1 FROM validity_gate_runs WHERE job_id = NEW.job_id FOR SHARE;
          IF NEW.job_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM gate_history AS history
            JOIN validity_gate_runs AS gate_run ON gate_run.job_id = NEW.job_id
             AND gate_run.digest = history.digest AND gate_run.rung = NEW.rung
             AND gate_run.draft_revision_id IS NOT DISTINCT FROM
                 history.draft_revision_id
             AND (gate_run.task_id IS NOT DISTINCT FROM history.task_id
                  OR (history.task_id IS NOT NULL AND gate_run.task_id IS NULL))
            WHERE history.history_id = NEW.history_id
          ) THEN RAISE EXCEPTION 'gate history rung job is outside exact gate run'
            USING ERRCODE = 'foreign_key_violation'; END IF;
          IF NEW.job_credential_source IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM job_submissions AS job
            WHERE job.job_id = NEW.job_id
              AND job.credential_source IS NOT DISTINCT FROM NEW.job_credential_source
          ) THEN RAISE EXCEPTION 'gate history rung credential provenance mismatch'
            USING ERRCODE = 'integrity_constraint_violation'; END IF;
          RETURN NEW;
        END; $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE FUNCTION prevent_cross_subject_duplicate_submission()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE paired_id uuid;
        BEGIN
          IF NEW.task_id IS NOT NULL THEN
            SELECT source_draft_revision_id INTO paired_id FROM tasks
            WHERE task_id = NEW.task_id FOR UPDATE;
            IF paired_id IS NOT NULL AND EXISTS (
              SELECT 1 FROM submissions
              WHERE draft_revision_id = paired_id
                AND submission_id <> NEW.submission_id
            ) THEN RAISE EXCEPTION 'immutable task already has a draft submission'
              USING ERRCODE = 'unique_violation'; END IF;
          ELSE
            SELECT task_id INTO paired_id FROM tasks
            WHERE source_draft_revision_id = NEW.draft_revision_id FOR UPDATE;
            IF paired_id IS NOT NULL AND EXISTS (
              SELECT 1 FROM submissions
              WHERE task_id = paired_id AND submission_id <> NEW.submission_id
            ) THEN RAISE EXCEPTION 'immutable task already has a task submission'
              USING ERRCODE = 'unique_violation'; END IF;
          END IF;
          RETURN NEW;
        END; $$;
        CREATE TRIGGER trg_submissions_cross_subject_unique
        BEFORE INSERT OR UPDATE OF task_id, draft_revision_id ON submissions
        FOR EACH ROW EXECUTE FUNCTION prevent_cross_subject_duplicate_submission();
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM tasks WHERE source_draft_revision_id IS NOT NULL)
             OR EXISTS (SELECT 1 FROM submissions WHERE draft_revision_id IS NOT NULL)
             OR EXISTS (
               SELECT 1 FROM gate_history
               WHERE draft_revision_id IS NOT NULL AND task_id IS NOT NULL
             )
          THEN
            RAISE EXCEPTION 'cannot downgrade: promoted draft review data exists';
          END IF;
        END $$
        """
    )
    op.execute("DROP TRIGGER trg_submissions_cross_subject_unique ON submissions")
    op.execute("DROP FUNCTION prevent_cross_subject_duplicate_submission()")
    op.execute("DROP TRIGGER trg_gate_history_append_only ON gate_history")
    op.execute("DROP FUNCTION gate_history_immutable_except_promotion()")
    op.execute(
        "CREATE TRIGGER trg_gate_history_append_only BEFORE UPDATE OR DELETE "
        "ON gate_history "
        "FOR EACH ROW EXECUTE FUNCTION diagnostics_append_only()"
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION validate_gate_history_rung() RETURNS trigger AS $$
        BEGIN
            PERFORM 1 FROM validity_gate_runs
                WHERE job_id = NEW.job_id FOR SHARE;
            IF NEW.job_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM gate_history AS history
                JOIN validity_gate_runs AS gate_run
                  ON gate_run.job_id = NEW.job_id
                 AND gate_run.digest = history.digest
                 AND gate_run.rung = NEW.rung
                 AND gate_run.task_id IS NOT DISTINCT FROM history.task_id
                 AND gate_run.draft_revision_id IS NOT DISTINCT FROM
                     history.draft_revision_id
                WHERE history.history_id = NEW.history_id
            ) THEN
                RAISE EXCEPTION 'gate history rung job is outside exact gate run'
                    USING ERRCODE = 'foreign_key_violation';
            END IF;
            IF NEW.job_credential_source IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM job_submissions AS job
                WHERE job.job_id = NEW.job_id
                  AND job.credential_source IS NOT DISTINCT FROM
                      NEW.job_credential_source
            ) THEN
                RAISE EXCEPTION 'gate history rung credential provenance mismatch'
                    USING ERRCODE = 'integrity_constraint_violation';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.drop_constraint(
        op.f("ck_gate_history_one_or_two_subjects"),
        "gate_history",
        type_="check",
    )
    op.drop_constraint(
        "fk_gate_history_promoted_task_source", "gate_history", type_="foreignkey"
    )
    op.drop_index("uq_gate_history_promoted_task", table_name="gate_history")
    op.create_check_constraint(
        op.f("ck_gate_history_exactly_one_subject"),
        "gate_history",
        "num_nonnulls(task_id, draft_revision_id) = 1",
    )
    op.drop_constraint(
        "fk_submissions_evidence_history_draft_revision",
        "submissions",
        type_="foreignkey",
    )
    op.drop_constraint(
        "fk_submissions_evidence_history_task", "submissions", type_="foreignkey"
    )
    op.drop_constraint(
        op.f("ck_submissions_exactly_one_subject"),
        "submissions",
        type_="check",
    )
    op.drop_constraint(
        "fk_submissions_draft_revision", "submissions", type_="foreignkey"
    )
    op.drop_constraint(
        "uq_submissions_draft_revision_id", "submissions", type_="unique"
    )
    op.drop_column("submissions", "draft_revision_id")
    op.alter_column("submissions", "task_id", nullable=False)
    op.create_foreign_key(
        "fk_submissions_evidence_history_task",
        "submissions",
        "gate_history",
        ["evidence_history_id", "task_id"],
        ["history_id", "task_id"],
        ondelete="RESTRICT",
    )
    op.drop_constraint(
        "fk_tasks_source_draft_revision_exact", "tasks", type_="foreignkey"
    )
    op.drop_constraint(
        op.f("ck_tasks_source_draft_requires_archive"), "tasks", type_="check"
    )
    op.drop_constraint("uq_tasks_task_source_draft_digest", "tasks", type_="unique")
    op.drop_constraint("uq_tasks_source_draft_revision_id", "tasks", type_="unique")
    op.drop_column("tasks", "source_draft_revision_id")
    op.drop_constraint(
        "uq_draft_revisions_revision_harbor_manifest", "draft_revisions", type_="unique"
    )
