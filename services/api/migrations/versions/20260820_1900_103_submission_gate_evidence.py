"""103: bind submissions to exact immutable gate evidence.

Revision ID: 103b1c2d3e4f
Revises: 103a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "103b1c2d3e4f"
down_revision: str | None = "103a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Harbor timestamps describe evidence; they do not identify a gate run.
    # Distinct re-gates may legitimately report the same finished_at.
    op.drop_constraint(
        "uq_gate_history_digest_checked_at",
        "gate_history",
        type_="unique",
    )
    # The composite key prevents a submission for task A from pointing at a
    # history snapshot for task B. history_id is already the primary key; this
    # deliberately redundant unique constraint is the target PostgreSQL needs
    # for the two-column foreign key below.
    op.create_unique_constraint(
        "uq_gate_history_history_id_task_id",
        "gate_history",
        ["history_id", "task_id"],
    )
    # One terminal gate job may appear in exactly one immutable snapshot. This
    # is the causal idempotency key; timestamps are not a safe replay identity.
    op.create_unique_constraint(
        "uq_gate_history_rungs_job_id",
        "gate_history_rungs",
        ["job_id"],
    )
    op.add_column(
        "gate_history_rungs",
        sa.Column(
            "job_credential_source",
            sa.Enum(name="credential_source"),
            nullable=True,
        ),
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

        CREATE OR REPLACE FUNCTION validate_gate_history_trial() RETURNS trigger AS $$
        BEGIN
            PERFORM 1 FROM trials WHERE trial_id = NEW.trial_id FOR SHARE;
            IF NOT EXISTS (
                SELECT 1 FROM gate_history_rungs AS rung
                JOIN gate_history AS history ON history.history_id = rung.history_id
                JOIN trials AS trial ON trial.trial_id = NEW.trial_id
                 AND trial.task_digest = history.digest
                 AND (rung.job_id IS NULL OR trial.job_id = rung.job_id)
                WHERE rung.history_rung_id = NEW.history_rung_id
            ) THEN
                RAISE EXCEPTION 'gate history trial task digest or job mismatch'
                    USING ERRCODE = 'foreign_key_violation';
            END IF;
            IF EXISTS (
                SELECT 1 FROM gate_history_rungs AS rung
                JOIN trials AS trial ON trial.trial_id = NEW.trial_id
                WHERE rung.history_rung_id = NEW.history_rung_id
                  AND rung.trial_credential_source IS NOT NULL
                  AND trial.credential_source IS DISTINCT FROM
                      rung.trial_credential_source
            ) THEN
                RAISE EXCEPTION 'gate history trial credential provenance mismatch'
                    USING ERRCODE = 'integrity_constraint_violation';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.add_column(
        "gate_history_rungs",
        sa.Column(
            "trial_credential_source",
            sa.Enum(name="credential_source"),
            nullable=True,
        ),
    )
    op.add_column(
        "validity_gate_runs",
        sa.Column("result_recorded_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "validity_gate_results",
        sa.Column("evidence_history_id", sa.Uuid(), nullable=True),
    )
    op.create_foreign_key(
        "fk_validity_gate_results_evidence_history_task",
        "validity_gate_results",
        "gate_history",
        ["evidence_history_id", "task_id"],
        ["history_id", "task_id"],
        ondelete="RESTRICT",
    )
    op.add_column(
        "submissions",
        sa.Column("evidence_history_id", sa.Uuid(), nullable=True),
    )
    op.create_index(
        "ix_submissions_evidence_history_id",
        "submissions",
        ["evidence_history_id"],
    )
    op.create_foreign_key(
        "fk_submissions_evidence_history_task",
        "submissions",
        "gate_history",
        ["evidence_history_id", "task_id"],
        ["history_id", "task_id"],
        ondelete="RESTRICT",
    )


def downgrade() -> None:
    # The old schema cannot represent two re-gates sharing one Harbor
    # timestamp. Refuse before changing anything rather than delete or merge
    # immutable evidence during rollback.
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM gate_history
            GROUP BY digest, checked_at HAVING count(*) > 1
          ) THEN
            RAISE EXCEPTION
              'cannot downgrade: duplicate gate evidence timestamps exist';
          END IF;
        END $$
        """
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
                WHERE history.history_id = NEW.history_id
            ) THEN
                RAISE EXCEPTION 'gate history rung job is outside exact gate run'
                    USING ERRCODE = 'foreign_key_violation';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;

        CREATE OR REPLACE FUNCTION validate_gate_history_trial() RETURNS trigger AS $$
        BEGIN
            PERFORM 1 FROM trials WHERE trial_id = NEW.trial_id FOR SHARE;
            IF NOT EXISTS (
                SELECT 1 FROM gate_history_rungs AS rung
                JOIN gate_history AS history ON history.history_id = rung.history_id
                JOIN trials AS trial ON trial.trial_id = NEW.trial_id
                 AND trial.task_digest = history.digest
                 AND (rung.job_id IS NULL OR trial.job_id = rung.job_id)
                WHERE rung.history_rung_id = NEW.history_rung_id
            ) THEN
                RAISE EXCEPTION 'gate history trial task digest or job mismatch'
                    USING ERRCODE = 'foreign_key_violation';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.drop_constraint(
        "fk_submissions_evidence_history_task",
        "submissions",
        type_="foreignkey",
    )
    op.drop_index("ix_submissions_evidence_history_id", table_name="submissions")
    op.drop_column("submissions", "evidence_history_id")
    op.drop_constraint(
        "fk_validity_gate_results_evidence_history_task",
        "validity_gate_results",
        type_="foreignkey",
    )
    op.drop_column("validity_gate_results", "evidence_history_id")
    op.drop_column("validity_gate_runs", "result_recorded_at")
    op.drop_column("gate_history_rungs", "trial_credential_source")
    op.drop_column("gate_history_rungs", "job_credential_source")
    op.drop_constraint(
        "uq_gate_history_rungs_job_id",
        "gate_history_rungs",
        type_="unique",
    )
    op.create_unique_constraint(
        "uq_gate_history_digest_checked_at",
        "gate_history",
        ["digest", "checked_at"],
    )
    op.drop_constraint(
        "uq_gate_history_history_id_task_id",
        "gate_history",
        type_="unique",
    )
