"""108: bind validity gates to Tasks or immutable DraftRevisions.

Revision ID: 108c1d2e3f4a
Revises: 108b1c2d3e4f
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "108c1d2e3f4a"
down_revision: str | None = "108b1c2d3e4f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DIGEST = r"^sha256:[0-9a-f]{64}$"


def _replace_gate_functions(*, draft_aware: bool) -> None:
    subject_match = (
        "AND gate_run.task_id IS NOT DISTINCT FROM history.task_id "
        "AND gate_run.draft_revision_id IS NOT DISTINCT FROM "
        "history.draft_revision_id "
        if draft_aware
        else ""
    )
    old_tuple = (
        "OLD.task_id, OLD.draft_revision_id, OLD.digest, OLD.rung"
        if draft_aware
        else "OLD.task_id, OLD.digest, OLD.rung"
    )
    new_tuple = (
        "NEW.task_id, NEW.draft_revision_id, NEW.digest, NEW.rung"
        if draft_aware
        else "NEW.task_id, NEW.digest, NEW.rung"
    )
    op.execute(
        f"""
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
                 {subject_match}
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

        CREATE OR REPLACE FUNCTION preserve_gate_run_identity() RETURNS trigger AS $$
        BEGIN
            IF ({old_tuple}) IS DISTINCT FROM ({new_tuple})
               AND EXISTS (
                   SELECT 1 FROM gate_history_rungs WHERE job_id = OLD.job_id
               ) THEN
                RAISE EXCEPTION 'referenced validity gate run identity is immutable'
                    USING ERRCODE = 'integrity_constraint_violation';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_tasks_task_id_digest", "tasks", ["task_id", "digest"]
    )
    op.create_unique_constraint(
        "uq_draft_revisions_revision_id_harbor_digest",
        "draft_revisions",
        ["revision_id", "harbor_digest"],
    )

    op.add_column(
        "validity_gate_runs", sa.Column("draft_revision_id", sa.Uuid(), nullable=True)
    )
    op.create_index(
        "ix_validity_gate_runs_draft_revision_id",
        "validity_gate_runs",
        ["draft_revision_id"],
    )
    op.add_column(
        "gate_history", sa.Column("draft_revision_id", sa.Uuid(), nullable=True)
    )
    op.create_index(
        "ix_gate_history_draft_revision_id",
        "gate_history",
        ["draft_revision_id"],
    )

    # Early diagnostic rows allowed a nullable task_id even though their digest
    # already named one globally unique Task. Preserve that exact attribution
    # before making the subject shape explicit. Gate history is append-only at
    # runtime, so suspend only that exact user trigger for this controlled
    # attribution backfill and restore it before installing the new FKs.
    op.execute("ALTER TABLE gate_history DISABLE TRIGGER trg_gate_history_append_only")
    op.execute(
        "UPDATE gate_history AS history SET task_id = task.task_id "
        "FROM tasks AS task WHERE history.task_id IS NULL "
        "AND task.digest = history.digest"
    )
    op.execute("ALTER TABLE gate_history ENABLE TRIGGER trg_gate_history_append_only")
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM gate_history AS history
            LEFT JOIN tasks AS task
              ON task.task_id = history.task_id AND task.digest = history.digest
            WHERE history.task_id IS NULL OR task.task_id IS NULL
          ) THEN
            RAISE EXCEPTION 'cannot bind legacy gate history to an exact task';
          END IF;
        END $$
        """
    )

    op.drop_constraint("fk_gate_history_digest", "gate_history", type_="foreignkey")
    op.drop_constraint("fk_gate_history_task_id", "gate_history", type_="foreignkey")
    op.drop_constraint(
        "fk_validity_gate_runs_task_id", "validity_gate_runs", type_="foreignkey"
    )
    op.alter_column("validity_gate_runs", "task_id", nullable=True)

    for table in ("validity_gate_runs", "gate_history"):
        op.create_check_constraint(
            op.f(f"ck_{table}_exactly_one_subject"),
            table,
            "num_nonnulls(task_id, draft_revision_id) = 1",
        )
    op.create_foreign_key(
        "fk_validity_gate_runs_task_digest",
        "validity_gate_runs",
        "tasks",
        ["task_id", "digest"],
        ["task_id", "digest"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_validity_gate_runs_draft_revision_digest",
        "validity_gate_runs",
        "draft_revisions",
        ["draft_revision_id", "digest"],
        ["revision_id", "harbor_digest"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_gate_history_task_digest",
        "gate_history",
        "tasks",
        ["task_id", "digest"],
        ["task_id", "digest"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_gate_history_draft_revision_digest",
        "gate_history",
        "draft_revisions",
        ["draft_revision_id", "digest"],
        ["revision_id", "harbor_digest"],
        ondelete="RESTRICT",
    )
    op.create_unique_constraint(
        "uq_gate_history_history_id_draft_revision_id",
        "gate_history",
        ["history_id", "draft_revision_id"],
    )

    gate_error = postgresql.ENUM(name="gate_error", create_type=False)
    op.create_table(
        "draft_revision_gate_results",
        sa.Column("revision_id", sa.Uuid(), nullable=False),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column("nop_reward", sa.Float(), nullable=True),
        sa.Column("oracle_reward", sa.Float(), nullable=True),
        sa.Column(
            "canary_present", sa.Boolean(), server_default=sa.false(), nullable=False
        ),
        sa.Column(
            "schema_valid", sa.Boolean(), server_default=sa.false(), nullable=False
        ),
        sa.Column(
            "quality_check_passed",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column("quality_check_notes", sa.Text(), nullable=True),
        sa.Column("nop_exceptions", sa.Integer(), nullable=True),
        sa.Column("oracle_exceptions", sa.Integer(), nullable=True),
        sa.Column("gate_error", gate_error, nullable=True),
        sa.Column("gate_error_detail", sa.Text(), nullable=True),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("evidence_history_id", sa.Uuid(), nullable=True),
        sa.Column(
            "passed",
            sa.Boolean(),
            sa.Computed(
                "gate_error IS NULL "
                "AND COALESCE(nop_exceptions, 0) = 0 "
                "AND COALESCE(oracle_exceptions, 0) = 0 "
                "AND COALESCE(nop_reward = 0.0, false) "
                "AND COALESCE(oracle_reward = 1.0, false) "
                "AND canary_present AND schema_valid AND quality_check_passed",
                persisted=True,
            ),
            nullable=False,
        ),
        sa.CheckConstraint(
            f"digest ~ '{_DIGEST}'",
            name=op.f("ck_draft_revision_gate_results_digest_format"),
        ),
        sa.CheckConstraint(
            "nop_exceptions >= 0",
            name=op.f("ck_draft_revision_gate_results_nop_exceptions_non_negative"),
        ),
        sa.CheckConstraint(
            "oracle_exceptions >= 0",
            name=op.f("ck_draft_revision_gate_results_oracle_exceptions_non_negative"),
        ),
        sa.CheckConstraint(
            "gate_error IS NOT NULL OR gate_error_detail IS NULL",
            name=op.f("ck_draft_revision_gate_results_gate_error_detail_requires_code"),
        ),
        sa.ForeignKeyConstraint(
            ["revision_id", "digest"],
            ["draft_revisions.revision_id", "draft_revisions.harbor_digest"],
            name="fk_draft_revision_gate_results_revision_digest",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["evidence_history_id", "revision_id"],
            ["gate_history.history_id", "gate_history.draft_revision_id"],
            name="fk_draft_revision_gate_results_evidence_history_revision",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("revision_id", name="pk_draft_revision_gate_results"),
    )

    op.execute(
        "DROP TRIGGER trg_validity_gate_runs_preserve_history_identity "
        "ON validity_gate_runs"
    )
    _replace_gate_functions(draft_aware=True)
    op.execute(
        "CREATE TRIGGER trg_validity_gate_runs_preserve_history_identity "
        "BEFORE UPDATE OF task_id, draft_revision_id, digest, rung "
        "ON validity_gate_runs FOR EACH ROW "
        "EXECUTE FUNCTION preserve_gate_run_identity()"
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM draft_revision_gate_results)
             OR EXISTS (
               SELECT 1 FROM validity_gate_runs WHERE draft_revision_id IS NOT NULL
             )
             OR EXISTS (
               SELECT 1 FROM gate_history WHERE draft_revision_id IS NOT NULL
             ) THEN
            RAISE EXCEPTION
              'cannot downgrade: immutable draft gate evidence exists';
          END IF;
        END $$
        """
    )
    op.drop_table("draft_revision_gate_results")
    op.execute(
        "DROP TRIGGER trg_validity_gate_runs_preserve_history_identity "
        "ON validity_gate_runs"
    )
    _replace_gate_functions(draft_aware=False)
    op.execute(
        "CREATE TRIGGER trg_validity_gate_runs_preserve_history_identity "
        "BEFORE UPDATE OF task_id, digest, rung ON validity_gate_runs "
        "FOR EACH ROW EXECUTE FUNCTION preserve_gate_run_identity()"
    )

    op.drop_constraint(
        "uq_gate_history_history_id_draft_revision_id",
        "gate_history",
        type_="unique",
    )
    op.drop_constraint(
        "fk_gate_history_draft_revision_digest", "gate_history", type_="foreignkey"
    )
    op.drop_constraint(
        "fk_gate_history_task_digest", "gate_history", type_="foreignkey"
    )
    op.drop_constraint(
        "fk_validity_gate_runs_draft_revision_digest",
        "validity_gate_runs",
        type_="foreignkey",
    )
    op.drop_constraint(
        "fk_validity_gate_runs_task_digest",
        "validity_gate_runs",
        type_="foreignkey",
    )
    op.drop_constraint(
        op.f("ck_gate_history_exactly_one_subject"),
        "gate_history",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_validity_gate_runs_exactly_one_subject"),
        "validity_gate_runs",
        type_="check",
    )
    op.alter_column("validity_gate_runs", "task_id", nullable=False)
    op.create_foreign_key(
        "fk_validity_gate_runs_task_id",
        "validity_gate_runs",
        "tasks",
        ["task_id"],
        ["task_id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_gate_history_task_id",
        "gate_history",
        "tasks",
        ["task_id"],
        ["task_id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        "fk_gate_history_digest",
        "gate_history",
        "tasks",
        ["digest"],
        ["digest"],
        ondelete="RESTRICT",
    )
    op.drop_index("ix_gate_history_draft_revision_id", table_name="gate_history")
    op.drop_column("gate_history", "draft_revision_id")
    op.drop_index(
        "ix_validity_gate_runs_draft_revision_id",
        table_name="validity_gate_runs",
    )
    op.drop_column("validity_gate_runs", "draft_revision_id")
    op.drop_constraint(
        "uq_draft_revisions_revision_id_harbor_digest",
        "draft_revisions",
        type_="unique",
    )
    op.drop_constraint("uq_tasks_task_id_digest", "tasks", type_="unique")
