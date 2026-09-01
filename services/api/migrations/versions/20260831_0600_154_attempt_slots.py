"""Persist logical run-group sample slots and initial job lineage."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "154d2a3b4c5e"
down_revision: str | Sequence[str] | None = "154d1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_unique_constraint(
        op.f("uq_run_groups_group_id_n_attempts"),
        "run_groups",
        ["group_id", "n_attempts"],
    )
    op.create_unique_constraint(
        op.f("uq_run_group_jobs_group_id_task_id_job_id"),
        "run_group_jobs",
        ["group_id", "task_id", "job_id"],
    )
    op.create_table(
        "run_group_sample_ordinals",
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("sample_ordinal", sa.Integer(), nullable=False),
        sa.Column("n_attempts", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "sample_ordinal >= 0",
            name=op.f("ck_run_group_sample_ordinals_ordinal_nonnegative"),
        ),
        sa.CheckConstraint(
            "sample_ordinal < n_attempts",
            name=op.f("ck_run_group_sample_ordinals_ordinal_below_attempt_count"),
        ),
        sa.ForeignKeyConstraint(
            ["group_id", "n_attempts"],
            ["run_groups.group_id", "run_groups.n_attempts"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("group_id", "sample_ordinal"),
    )
    op.create_table(
        "run_group_attempt_slots",
        sa.Column(
            "slot_id",
            sa.Uuid(),
            server_default=sa.func.gen_random_uuid(),
            nullable=False,
        ),
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("target_ordinal", sa.Integer(), nullable=False),
        sa.Column("sample_ordinal", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "target_ordinal >= 0",
            name=op.f("ck_run_group_attempt_slots_target_ordinal_nonnegative"),
        ),
        sa.CheckConstraint(
            "sample_ordinal >= 0",
            name=op.f("ck_run_group_attempt_slots_sample_ordinal_nonnegative"),
        ),
        sa.ForeignKeyConstraint(
            ["group_id", "task_id"],
            ["run_group_tasks.group_id", "run_group_tasks.task_id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["group_id", "target_ordinal"],
            ["run_group_targets.group_id", "run_group_targets.ordinal"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["group_id", "sample_ordinal"],
            [
                "run_group_sample_ordinals.group_id",
                "run_group_sample_ordinals.sample_ordinal",
            ],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("slot_id"),
        sa.UniqueConstraint("group_id", "task_id", "target_ordinal", "sample_ordinal"),
        sa.UniqueConstraint("slot_id", "group_id", "task_id"),
    )
    op.create_index(
        op.f("ix_run_group_attempt_slots_group_id"),
        "run_group_attempt_slots",
        ["group_id"],
    )
    op.create_table(
        "run_group_attempt_initial_jobs",
        sa.Column("slot_id", sa.Uuid(), nullable=False),
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["slot_id", "group_id", "task_id"],
            [
                "run_group_attempt_slots.slot_id",
                "run_group_attempt_slots.group_id",
                "run_group_attempt_slots.task_id",
            ],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["group_id", "task_id", "job_id"],
            [
                "run_group_jobs.group_id",
                "run_group_jobs.task_id",
                "run_group_jobs.job_id",
            ],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("slot_id"),
    )
    op.create_index(
        op.f("ix_run_group_attempt_initial_jobs_job_id"),
        "run_group_attempt_initial_jobs",
        ["job_id"],
    )
    op.execute(
        """
        INSERT INTO run_group_sample_ordinals (
            group_id, sample_ordinal, n_attempts
        )
        SELECT groups.group_id, samples.ordinal, groups.n_attempts
        FROM run_groups AS groups
        CROSS JOIN LATERAL generate_series(0, groups.n_attempts - 1)
          AS samples(ordinal)
        WHERE (
          SELECT count(*) FROM run_group_tasks AS candidate_tasks
          WHERE candidate_tasks.group_id = groups.group_id
        ) = groups.selected_task_count
          AND (
            SELECT count(*) FROM run_group_targets AS candidate_targets
            WHERE candidate_targets.group_id = groups.group_id
          ) = groups.target_count
          AND (
            SELECT count(*) FROM run_group_jobs AS candidate_jobs
            WHERE candidate_jobs.group_id = groups.group_id
          ) = groups.selected_task_count
        """
    )
    op.execute(
        """
        INSERT INTO run_group_attempt_slots (
            slot_id, group_id, task_id, target_ordinal, sample_ordinal
        )
        SELECT gen_random_uuid(), groups.group_id, tasks.task_id,
               targets.ordinal, samples.sample_ordinal
        FROM run_groups AS groups
        JOIN run_group_tasks AS tasks ON tasks.group_id = groups.group_id
        JOIN run_group_targets AS targets ON targets.group_id = groups.group_id
        JOIN run_group_sample_ordinals AS samples
          ON samples.group_id = groups.group_id
        """
    )
    op.execute(
        """
        INSERT INTO run_group_attempt_initial_jobs (
            slot_id, group_id, task_id, job_id
        )
        SELECT slots.slot_id, slots.group_id, slots.task_id, jobs.job_id
        FROM run_group_attempt_slots AS slots
        JOIN run_group_jobs AS jobs
          ON jobs.group_id = slots.group_id AND jobs.task_id = slots.task_id
        """
    )
    op.execute(
        """
        DO $$
        BEGIN
          IF EXISTS (
            SELECT 1
            FROM run_groups AS groups
            JOIN run_group_sample_ordinals AS samples
              ON samples.group_id = groups.group_id
            GROUP BY groups.group_id, groups.n_attempts
            HAVING count(samples.sample_ordinal) <> groups.n_attempts
          ) THEN
            RAISE EXCEPTION 'run-group sample-domain backfill count mismatch';
          END IF;
          IF EXISTS (
            SELECT 1
            FROM run_groups AS groups
            JOIN run_group_sample_ordinals AS samples
              ON samples.group_id = groups.group_id
            LEFT JOIN run_group_attempt_slots AS slots
              ON slots.group_id = groups.group_id
            GROUP BY groups.group_id, groups.planned_trial_count
            HAVING count(DISTINCT slots.slot_id) <> groups.planned_trial_count
          ) THEN
            RAISE EXCEPTION 'run-group attempt slot backfill count mismatch';
          END IF;
          IF EXISTS (
            SELECT 1
            FROM run_group_attempt_slots AS slots
            LEFT JOIN run_group_attempt_initial_jobs AS initial_jobs
              ON initial_jobs.slot_id = slots.slot_id
            GROUP BY slots.slot_id
            HAVING count(initial_jobs.job_id) <> 1
          ) THEN
            RAISE EXCEPTION 'run-group initial job backfill count mismatch';
          END IF;
        END $$
        """
    )


def downgrade() -> None:
    op.drop_index(
        op.f("ix_run_group_attempt_initial_jobs_job_id"),
        table_name="run_group_attempt_initial_jobs",
    )
    op.drop_table("run_group_attempt_initial_jobs")
    op.drop_index(
        op.f("ix_run_group_attempt_slots_group_id"),
        table_name="run_group_attempt_slots",
    )
    op.drop_table("run_group_attempt_slots")
    op.drop_table("run_group_sample_ordinals")
    op.drop_constraint(
        op.f("uq_run_group_jobs_group_id_task_id_job_id"),
        "run_group_jobs",
        type_="unique",
    )
    op.drop_constraint(
        op.f("uq_run_groups_group_id_n_attempts"),
        "run_groups",
        type_="unique",
    )
