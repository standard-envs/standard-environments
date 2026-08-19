"""110: fully normalized, version-bound diagnostic evidence.

Revision ID: 110a1b2c3d4e
Revises: 021a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "110a1b2c3d4e"
down_revision: str | None = "021a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_HINT_RUNGS = ("oracle", "l0", "l1", "l2", "l3")
_CURVE_SHAPES = (
    "oracle_below_one",
    "baseline_passes",
    "flat_ceiling",
    "flat_floor",
    "monotonic",
    "step",
    "non_monotonic",
)
_BUCKETS = ("task", "agent", "harness", "undetermined")
_MEASUREMENT_STATUSES = ("measured", "not_measured")
_GATE_OUTCOMES = (
    "void",
    "not_run",
    "nop_positive",
    "oracle_below_one",
    "checks_failed",
    "passing",
)
_GATE_ERRORS = (
    "reward_file_missing",
    "image_unresolvable",
    "verifier_failed",
    "artifact_missing",
    "judge_unavailable",
    "timeout",
    "container_crashed",
    "credentials_failed",
    "harness_error",
)
_GATE_RUNGS = ("nop", "oracle")


def _uuid_pk(name: str) -> sa.Column:
    return sa.Column(
        name,
        sa.Uuid(),
        server_default=sa.text("gen_random_uuid()"),
        nullable=False,
    )


def _created(name: str) -> sa.Column:
    return sa.Column(
        name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
    )


def _digest_columns() -> tuple[sa.Column, sa.Column]:
    return (
        sa.Column(
            "digest",
            sa.Text(),
            sa.ForeignKey("tasks.digest", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "task_id",
            sa.Uuid(),
            sa.ForeignKey("tasks.task_id", ondelete="SET NULL"),
            nullable=True,
        ),
    )


def _index_digest_and_task(table: str) -> None:
    op.create_index(f"ix_{table}_digest", table, ["digest"])
    op.create_index(f"ix_{table}_task_id", table, ["task_id"])


def upgrade() -> None:
    for enum in (
        postgresql.ENUM(*_HINT_RUNGS, name="hint_rung"),
        postgresql.ENUM(*_CURVE_SHAPES, name="hint_curve_shape"),
        postgresql.ENUM(*_BUCKETS, name="failure_attribution_bucket"),
        postgresql.ENUM(*_MEASUREMENT_STATUSES, name="measurement_status"),
        postgresql.ENUM(*_GATE_OUTCOMES, name="gate_outcome"),
    ):
        enum.create(op.get_bind(), checkfirst=False)

    hint_rung = postgresql.ENUM(*_HINT_RUNGS, name="hint_rung", create_type=False)
    curve_shape = postgresql.ENUM(
        *_CURVE_SHAPES, name="hint_curve_shape", create_type=False
    )
    bucket = postgresql.ENUM(
        *_BUCKETS, name="failure_attribution_bucket", create_type=False
    )
    measurement_status = postgresql.ENUM(
        *_MEASUREMENT_STATUSES, name="measurement_status", create_type=False
    )
    gate_outcome = postgresql.ENUM(
        *_GATE_OUTCOMES, name="gate_outcome", create_type=False
    )
    gate_error = postgresql.ENUM(*_GATE_ERRORS, name="gate_error", create_type=False)
    gate_rung = postgresql.ENUM(*_GATE_RUNGS, name="gate_rung", create_type=False)

    op.create_table(
        "diagnostic_model_sets",
        _uuid_pk("model_set_id"),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("n_members", sa.Integer(), nullable=False),
        _created("created_at"),
        sa.CheckConstraint("btrim(name) <> ''", name="name_nonblank"),
        sa.CheckConstraint("version >= 1", name="version_positive"),
        sa.CheckConstraint("n_members > 0", name="n_members_positive"),
        sa.PrimaryKeyConstraint("model_set_id"),
        sa.UniqueConstraint("name", "version"),
    )
    op.create_table(
        "diagnostic_model_set_members",
        _uuid_pk("member_id"),
        sa.Column(
            "model_set_id",
            sa.Uuid(),
            sa.ForeignKey("diagnostic_model_sets.model_set_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "model_id",
            sa.Uuid(),
            sa.ForeignKey("models.model_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.CheckConstraint("ordinal >= 0", name="ordinal_non_negative"),
        sa.PrimaryKeyConstraint("member_id"),
        sa.UniqueConstraint("model_set_id", "model_id"),
        sa.UniqueConstraint("model_set_id", "ordinal"),
    )
    op.create_index(
        "ix_diagnostic_model_set_members_model_set_id",
        "diagnostic_model_set_members",
        ["model_set_id"],
    )
    op.create_index(
        "ix_diagnostic_model_set_members_model_id",
        "diagnostic_model_set_members",
        ["model_id"],
    )

    op.create_table(
        "hint_curve_runs",
        _uuid_pk("run_id"),
        *_digest_columns(),
        sa.Column(
            "model_set_id",
            sa.Uuid(),
            sa.ForeignKey("diagnostic_model_sets.model_set_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("n_points", sa.Integer(), nullable=False),
        sa.Column("n_summaries", sa.Integer(), nullable=False),
        _created("completed_at"),
        sa.CheckConstraint(
            "digest IS NULL OR digest ~ '^sha256:[0-9a-f]{64}$'",
            name="digest_format",
        ),
        sa.CheckConstraint("n_points > 0", name="n_points_positive"),
        sa.CheckConstraint("n_summaries > 0", name="n_summaries_positive"),
        sa.PrimaryKeyConstraint("run_id"),
    )
    _index_digest_and_task("hint_curve_runs")
    op.create_index(
        "ix_hint_curve_runs_model_set_id", "hint_curve_runs", ["model_set_id"]
    )
    op.create_table(
        "hint_curve_points",
        _uuid_pk("point_id"),
        sa.Column(
            "run_id",
            sa.Uuid(),
            sa.ForeignKey("hint_curve_runs.run_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "member_id",
            sa.Uuid(),
            sa.ForeignKey(
                "diagnostic_model_set_members.member_id", ondelete="RESTRICT"
            ),
            nullable=False,
        ),
        sa.Column("agent_name", sa.Text(), nullable=False),
        sa.Column("rung", hint_rung, nullable=False),
        sa.Column("n_runs", sa.Integer(), nullable=False),
        sa.Column("aggregate_score", sa.Float(), nullable=False),
        sa.Column("aggregation_method", sa.Text(), nullable=False),
        sa.CheckConstraint("btrim(agent_name) <> ''", name="agent_name_nonblank"),
        sa.CheckConstraint(
            "btrim(aggregation_method) <> ''", name="aggregation_method_nonblank"
        ),
        sa.CheckConstraint("n_runs >= 3", name="n_runs_statistical_floor"),
        sa.CheckConstraint(
            "aggregate_score NOT IN ('NaN'::float8, 'Infinity'::float8, "
            "'-Infinity'::float8)",
            name="aggregate_score_finite",
        ),
        sa.PrimaryKeyConstraint("point_id"),
        sa.UniqueConstraint("run_id", "member_id", "agent_name", "rung"),
    )
    op.create_index("ix_hint_curve_points_run_id", "hint_curve_points", ["run_id"])
    op.create_index(
        "ix_hint_curve_points_member_id", "hint_curve_points", ["member_id"]
    )
    op.create_table(
        "hint_curve_point_evidence",
        sa.Column(
            "run_id",
            sa.Uuid(),
            sa.ForeignKey("hint_curve_runs.run_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "point_id",
            sa.Uuid(),
            sa.ForeignKey("hint_curve_points.point_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "trial_id",
            sa.Uuid(),
            sa.ForeignKey("trials.trial_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("score", sa.Float(), nullable=False),
        sa.CheckConstraint(
            "score NOT IN ('NaN'::float8, 'Infinity'::float8, '-Infinity'::float8)",
            name="score_finite",
        ),
        sa.PrimaryKeyConstraint("point_id", "trial_id"),
        sa.UniqueConstraint("run_id", "trial_id"),
    )
    op.create_index(
        "ix_hint_curve_point_evidence_run_id",
        "hint_curve_point_evidence",
        ["run_id"],
    )
    op.create_index(
        "ix_hint_curve_point_evidence_trial_id",
        "hint_curve_point_evidence",
        ["trial_id"],
    )
    op.create_table(
        "hint_curve_summaries",
        _uuid_pk("summary_id"),
        sa.Column(
            "run_id",
            sa.Uuid(),
            sa.ForeignKey("hint_curve_runs.run_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "member_id",
            sa.Uuid(),
            sa.ForeignKey(
                "diagnostic_model_set_members.member_id", ondelete="RESTRICT"
            ),
            nullable=False,
        ),
        sa.Column("curve_shape", curve_shape, nullable=False),
        sa.Column("rung_at_first_pass", hint_rung),
        sa.Column("cross_agent_variance_l2", sa.Float()),
        _created("computed_at"),
        sa.CheckConstraint(
            "cross_agent_variance_l2 IS NULL OR cross_agent_variance_l2 >= 0",
            name="cross_agent_variance_l2_non_negative",
        ),
        sa.CheckConstraint(
            "cross_agent_variance_l2 IS NULL OR cross_agent_variance_l2 NOT IN "
            "('NaN'::float8, 'Infinity'::float8, '-Infinity'::float8)",
            name="cross_agent_variance_l2_finite",
        ),
        sa.PrimaryKeyConstraint("summary_id"),
        sa.UniqueConstraint("run_id", "member_id"),
    )
    op.create_index(
        "ix_hint_curve_summaries_run_id", "hint_curve_summaries", ["run_id"]
    )
    op.create_index(
        "ix_hint_curve_summaries_member_id", "hint_curve_summaries", ["member_id"]
    )

    op.create_table(
        "failure_attribution_runs",
        _uuid_pk("run_id"),
        *_digest_columns(),
        sa.Column(
            "model_set_id",
            sa.Uuid(),
            sa.ForeignKey("diagnostic_model_sets.model_set_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("aggregation_method", sa.Text(), nullable=False),
        sa.Column("n_attributions", sa.Integer(), nullable=False),
        _created("completed_at"),
        sa.CheckConstraint(
            "btrim(aggregation_method) <> ''", name="aggregation_method_nonblank"
        ),
        sa.CheckConstraint("n_attributions > 0", name="n_attributions_positive"),
        sa.CheckConstraint(
            "digest IS NULL OR digest ~ '^sha256:[0-9a-f]{64}$'",
            name="digest_format",
        ),
        sa.PrimaryKeyConstraint("run_id"),
    )
    _index_digest_and_task("failure_attribution_runs")
    op.create_index(
        "ix_failure_attribution_runs_model_set_id",
        "failure_attribution_runs",
        ["model_set_id"],
    )
    op.create_table(
        "failure_attributions",
        _uuid_pk("attribution_id"),
        sa.Column(
            "run_id",
            sa.Uuid(),
            sa.ForeignKey("failure_attribution_runs.run_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "trial_id",
            sa.Uuid(),
            sa.ForeignKey("trials.trial_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("bucket", bucket, nullable=False),
        sa.Column("mode", sa.Text(), nullable=False),
        sa.Column("reasoning", sa.Text(), nullable=False),
        sa.Column("cross_model_agreement", sa.Float(), nullable=False),
        _created("attributed_at"),
        sa.CheckConstraint("btrim(mode) <> ''", name="mode_nonblank"),
        sa.CheckConstraint("btrim(reasoning) <> ''", name="reasoning_nonblank"),
        sa.CheckConstraint(
            "cross_model_agreement >= 0 AND cross_model_agreement <= 1",
            name="cross_model_agreement_range",
        ),
        sa.CheckConstraint(
            "cross_model_agreement NOT IN "
            "('NaN'::float8, 'Infinity'::float8, '-Infinity'::float8)",
            name="cross_model_agreement_finite",
        ),
        sa.PrimaryKeyConstraint("attribution_id"),
        sa.UniqueConstraint("run_id", "trial_id"),
    )
    op.create_index(
        "ix_failure_attributions_run_id", "failure_attributions", ["run_id"]
    )
    op.create_index(
        "ix_failure_attributions_trial_id", "failure_attributions", ["trial_id"]
    )

    op.create_table(
        "discrimination_runs",
        _uuid_pk("run_id"),
        *_digest_columns(),
        sa.Column(
            "model_set_id",
            sa.Uuid(),
            sa.ForeignKey("diagnostic_model_sets.model_set_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("aggregation_method", sa.Text(), nullable=False),
        _created("completed_at"),
        sa.CheckConstraint(
            "btrim(aggregation_method) <> ''", name="aggregation_method_nonblank"
        ),
        sa.CheckConstraint(
            "digest IS NULL OR digest ~ '^sha256:[0-9a-f]{64}$'",
            name="digest_format",
        ),
        sa.PrimaryKeyConstraint("run_id"),
    )
    _index_digest_and_task("discrimination_runs")
    op.create_index(
        "ix_discrimination_runs_model_set_id",
        "discrimination_runs",
        ["model_set_id"],
    )
    op.create_table(
        "discrimination_results",
        _uuid_pk("result_id"),
        sa.Column(
            "run_id",
            sa.Uuid(),
            sa.ForeignKey("discrimination_runs.run_id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
        ),
        sa.Column("status", measurement_status, nullable=False),
        sa.Column("value", sa.Float()),
        sa.Column("reason", sa.Text()),
        sa.Column("n_evidence", sa.Integer(), nullable=False),
        _created("computed_at"),
        sa.CheckConstraint(
            "(status = 'measured' AND value IS NOT NULL AND reason IS NULL) OR "
            "(status = 'not_measured' AND value IS NULL AND reason IS NOT NULL "
            "AND btrim(reason) <> '')",
            name="measurement_shape",
        ),
        sa.CheckConstraint(
            "(status = 'measured' AND n_evidence > 0) OR "
            "(status = 'not_measured' AND n_evidence = 0)",
            name="evidence_count_shape",
        ),
        sa.CheckConstraint("n_evidence >= 0", name="n_evidence_non_negative"),
        sa.CheckConstraint(
            "value IS NULL OR value NOT IN "
            "('NaN'::float8, 'Infinity'::float8, '-Infinity'::float8)",
            name="value_finite",
        ),
        sa.PrimaryKeyConstraint("result_id"),
    )
    op.create_table(
        "discrimination_evidence",
        sa.Column(
            "result_id",
            sa.Uuid(),
            sa.ForeignKey("discrimination_results.result_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "trial_id",
            sa.Uuid(),
            sa.ForeignKey("trials.trial_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "member_id",
            sa.Uuid(),
            sa.ForeignKey(
                "diagnostic_model_set_members.member_id", ondelete="RESTRICT"
            ),
            nullable=False,
        ),
        sa.Column("score", sa.Float(), nullable=False),
        sa.CheckConstraint(
            "score NOT IN ('NaN'::float8, 'Infinity'::float8, '-Infinity'::float8)",
            name="score_finite",
        ),
        sa.PrimaryKeyConstraint("result_id", "trial_id"),
    )
    op.create_index(
        "ix_discrimination_evidence_trial_id",
        "discrimination_evidence",
        ["trial_id"],
    )
    op.create_index(
        "ix_discrimination_evidence_member_id",
        "discrimination_evidence",
        ["member_id"],
    )

    op.create_table(
        "gate_history",
        _uuid_pk("history_id"),
        *_digest_columns(),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("outcome", gate_outcome, nullable=False),
        sa.Column("canary_present", sa.Boolean(), nullable=False),
        sa.Column("schema_valid", sa.Boolean(), nullable=False),
        sa.Column("quality_check_passed", sa.Boolean(), nullable=False),
        sa.Column("quality_check_notes", sa.Text()),
        sa.Column("gate_error", gate_error),
        sa.Column("gate_error_detail", sa.Text()),
        sa.Column("n_rungs", sa.Integer(), nullable=False),
        _created("recorded_at"),
        sa.CheckConstraint(
            "digest IS NULL OR digest ~ '^sha256:[0-9a-f]{64}$'",
            name="digest_format",
        ),
        sa.CheckConstraint(
            "gate_error IS NOT NULL OR gate_error_detail IS NULL",
            name="gate_error_detail_requires_code",
        ),
        sa.CheckConstraint("n_rungs > 0 AND n_rungs <= 2", name="n_rungs_range"),
        sa.PrimaryKeyConstraint("history_id"),
        sa.UniqueConstraint("digest", "checked_at"),
    )
    _index_digest_and_task("gate_history")
    op.create_table(
        "gate_history_rungs",
        _uuid_pk("history_rung_id"),
        sa.Column(
            "history_id",
            sa.Uuid(),
            sa.ForeignKey("gate_history.history_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("rung", gate_rung, nullable=False),
        sa.Column(
            "job_id",
            sa.Uuid(),
            nullable=False,
        ),
        sa.Column("reward", sa.Float()),
        sa.Column("exceptions", sa.Integer(), nullable=False),
        sa.Column("gate_error", gate_error),
        sa.Column("gate_error_detail", sa.Text()),
        sa.Column("n_trials", sa.Integer(), nullable=False),
        sa.CheckConstraint("exceptions >= 0", name="exceptions_non_negative"),
        sa.CheckConstraint("n_trials >= 0", name="n_trials_non_negative"),
        sa.CheckConstraint(
            "reward IS NULL OR reward NOT IN "
            "('NaN'::float8, 'Infinity'::float8, '-Infinity'::float8)",
            name="reward_finite",
        ),
        sa.CheckConstraint(
            "gate_error IS NOT NULL OR gate_error_detail IS NULL",
            name="gate_error_detail_requires_code",
        ),
        sa.PrimaryKeyConstraint("history_rung_id"),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["job_submissions.job_id"],
            name="fk_gate_history_rungs_job_submission",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["validity_gate_runs.job_id"],
            name="fk_gate_history_rungs_validity_gate_run",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("history_id", "rung"),
    )
    op.create_index(
        "ix_gate_history_rungs_history_id", "gate_history_rungs", ["history_id"]
    )
    op.create_index("ix_gate_history_rungs_job_id", "gate_history_rungs", ["job_id"])
    op.create_table(
        "gate_history_trials",
        sa.Column(
            "history_rung_id",
            sa.Uuid(),
            sa.ForeignKey("gate_history_rungs.history_rung_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "trial_id",
            sa.Uuid(),
            sa.ForeignKey("trials.trial_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("history_rung_id", "trial_id"),
    )
    op.create_index(
        "ix_gate_history_trials_trial_id", "gate_history_trials", ["trial_id"]
    )

    for table in ("calibration_points", "calibration_summaries"):
        op.add_column(table, sa.Column("task_digest", sa.Text(), nullable=True))
        op.execute(
            f"UPDATE {table} AS diagnostic SET task_digest = task.digest "
            "FROM tasks AS task WHERE diagnostic.task_id = task.task_id"
        )
        op.create_foreign_key(
            op.f(f"fk_{table}_task_digest"),
            table,
            "tasks",
            ["task_digest"],
            ["digest"],
            ondelete="RESTRICT",
        )
        op.create_index(f"ix_{table}_task_digest", table, ["task_digest"])
        op.create_check_constraint(
            "task_digest_format",
            table,
            "task_digest IS NULL OR task_digest ~ '^sha256:[0-9a-f]{64}$'",
        )
        op.create_check_constraint(
            "task_identity_shape",
            table,
            "(task_id IS NULL AND task_digest IS NULL) OR "
            "(task_id IS NOT NULL AND task_digest IS NOT NULL)",
        )

    # The two historical calibration tables previously carried only task_id.
    # Validate the complete version identity before installing the runtime
    # triggers so an already inconsistent database fails this migration
    # explicitly instead of making the diagnostics endpoint fail later.
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM calibration_points AS point
                LEFT JOIN tasks AS task
                  ON task.task_id = point.task_id
                 AND task.digest = point.task_digest
                LEFT JOIN trials AS trial
                  ON trial.trial_id = point.trial_id
                 AND trial.task_id = point.task_id
                 AND trial.task_digest = point.task_digest
                LEFT JOIN gt_grades AS grade
                  ON grade.grade_id = point.gt_grade_id
                 AND grade.trial_id = point.trial_id
                 AND grade.criterion_id = point.criterion_id
                 AND grade.score = point.gt_score
                WHERE point.task_id IS NOT NULL
                  AND (task.task_id IS NULL OR trial.trial_id IS NULL
                       OR grade.grade_id IS NULL)
            ) THEN
                RAISE EXCEPTION 'legacy calibration evidence identity mismatch'
                    USING ERRCODE = 'foreign_key_violation';
            END IF;
            IF EXISTS (
                SELECT 1 FROM calibration_summaries AS summary
                LEFT JOIN tasks AS task
                  ON task.task_id = summary.task_id
                 AND task.digest = summary.task_digest
                WHERE summary.task_id IS NOT NULL AND task.task_id IS NULL
            ) THEN
                RAISE EXCEPTION 'legacy calibration summary identity mismatch'
                    USING ERRCODE = 'foreign_key_violation';
            END IF;
        END;
        $$;
        """
    )

    for table, column, referent in (
        ("calibration_points", "trial_id", "trials"),
        ("calibration_points", "gt_grade_id", "gt_grades"),
        ("calibration_points", "task_id", "tasks"),
        ("calibration_summaries", "task_id", "tasks"),
    ):
        op.drop_constraint(op.f(f"fk_{table}_{column}"), table, type_="foreignkey")
        referent_column = {
            "trial_id": "trial_id",
            "gt_grade_id": "grade_id",
            "task_id": "task_id",
        }[column]
        op.create_foreign_key(
            op.f(f"fk_{table}_{column}"),
            table,
            referent,
            [column],
            [referent_column],
            ondelete="RESTRICT",
        )

    for name, table, expression in (
        (
            "judge_score_finite",
            "calibration_points",
            "judge_score NOT IN ('NaN'::float8, 'Infinity'::float8, "
            "'-Infinity'::float8)",
        ),
        (
            "gt_score_finite",
            "calibration_points",
            "gt_score NOT IN ('NaN'::float8, 'Infinity'::float8, '-Infinity'::float8)",
        ),
        (
            "agreement_rate_finite",
            "calibration_summaries",
            "agreement_rate IS NULL OR agreement_rate NOT IN "
            "('NaN'::float8, 'Infinity'::float8, '-Infinity'::float8)",
        ),
        (
            "mean_absolute_error_finite",
            "calibration_summaries",
            "mean_absolute_error IS NULL OR mean_absolute_error NOT IN "
            "('NaN'::float8, 'Infinity'::float8, '-Infinity'::float8)",
        ),
        (
            "mean_bias_finite",
            "calibration_summaries",
            "mean_bias IS NULL OR mean_bias NOT IN "
            "('NaN'::float8, 'Infinity'::float8, '-Infinity'::float8)",
        ),
    ):
        op.create_check_constraint(name, table, expression)

    op.execute(
        """
        CREATE FUNCTION diagnostics_append_only() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION '% is append-only', TG_TABLE_NAME
                USING ERRCODE = 'integrity_constraint_violation';
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    for table in (
        "diagnostic_model_sets",
        "diagnostic_model_set_members",
        "hint_curve_runs",
        "hint_curve_points",
        "hint_curve_point_evidence",
        "hint_curve_summaries",
        "failure_attribution_runs",
        "failure_attributions",
        "discrimination_runs",
        "discrimination_results",
        "discrimination_evidence",
        "gate_history",
        "gate_history_rungs",
        "gate_history_trials",
    ):
        op.execute(
            f"CREATE TRIGGER trg_{table}_append_only "
            f"BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION diagnostics_append_only();"
        )

    op.execute(
        """
        CREATE FUNCTION lock_diagnostic_model_set() RETURNS trigger AS $$
        DECLARE target uuid;
        BEGIN
            target := NEW.model_set_id;
            PERFORM 1 FROM diagnostic_model_sets
                WHERE model_set_id = target FOR UPDATE;
            IF TG_TABLE_NAME = 'diagnostic_model_set_members' THEN
                PERFORM 1 FROM models WHERE model_id = NEW.model_id FOR SHARE;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        CREATE TRIGGER trg_model_set_members_lock_parent
            BEFORE INSERT ON diagnostic_model_set_members
            FOR EACH ROW EXECUTE FUNCTION lock_diagnostic_model_set();
        CREATE TRIGGER trg_hint_curve_runs_lock_model_set
            BEFORE INSERT ON hint_curve_runs
            FOR EACH ROW EXECUTE FUNCTION lock_diagnostic_model_set();
        CREATE TRIGGER trg_failure_runs_lock_model_set
            BEFORE INSERT ON failure_attribution_runs
            FOR EACH ROW EXECUTE FUNCTION lock_diagnostic_model_set();
        CREATE TRIGGER trg_discrimination_runs_lock_model_set
            BEFORE INSERT ON discrimination_runs
            FOR EACH ROW EXECUTE FUNCTION lock_diagnostic_model_set();

        CREATE FUNCTION diagnostic_model_set_complete() RETURNS trigger AS $$
        DECLARE target uuid;
        DECLARE expected integer;
        DECLARE actual integer;
        BEGIN
            target := CASE WHEN TG_TABLE_NAME = 'diagnostic_model_sets'
                THEN COALESCE(NEW.model_set_id, OLD.model_set_id)
                ELSE COALESCE(NEW.model_set_id, OLD.model_set_id) END;
            SELECT n_members INTO expected FROM diagnostic_model_sets
                WHERE model_set_id = target;
            IF expected IS NULL THEN RETURN NULL; END IF;
            SELECT count(*) INTO actual FROM diagnostic_model_set_members
                WHERE model_set_id = target;
            IF actual <> expected THEN
                RAISE EXCEPTION
                    'diagnostic model set member count % does not match expected %',
                    actual, expected USING ERRCODE = 'check_violation';
            END IF;
            RETURN NULL;
        END;
        $$ LANGUAGE plpgsql;
        CREATE CONSTRAINT TRIGGER trg_model_sets_complete
            AFTER INSERT ON diagnostic_model_sets
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
            EXECUTE FUNCTION diagnostic_model_set_complete();
        CREATE CONSTRAINT TRIGGER trg_model_set_members_complete
            AFTER INSERT ON diagnostic_model_set_members
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
            EXECUTE FUNCTION diagnostic_model_set_complete();

        CREATE FUNCTION diagnostic_run_children_complete() RETURNS trigger AS $$
        DECLARE target uuid;
        DECLARE expected_one integer;
        DECLARE expected_two integer;
        DECLARE actual_one integer;
        DECLARE actual_two integer;
        BEGIN
            IF TG_TABLE_NAME IN ('hint_curve_runs', 'hint_curve_points',
                                 'hint_curve_summaries') THEN
                IF TG_TABLE_NAME = 'hint_curve_runs' THEN
                    target := NEW.run_id;
                ELSE
                    target := NEW.run_id;
                END IF;
                SELECT n_points, n_summaries INTO expected_one, expected_two
                    FROM hint_curve_runs WHERE run_id = target;
                IF expected_one IS NULL THEN RETURN NULL; END IF;
                SELECT count(*) INTO actual_one FROM hint_curve_points
                    WHERE run_id = target;
                SELECT count(*) INTO actual_two FROM hint_curve_summaries
                    WHERE run_id = target;
                IF actual_one <> expected_one OR actual_two <> expected_two THEN
                    RAISE EXCEPTION
                        'hint run child counts (%, %) do not match expected (%, %)',
                        actual_one, actual_two, expected_one, expected_two
                        USING ERRCODE = 'check_violation';
                END IF;
            ELSIF TG_TABLE_NAME = 'failure_attribution_runs' THEN
                target := NEW.run_id;
                SELECT n_attributions INTO expected_one
                    FROM failure_attribution_runs WHERE run_id = target;
                SELECT count(*) INTO actual_one FROM failure_attributions
                    WHERE run_id = target;
                IF actual_one <> expected_one THEN
                    RAISE EXCEPTION
                        'failure attribution count % does not match expected %',
                        actual_one, expected_one USING ERRCODE = 'check_violation';
                END IF;
            ELSIF TG_TABLE_NAME = 'failure_attributions' THEN
                target := NEW.run_id;
                SELECT n_attributions INTO expected_one
                    FROM failure_attribution_runs WHERE run_id = target;
                IF expected_one IS NULL THEN RETURN NULL; END IF;
                SELECT count(*) INTO actual_one FROM failure_attributions
                    WHERE run_id = target;
                IF actual_one <> expected_one THEN
                    RAISE EXCEPTION
                        'failure attribution count % does not match expected %',
                        actual_one, expected_one USING ERRCODE = 'check_violation';
                END IF;
            ELSIF TG_TABLE_NAME = 'discrimination_runs' THEN
                target := NEW.run_id;
                SELECT count(*) INTO actual_one FROM discrimination_results
                    WHERE run_id = target;
                IF actual_one <> 1 THEN
                    RAISE EXCEPTION 'discrimination run must have exactly one result'
                        USING ERRCODE = 'check_violation';
                END IF;
            ELSE
                target := NEW.run_id;
                SELECT count(*) INTO actual_one FROM discrimination_results
                    WHERE run_id = target;
                IF actual_one <> 1 THEN
                    RAISE EXCEPTION 'discrimination run must have exactly one result'
                        USING ERRCODE = 'check_violation';
                END IF;
            END IF;
            RETURN NULL;
        END;
        $$ LANGUAGE plpgsql;
        CREATE CONSTRAINT TRIGGER trg_hint_runs_complete
            AFTER INSERT ON hint_curve_runs DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION diagnostic_run_children_complete();
        CREATE CONSTRAINT TRIGGER trg_hint_points_complete
            AFTER INSERT ON hint_curve_points DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION diagnostic_run_children_complete();
        CREATE CONSTRAINT TRIGGER trg_hint_summaries_complete
            AFTER INSERT ON hint_curve_summaries DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION diagnostic_run_children_complete();
        CREATE CONSTRAINT TRIGGER trg_failure_runs_complete
            AFTER INSERT ON failure_attribution_runs DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION diagnostic_run_children_complete();
        CREATE CONSTRAINT TRIGGER trg_failure_rows_complete
            AFTER INSERT ON failure_attributions DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION diagnostic_run_children_complete();
        CREATE CONSTRAINT TRIGGER trg_discrimination_runs_complete
            AFTER INSERT ON discrimination_runs DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION diagnostic_run_children_complete();
        CREATE CONSTRAINT TRIGGER trg_discrimination_result_complete
            AFTER INSERT ON discrimination_results DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION diagnostic_run_children_complete();

        CREATE FUNCTION preserve_diagnostic_identity() RETURNS trigger AS $$
        DECLARE referenced boolean;
        BEGIN
            IF TG_TABLE_NAME = 'models' THEN
                IF (OLD.name, OLD.provider) IS DISTINCT FROM (NEW.name, NEW.provider)
                   AND to_regclass('public.diagnostic_model_set_members')
                       IS NOT NULL THEN
                    EXECUTE 'SELECT EXISTS (
                        SELECT 1 FROM diagnostic_model_set_members
                        WHERE model_id = $1)'
                        INTO referenced USING OLD.model_id;
                    IF referenced THEN
                        RAISE EXCEPTION
                            'referenced diagnostic model identity is immutable'
                            USING ERRCODE = 'integrity_constraint_violation';
                    END IF;
                END IF;
            ELSIF TG_TABLE_NAME = 'trials' THEN
                referenced := false;
                IF (OLD.task_digest, OLD.model_id, OLD.agent_name)
                   IS DISTINCT FROM
                   (NEW.task_digest, NEW.model_id, NEW.agent_name)
                   AND to_regclass('public.hint_curve_point_evidence')
                       IS NOT NULL THEN
                    EXECUTE 'SELECT EXISTS (
                        SELECT 1 FROM hint_curve_point_evidence
                        WHERE trial_id = $1)'
                        INTO referenced USING OLD.trial_id;
                END IF;
                IF NOT referenced
                   AND (OLD.task_digest, OLD.model_id)
                       IS DISTINCT FROM (NEW.task_digest, NEW.model_id)
                   AND to_regclass('public.failure_attributions') IS NOT NULL THEN
                    EXECUTE 'SELECT EXISTS (
                        SELECT 1 FROM failure_attributions WHERE trial_id = $1)'
                        INTO referenced USING OLD.trial_id;
                END IF;
                IF NOT referenced
                   AND (OLD.task_digest, OLD.model_id)
                       IS DISTINCT FROM (NEW.task_digest, NEW.model_id)
                   AND to_regclass('public.discrimination_evidence') IS NOT NULL THEN
                    EXECUTE 'SELECT EXISTS (
                        SELECT 1 FROM discrimination_evidence WHERE trial_id = $1)'
                        INTO referenced USING OLD.trial_id;
                END IF;
                IF NOT referenced
                   AND (OLD.task_digest, OLD.job_id)
                       IS DISTINCT FROM (NEW.task_digest, NEW.job_id)
                   AND to_regclass('public.gate_history_trials') IS NOT NULL THEN
                    EXECUTE 'SELECT EXISTS (
                        SELECT 1 FROM gate_history_trials WHERE trial_id = $1)'
                        INTO referenced USING OLD.trial_id;
                END IF;
                IF NOT referenced
                   AND (OLD.task_id, OLD.task_digest)
                       IS DISTINCT FROM (NEW.task_id, NEW.task_digest)
                   AND to_regclass('public.calibration_points') IS NOT NULL THEN
                    EXECUTE 'SELECT EXISTS (
                        SELECT 1 FROM calibration_points
                        WHERE trial_id = $1 AND task_id IS NOT NULL)'
                        INTO referenced USING OLD.trial_id;
                END IF;
                IF referenced THEN
                    RAISE EXCEPTION
                        'diagnostic evidence trial identity is immutable'
                        USING ERRCODE = 'integrity_constraint_violation';
                END IF;
            ELSE
                IF (OLD.trial_id, OLD.criterion_id, OLD.score)
                   IS DISTINCT FROM
                   (NEW.trial_id, NEW.criterion_id, NEW.score)
                   AND to_regclass('public.calibration_points') IS NOT NULL THEN
                    EXECUTE 'SELECT EXISTS (
                        SELECT 1 FROM calibration_points WHERE gt_grade_id = $1)'
                        INTO referenced USING OLD.grade_id;
                    IF referenced THEN
                        RAISE EXCEPTION
                            'calibration ground-truth identity is immutable'
                            USING ERRCODE = 'integrity_constraint_violation';
                    END IF;
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        CREATE TRIGGER trg_models_preserve_diagnostic_identity
            BEFORE UPDATE OF name, provider ON models
            FOR EACH ROW EXECUTE FUNCTION preserve_diagnostic_identity();
        CREATE TRIGGER trg_trials_preserve_diagnostic_identity
            BEFORE UPDATE OF task_id, task_digest, model_id, agent_name, job_id
            ON trials
            FOR EACH ROW EXECUTE FUNCTION preserve_diagnostic_identity();
        CREATE TRIGGER trg_gt_grades_preserve_calibration_identity
            BEFORE UPDATE OF trial_id, criterion_id, score ON gt_grades
            FOR EACH ROW EXECUTE FUNCTION preserve_diagnostic_identity();
        CREATE CONSTRAINT TRIGGER trg_models_preserve_diagnostic_identity_deferred
            AFTER UPDATE ON models DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION preserve_diagnostic_identity();
        CREATE CONSTRAINT TRIGGER trg_trials_preserve_diagnostic_identity_deferred
            AFTER UPDATE ON trials DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION preserve_diagnostic_identity();
        CREATE CONSTRAINT TRIGGER trg_gt_grades_preserve_calibration_identity_deferred
            AFTER UPDATE ON gt_grades DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION preserve_diagnostic_identity();

        CREATE FUNCTION preserve_gate_run_identity() RETURNS trigger AS $$
        BEGIN
            IF (OLD.task_id, OLD.digest, OLD.rung)
               IS DISTINCT FROM (NEW.task_id, NEW.digest, NEW.rung)
               AND EXISTS (
                   SELECT 1 FROM gate_history_rungs WHERE job_id = OLD.job_id
               ) THEN
                RAISE EXCEPTION 'referenced validity gate run identity is immutable'
                    USING ERRCODE = 'integrity_constraint_violation';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        CREATE TRIGGER trg_validity_gate_runs_preserve_history_identity
            BEFORE UPDATE OF task_id, digest, rung ON validity_gate_runs
            FOR EACH ROW EXECUTE FUNCTION preserve_gate_run_identity();
        CREATE CONSTRAINT TRIGGER
            trg_validity_gate_runs_preserve_history_identity_deferred
            AFTER UPDATE ON validity_gate_runs DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION preserve_gate_run_identity();

        CREATE FUNCTION preserve_calibration_version_identity() RETURNS trigger AS $$
        BEGIN
            IF TG_TABLE_NAME = 'calibration_points' THEN
                IF (OLD.task_id, OLD.task_digest, OLD.trial_id,
                    OLD.gt_grade_id, OLD.criterion_id, OLD.gt_score)
                   IS DISTINCT FROM
                   (NEW.task_id, NEW.task_digest, NEW.trial_id,
                    NEW.gt_grade_id, NEW.criterion_id, NEW.gt_score) THEN
                    RAISE EXCEPTION 'calibration point identity is immutable'
                        USING ERRCODE = 'integrity_constraint_violation';
                END IF;
            ELSIF (OLD.task_id, OLD.task_digest, OLD.criterion_id,
                   OLD.window_start, OLD.window_end)
                  IS DISTINCT FROM
                  (NEW.task_id, NEW.task_digest, NEW.criterion_id,
                   NEW.window_start, NEW.window_end) THEN
                RAISE EXCEPTION 'calibration summary identity is immutable'
                    USING ERRCODE = 'integrity_constraint_violation';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        CREATE TRIGGER trg_calibration_points_preserve_version_identity
            BEFORE UPDATE OF task_id, task_digest, trial_id, gt_grade_id,
                criterion_id, gt_score ON calibration_points
            FOR EACH ROW EXECUTE FUNCTION preserve_calibration_version_identity();
        CREATE TRIGGER trg_calibration_summaries_preserve_version_identity
            BEFORE UPDATE OF task_id, task_digest, criterion_id,
                window_start, window_end ON calibration_summaries
            FOR EACH ROW EXECUTE FUNCTION preserve_calibration_version_identity();
        """
    )

    op.execute(
        """
        CREATE FUNCTION hint_curve_point_evidence_complete() RETURNS trigger AS $$
        DECLARE target uuid;
        DECLARE expected integer;
        DECLARE actual integer;
        BEGIN
            target := CASE WHEN TG_TABLE_NAME = 'hint_curve_points'
                THEN COALESCE(NEW.point_id, OLD.point_id)
                ELSE COALESCE(NEW.point_id, OLD.point_id) END;
            SELECT n_runs INTO expected FROM hint_curve_points WHERE point_id = target;
            IF expected IS NULL THEN RETURN NULL; END IF;
            SELECT count(*) INTO actual FROM hint_curve_point_evidence
                WHERE point_id = target;
            IF actual <> expected THEN
                RAISE EXCEPTION
                    'hint curve point evidence count % does not match n_runs %',
                    actual, expected USING ERRCODE = 'check_violation';
            END IF;
            RETURN NULL;
        END;
        $$ LANGUAGE plpgsql;
        CREATE CONSTRAINT TRIGGER trg_hint_curve_points_evidence
            AFTER INSERT OR UPDATE ON hint_curve_points
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
            EXECUTE FUNCTION hint_curve_point_evidence_complete();
        CREATE CONSTRAINT TRIGGER trg_hint_curve_evidence_count
            AFTER INSERT OR UPDATE OR DELETE ON hint_curve_point_evidence
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
            EXECUTE FUNCTION hint_curve_point_evidence_complete();
        """
    )

    op.execute(
        """
        CREATE FUNCTION diagnostics_task_digest_match() RETURNS trigger AS $$
        BEGIN
            IF NEW.task_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM tasks WHERE task_id = NEW.task_id AND digest = NEW.digest
            ) THEN
                RAISE EXCEPTION
                    'diagnostic task_id and digest identify different versions'
                    USING ERRCODE = 'foreign_key_violation';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    for table in (
        "hint_curve_runs",
        "failure_attribution_runs",
        "discrimination_runs",
        "gate_history",
    ):
        op.execute(
            f"CREATE TRIGGER trg_{table}_task_digest "
            f"BEFORE INSERT OR UPDATE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION diagnostics_task_digest_match();"
        )

    op.execute(
        """
        CREATE FUNCTION validate_hint_curve_point() RETURNS trigger AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM hint_curve_runs AS run
                JOIN diagnostic_model_set_members AS member
                  ON member.member_id = NEW.member_id
                 AND member.model_set_id = run.model_set_id
                WHERE run.run_id = NEW.run_id
            ) THEN
                RAISE EXCEPTION 'hint curve point member is outside the run model set'
                    USING ERRCODE = 'foreign_key_violation';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        CREATE TRIGGER trg_hint_curve_points_exact_member
            BEFORE INSERT OR UPDATE ON hint_curve_points
            FOR EACH ROW EXECUTE FUNCTION validate_hint_curve_point();

        CREATE FUNCTION validate_hint_curve_summary() RETURNS trigger AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM hint_curve_runs AS run
                JOIN diagnostic_model_set_members AS member
                  ON member.member_id = NEW.member_id
                 AND member.model_set_id = run.model_set_id
                WHERE run.run_id = NEW.run_id
            ) THEN
                RAISE EXCEPTION 'hint curve summary member is outside the run model set'
                    USING ERRCODE = 'foreign_key_violation';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        CREATE TRIGGER trg_hint_curve_summaries_exact_member
            BEFORE INSERT OR UPDATE ON hint_curve_summaries
            FOR EACH ROW EXECUTE FUNCTION validate_hint_curve_summary();

        CREATE FUNCTION validate_hint_curve_evidence() RETURNS trigger AS $$
        BEGIN
            PERFORM 1 FROM trials WHERE trial_id = NEW.trial_id FOR SHARE;
            IF NOT EXISTS (
                SELECT 1 FROM hint_curve_points AS point
                JOIN hint_curve_runs AS run ON run.run_id = point.run_id
                JOIN diagnostic_model_set_members AS member
                  ON member.member_id = point.member_id
                 AND member.model_set_id = run.model_set_id
                JOIN trials AS trial ON trial.trial_id = NEW.trial_id
                 AND trial.task_digest = run.digest
                 AND trial.model_id = member.model_id
                 AND trial.agent_name = point.agent_name
                WHERE point.point_id = NEW.point_id
                  AND point.run_id = NEW.run_id
            ) THEN
                RAISE EXCEPTION 'hint curve evidence task digest or model set mismatch'
                    USING ERRCODE = 'foreign_key_violation';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        CREATE TRIGGER trg_hint_curve_evidence_exact_trial
            BEFORE INSERT OR UPDATE ON hint_curve_point_evidence
            FOR EACH ROW EXECUTE FUNCTION validate_hint_curve_evidence();

        CREATE FUNCTION validate_gate_history_rung() RETURNS trigger AS $$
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
        CREATE TRIGGER trg_gate_history_rungs_exact_job
            BEFORE INSERT OR UPDATE ON gate_history_rungs
            FOR EACH ROW EXECUTE FUNCTION validate_gate_history_rung();

        CREATE FUNCTION validate_gate_history_trial() RETURNS trigger AS $$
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
        CREATE TRIGGER trg_gate_history_trials_exact_trial
            BEFORE INSERT OR UPDATE ON gate_history_trials
            FOR EACH ROW EXECUTE FUNCTION validate_gate_history_trial();

        CREATE FUNCTION validate_failure_attribution() RETURNS trigger AS $$
        BEGIN
            PERFORM 1 FROM trials WHERE trial_id = NEW.trial_id FOR SHARE;
            IF NOT EXISTS (
                SELECT 1 FROM failure_attribution_runs AS run
                JOIN trials AS trial ON trial.trial_id = NEW.trial_id
                 AND trial.task_digest = run.digest
                JOIN diagnostic_model_set_members AS member
                  ON member.model_set_id = run.model_set_id
                 AND member.model_id = trial.model_id
                WHERE run.run_id = NEW.run_id
            ) THEN
                RAISE EXCEPTION 'failure attribution trial is outside task/model set'
                    USING ERRCODE = 'foreign_key_violation';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        CREATE TRIGGER trg_failure_attributions_exact_trial
            BEFORE INSERT OR UPDATE ON failure_attributions
            FOR EACH ROW EXECUTE FUNCTION validate_failure_attribution();

        CREATE FUNCTION validate_discrimination_evidence() RETURNS trigger AS $$
        BEGIN
            PERFORM 1 FROM trials WHERE trial_id = NEW.trial_id FOR SHARE;
            IF NOT EXISTS (
                SELECT 1 FROM discrimination_results AS result
                JOIN discrimination_runs AS run ON run.run_id = result.run_id
                JOIN diagnostic_model_set_members AS member
                  ON member.member_id = NEW.member_id
                 AND member.model_set_id = run.model_set_id
                JOIN trials AS trial ON trial.trial_id = NEW.trial_id
                 AND trial.task_digest = run.digest
                 AND trial.model_id = member.model_id
                WHERE result.result_id = NEW.result_id
            ) THEN
                RAISE EXCEPTION 'discrimination evidence is outside task/model set'
                    USING ERRCODE = 'foreign_key_violation';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        CREATE TRIGGER trg_discrimination_evidence_exact_trial
            BEFORE INSERT OR UPDATE ON discrimination_evidence
            FOR EACH ROW EXECUTE FUNCTION validate_discrimination_evidence();

        CREATE FUNCTION validate_calibration_evidence() RETURNS trigger AS $$
        BEGIN
            PERFORM 1 FROM trials WHERE trial_id = NEW.trial_id FOR SHARE;
            PERFORM 1 FROM gt_grades WHERE grade_id = NEW.gt_grade_id FOR SHARE;
            IF NEW.task_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM tasks
                WHERE task_id = NEW.task_id AND digest = NEW.task_digest
            ) THEN
                RAISE EXCEPTION 'calibration evidence task identity mismatch'
                    USING ERRCODE = 'foreign_key_violation';
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM trials AS trial
                JOIN gt_grades AS grade
                  ON grade.grade_id = NEW.gt_grade_id
                 AND grade.trial_id = NEW.trial_id
                 AND grade.criterion_id = NEW.criterion_id
                 AND grade.score = NEW.gt_score
                WHERE trial.trial_id = NEW.trial_id
                  AND (NEW.task_id IS NULL OR trial.task_id = NEW.task_id)
                  AND (NEW.task_digest IS NULL
                       OR trial.task_digest = NEW.task_digest)
            ) THEN
                RAISE EXCEPTION 'calibration evidence identity mismatch'
                    USING ERRCODE = 'foreign_key_violation';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        CREATE TRIGGER trg_calibration_points_exact_evidence
            BEFORE INSERT OR UPDATE OF trial_id, gt_grade_id, criterion_id,
                gt_score, task_id, task_digest ON calibration_points
            FOR EACH ROW EXECUTE FUNCTION validate_calibration_evidence();

        CREATE FUNCTION validate_calibration_summary() RETURNS trigger AS $$
        BEGIN
            IF NEW.task_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM tasks
                WHERE task_id = NEW.task_id AND digest = NEW.task_digest
            ) THEN
                RAISE EXCEPTION 'calibration summary task identity mismatch'
                    USING ERRCODE = 'foreign_key_violation';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        CREATE TRIGGER trg_calibration_summaries_exact_task
            BEFORE INSERT OR UPDATE OF task_id, task_digest ON calibration_summaries
            FOR EACH ROW EXECUTE FUNCTION validate_calibration_summary();

        CREATE FUNCTION discrimination_evidence_complete() RETURNS trigger AS $$
        DECLARE target uuid;
        DECLARE measurement measurement_status;
        DECLARE expected integer;
        DECLARE actual integer;
        BEGIN
            target := COALESCE(NEW.result_id, OLD.result_id);
            SELECT status, n_evidence INTO measurement, expected
                FROM discrimination_results
                WHERE result_id = target;
            IF measurement IS NULL THEN RETURN NULL; END IF;
            SELECT count(*) INTO actual FROM discrimination_evidence
                WHERE result_id = target;
            IF actual <> expected THEN
                RAISE EXCEPTION
                    'discrimination evidence count % does not match expected %',
                    actual, expected
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NULL;
        END;
        $$ LANGUAGE plpgsql;
        CREATE CONSTRAINT TRIGGER trg_discrimination_results_evidence
            AFTER INSERT OR UPDATE ON discrimination_results
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
            EXECUTE FUNCTION discrimination_evidence_complete();
        CREATE CONSTRAINT TRIGGER trg_discrimination_evidence_count
            AFTER INSERT OR UPDATE OR DELETE ON discrimination_evidence
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
            EXECUTE FUNCTION discrimination_evidence_complete();

        CREATE FUNCTION gate_history_complete() RETURNS trigger AS $$
        DECLARE target_history uuid;
        DECLARE target_rung uuid;
        DECLARE expected integer;
        DECLARE actual integer;
        DECLARE stored gate_outcome;
        DECLARE derived gate_outcome;
        DECLARE parent_error gate_error;
        DECLARE canary boolean;
        DECLARE schema_ok boolean;
        DECLARE quality_ok boolean;
        DECLARE nop_reward float8;
        DECLARE oracle_reward float8;
        DECLARE nop_exceptions integer;
        DECLARE oracle_exceptions integer;
        DECLARE rung_error_count integer;
        BEGIN
            IF TG_TABLE_NAME = 'gate_history' THEN
                target_history := NEW.history_id;
            ELSIF TG_TABLE_NAME = 'gate_history_rungs' THEN
                target_history := NEW.history_id;
                target_rung := NEW.history_rung_id;
            ELSE
                target_rung := NEW.history_rung_id;
                SELECT history_id INTO target_history FROM gate_history_rungs
                    WHERE history_rung_id = target_rung;
            END IF;

            SELECT n_rungs, outcome, gate_error, canary_present, schema_valid,
                   quality_check_passed
                INTO expected, stored, parent_error, canary, schema_ok, quality_ok
                FROM gate_history WHERE history_id = target_history;
            IF expected IS NULL THEN RETURN NULL; END IF;
            SELECT count(*) INTO actual FROM gate_history_rungs
                WHERE history_id = target_history;
            IF actual <> expected THEN
                RAISE EXCEPTION 'gate rung count % does not match expected %',
                    actual, expected USING ERRCODE = 'check_violation';
            END IF;

            IF target_rung IS NOT NULL THEN
                SELECT n_trials INTO expected FROM gate_history_rungs
                    WHERE history_rung_id = target_rung;
                SELECT count(*) INTO actual FROM gate_history_trials
                    WHERE history_rung_id = target_rung;
                IF actual <> expected THEN
                    RAISE EXCEPTION 'gate trial count % does not match expected %',
                        actual, expected USING ERRCODE = 'check_violation';
                END IF;
            END IF;

            SELECT reward, exceptions INTO nop_reward, nop_exceptions
                FROM gate_history_rungs
                WHERE history_id = target_history AND rung = 'nop';
            SELECT reward, exceptions INTO oracle_reward, oracle_exceptions
                FROM gate_history_rungs
                WHERE history_id = target_history AND rung = 'oracle';
            SELECT count(*) INTO rung_error_count FROM gate_history_rungs
                WHERE history_id = target_history AND gate_error IS NOT NULL;
            IF rung_error_count > 0 AND parent_error IS NULL THEN
                RAISE EXCEPTION 'rung gate error requires parent gate error'
                    USING ERRCODE = 'check_violation';
            END IF;
            IF parent_error IS NOT NULL
               OR COALESCE(nop_exceptions, 0) <> 0
               OR COALESCE(oracle_exceptions, 0) <> 0 THEN
                derived := 'void';
            ELSIF nop_reward IS DISTINCT FROM 0.0 THEN
                derived := 'nop_positive';
            ELSIF oracle_reward IS DISTINCT FROM 1.0 THEN
                derived := 'oracle_below_one';
            ELSIF NOT (canary AND schema_ok AND quality_ok) THEN
                derived := 'checks_failed';
            ELSE
                derived := 'passing';
            END IF;
            IF stored <> derived THEN
                RAISE EXCEPTION 'stored gate outcome % contradicts evidence %',
                    stored, derived USING ERRCODE = 'check_violation';
            END IF;
            RETURN NULL;
        END;
        $$ LANGUAGE plpgsql;
        CREATE CONSTRAINT TRIGGER trg_gate_history_complete
            AFTER INSERT ON gate_history DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION gate_history_complete();
        CREATE CONSTRAINT TRIGGER trg_gate_rungs_complete
            AFTER INSERT ON gate_history_rungs DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION gate_history_complete();
        CREATE CONSTRAINT TRIGGER trg_gate_trials_complete
            AFTER INSERT ON gate_history_trials DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION gate_history_complete();
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER IF EXISTS trg_models_preserve_diagnostic_identity_deferred "
        "ON models"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_trials_preserve_diagnostic_identity_deferred "
        "ON trials"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS "
        "trg_gt_grades_preserve_calibration_identity_deferred ON gt_grades"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS "
        "trg_validity_gate_runs_preserve_history_identity_deferred "
        "ON validity_gate_runs"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_models_preserve_diagnostic_identity ON models"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_trials_preserve_diagnostic_identity ON trials"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_gt_grades_preserve_calibration_identity "
        "ON gt_grades"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_calibration_points_exact_evidence "
        "ON calibration_points"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_calibration_summaries_exact_task "
        "ON calibration_summaries"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_validity_gate_runs_preserve_history_identity "
        "ON validity_gate_runs"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_calibration_points_preserve_version_identity "
        "ON calibration_points"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_calibration_summaries_preserve_version_identity "
        "ON calibration_summaries"
    )

    for table in (
        "gate_history_trials",
        "gate_history_rungs",
        "gate_history",
        "discrimination_evidence",
        "discrimination_results",
        "discrimination_runs",
        "failure_attributions",
        "failure_attribution_runs",
        "hint_curve_summaries",
        "hint_curve_point_evidence",
        "hint_curve_points",
        "hint_curve_runs",
        "diagnostic_model_set_members",
        "diagnostic_model_sets",
    ):
        op.drop_table(table)

    for name, table in (
        ("mean_bias_finite", "calibration_summaries"),
        ("mean_absolute_error_finite", "calibration_summaries"),
        ("agreement_rate_finite", "calibration_summaries"),
        ("gt_score_finite", "calibration_points"),
        ("judge_score_finite", "calibration_points"),
    ):
        op.drop_constraint(op.f(f"ck_{table}_{name}"), table, type_="check")

    for table, column, referent, ondelete in (
        ("calibration_points", "trial_id", "trials", "CASCADE"),
        ("calibration_points", "gt_grade_id", "gt_grades", "CASCADE"),
        ("calibration_points", "task_id", "tasks", "SET NULL"),
        ("calibration_summaries", "task_id", "tasks", "CASCADE"),
    ):
        op.drop_constraint(op.f(f"fk_{table}_{column}"), table, type_="foreignkey")
        referent_column = {
            "trial_id": "trial_id",
            "gt_grade_id": "grade_id",
            "task_id": "task_id",
        }[column]
        op.create_foreign_key(
            op.f(f"fk_{table}_{column}"),
            table,
            referent,
            [column],
            [referent_column],
            ondelete=ondelete,
        )

    for table in ("calibration_points", "calibration_summaries"):
        op.drop_constraint(
            op.f(f"ck_{table}_task_identity_shape"), table, type_="check"
        )
        op.drop_constraint(op.f(f"ck_{table}_task_digest_format"), table, type_="check")
        op.drop_constraint(op.f(f"fk_{table}_task_digest"), table, type_="foreignkey")
        op.drop_index(f"ix_{table}_task_digest", table_name=table)
        op.drop_column(table, "task_digest")

    for function in (
        "gate_history_complete",
        "discrimination_evidence_complete",
        "validate_discrimination_evidence",
        "validate_calibration_evidence",
        "validate_calibration_summary",
        "validate_failure_attribution",
        "validate_gate_history_trial",
        "validate_gate_history_rung",
        "validate_hint_curve_evidence",
        "validate_hint_curve_summary",
        "validate_hint_curve_point",
        "diagnostics_task_digest_match",
        "hint_curve_point_evidence_complete",
        "preserve_diagnostic_identity",
        "preserve_gate_run_identity",
        "preserve_calibration_version_identity",
        "diagnostic_run_children_complete",
        "diagnostic_model_set_complete",
        "lock_diagnostic_model_set",
        "diagnostics_append_only",
    ):
        op.execute(f"DROP FUNCTION IF EXISTS {function}()")

    for name in (
        "gate_outcome",
        "measurement_status",
        "failure_attribution_bucket",
        "hint_curve_shape",
        "hint_rung",
    ):
        postgresql.ENUM(name=name).drop(op.get_bind(), checkfirst=False)
