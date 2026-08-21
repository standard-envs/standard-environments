"""108: durable Harbor quality evidence for draft gates.

Revision ID: 108d1e2f3a4b
Revises: 108c1d2e3f4a
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "108d1e2f3a4b"
down_revision: str | None = "108c1d2e3f4a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DIGEST = r"^sha256:[0-9a-f]{64}$"


def upgrade() -> None:
    op.add_column(
        "validity_gate_runs",
        sa.Column("quality_estimated_usd", sa.Float(), nullable=True),
    )
    op.create_check_constraint(
        op.f("ck_validity_gate_runs_quality_estimated_usd_non_negative"),
        "validity_gate_runs",
        "quality_estimated_usd IS NULL OR quality_estimated_usd >= 0",
    )
    op.execute(
        """
        CREATE FUNCTION preserve_draft_gate_quality_estimate() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
          IF OLD.quality_estimated_usd IS DISTINCT FROM NEW.quality_estimated_usd THEN
            RAISE EXCEPTION 'draft gate quality estimate is immutable'
              USING ERRCODE = '23000';
          END IF;
          RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_validity_gate_runs_preserve_quality_estimate
        BEFORE UPDATE OF quality_estimated_usd ON validity_gate_runs
        FOR EACH ROW EXECUTE FUNCTION preserve_draft_gate_quality_estimate();
        """
    )
    op.create_unique_constraint(
        "uq_trials_trial_id_job_id", "trials", ["trial_id", "job_id"]
    )
    op.create_table(
        "draft_quality_check_runs",
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("revision_id", sa.Uuid(), nullable=False),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column("predecessor_oracle_job_id", sa.Uuid(), nullable=False),
        sa.Column("harbor_version", sa.Text(), nullable=False),
        sa.Column("agent", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("rubric_digest", sa.Text(), nullable=False),
        sa.Column("prompt_digest", sa.Text(), nullable=False),
        sa.Column("output_digest", sa.Text(), nullable=False),
        sa.Column("wrapper_digest", sa.Text(), nullable=True),
        sa.Column("trial_id", sa.Uuid(), nullable=True),
        sa.Column("evidence_history_id", sa.Uuid(), nullable=True),
        sa.Column("result_recorded_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            f"digest IS NULL OR digest ~ '{_DIGEST}'",
            name=op.f("ck_draft_quality_check_runs_digest_format"),
        ),
        sa.CheckConstraint(
            f"rubric_digest IS NULL OR rubric_digest ~ '{_DIGEST}'",
            name=op.f("ck_draft_quality_check_runs_rubric_digest_format"),
        ),
        sa.CheckConstraint(
            f"prompt_digest IS NULL OR prompt_digest ~ '{_DIGEST}'",
            name=op.f("ck_draft_quality_check_runs_prompt_digest_format"),
        ),
        sa.CheckConstraint(
            f"output_digest IS NULL OR output_digest ~ '{_DIGEST}'",
            name=op.f("ck_draft_quality_check_runs_output_digest_format"),
        ),
        sa.CheckConstraint(
            f"wrapper_digest IS NULL OR wrapper_digest ~ '{_DIGEST}'",
            name=op.f("ck_draft_quality_check_runs_wrapper_digest_format"),
        ),
        sa.ForeignKeyConstraint(
            ["job_id"], ["job_submissions.job_id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["predecessor_oracle_job_id"],
            ["validity_gate_runs.job_id"],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["revision_id", "digest"],
            ["draft_revisions.revision_id", "draft_revisions.harbor_digest"],
            name="fk_draft_quality_runs_revision_digest",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["trial_id", "job_id"],
            ["trials.trial_id", "trials.job_id"],
            name="fk_draft_quality_runs_trial_job",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["evidence_history_id", "revision_id"],
            ["gate_history.history_id", "gate_history.draft_revision_id"],
            name="fk_draft_quality_runs_history_revision",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("job_id"),
        sa.UniqueConstraint("predecessor_oracle_job_id"),
        sa.UniqueConstraint(
            "job_id", "revision_id", "digest", name="uq_draft_quality_job_revision"
        ),
    )
    op.create_index(
        "ix_draft_quality_check_runs_revision_id",
        "draft_quality_check_runs",
        ["revision_id"],
    )
    op.execute(
        "UPDATE draft_revision_gate_results SET quality_check_passed = false, "
        "evidence_history_id = NULL WHERE quality_check_passed"
    )
    op.add_column(
        "draft_revision_gate_results",
        sa.Column("quality_check_job_id", sa.Uuid(), nullable=True),
    )
    op.create_foreign_key(
        "fk_draft_revision_gate_results_quality_job_revision",
        "draft_revision_gate_results",
        "draft_quality_check_runs",
        ["quality_check_job_id", "revision_id", "digest"],
        ["job_id", "revision_id", "digest"],
        ondelete="RESTRICT",
    )
    op.create_check_constraint(
        op.f("ck_draft_revision_gate_results_quality_pass_requires_job"),
        "draft_revision_gate_results",
        "NOT quality_check_passed OR quality_check_job_id IS NOT NULL",
    )
    op.execute(
        """
        CREATE FUNCTION preserve_draft_quality_evidence() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE old_trial uuid;
        DECLARE new_trial uuid;
        DECLARE old_job uuid;
        DECLARE new_job uuid;
        BEGIN
          old_trial := CASE WHEN TG_OP = 'INSERT' THEN NULL ELSE OLD.trial_id END;
          new_trial := CASE WHEN TG_OP = 'DELETE' THEN NULL ELSE NEW.trial_id END;
          old_job := CASE WHEN TG_OP = 'INSERT' THEN NULL
            ELSE NULLIF(to_jsonb(OLD)->>'job_id', '')::uuid END;
          new_job := CASE WHEN TG_OP = 'DELETE' THEN NULL
            ELSE NULLIF(to_jsonb(NEW)->>'job_id', '')::uuid END;
          PERFORM 1 FROM draft_quality_check_runs
            WHERE job_id IN (old_job, new_job) OR job_id IN (
              SELECT job_id FROM trials WHERE trial_id IN (old_trial, new_trial)
            ) FOR UPDATE;
          IF EXISTS (
            SELECT 1 FROM draft_quality_check_runs q
            WHERE q.result_recorded_at IS NOT NULL AND (
              q.job_id IN (old_job, new_job) OR q.job_id IN (
                SELECT job_id FROM trials
                WHERE trial_id IN (old_trial, new_trial)
              )
            )
          ) THEN
            RAISE EXCEPTION 'sealed draft quality evidence is append-only'
              USING ERRCODE = '23000';
          END IF;
          IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
          RETURN NEW;
        END;
        $$;
        """
    )
    for table in ("trials", "trial_rewards", "trial_criterion_results"):
        events = "INSERT OR UPDATE OR DELETE"
        op.execute(
            f"CREATE TRIGGER trg_{table}_preserve_draft_quality "
            f"BEFORE {events} ON {table} FOR EACH ROW "
            "EXECUTE FUNCTION preserve_draft_quality_evidence()"
        )
    op.execute(
        """
        CREATE FUNCTION preserve_sealed_draft_quality_run() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
          IF OLD.result_recorded_at IS NOT NULL THEN
            RAISE EXCEPTION 'sealed draft quality run is append-only'
              USING ERRCODE = '23000';
          END IF;
          IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
          RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_draft_quality_check_runs_preserve_seal
        BEFORE UPDATE OR DELETE ON draft_quality_check_runs
        FOR EACH ROW EXECUTE FUNCTION preserve_sealed_draft_quality_run();
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM draft_quality_check_runs)
             OR EXISTS (
               SELECT 1 FROM validity_gate_runs
               WHERE quality_estimated_usd IS NOT NULL
             ) THEN
            RAISE EXCEPTION 'cannot downgrade: durable draft quality evidence exists';
          END IF;
        END $$;
        """
    )
    for table in ("trials", "trial_rewards", "trial_criterion_results"):
        op.execute(f"DROP TRIGGER trg_{table}_preserve_draft_quality ON {table}")
    op.execute("DROP FUNCTION preserve_draft_quality_evidence()")
    op.execute(
        "DROP TRIGGER trg_draft_quality_check_runs_preserve_seal "
        "ON draft_quality_check_runs"
    )
    op.execute("DROP FUNCTION preserve_sealed_draft_quality_run()")
    op.drop_constraint(
        op.f("ck_draft_revision_gate_results_quality_pass_requires_job"),
        "draft_revision_gate_results",
        type_="check",
    )
    op.drop_constraint(
        "fk_draft_revision_gate_results_quality_job_revision",
        "draft_revision_gate_results",
        type_="foreignkey",
    )
    op.drop_column("draft_revision_gate_results", "quality_check_job_id")
    op.drop_index(
        "ix_draft_quality_check_runs_revision_id",
        table_name="draft_quality_check_runs",
    )
    op.drop_table("draft_quality_check_runs")
    op.drop_constraint("uq_trials_trial_id_job_id", "trials", type_="unique")
    op.execute(
        "DROP TRIGGER trg_validity_gate_runs_preserve_quality_estimate "
        "ON validity_gate_runs"
    )
    op.execute("DROP FUNCTION preserve_draft_gate_quality_estimate()")
    op.drop_constraint(
        op.f("ck_validity_gate_runs_quality_estimated_usd_non_negative"),
        "validity_gate_runs",
        type_="check",
    )
    op.drop_column("validity_gate_runs", "quality_estimated_usd")
