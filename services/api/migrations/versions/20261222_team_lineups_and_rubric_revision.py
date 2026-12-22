"""Add team lineup, seat credential, member evidence, and rubric revision schema."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "a7c4e91f2b38"
down_revision: str | Sequence[str] | None = "b4d91e2a7c05"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DIGEST = r"^sha256:[a-f0-9]{64}$"

_EXISTING_CHECKS: tuple[tuple[str, str, str], ...] = (
    (
        "ck_run_group_targets_lineup_digest_format",
        "run_group_targets",
        f"lineup_digest IS NULL OR lineup_digest ~ '{_DIGEST}'",
    ),
    (
        "ck_trials_grader_task_digest_format",
        "trials",
        f"grader_task_digest IS NULL OR grader_task_digest ~ '{_DIGEST}'",
    ),
    (
        "ck_trials_grade_status_known",
        "trials",
        "grade_status IS NULL OR grade_status IN "
        "('complete', 'incomplete', 'withheld', 'errored')",
    ),
    (
        "ck_trial_grades_grader_task_digest_format",
        "trial_grades",
        f"grader_task_digest IS NULL OR grader_task_digest ~ '{_DIGEST}'",
    ),
)


def upgrade() -> None:
    """Create team persistence tables and add nullable rubric/lineup columns."""
    op.create_table(
        "run_group_team_target_seats",
        sa.Column("group_id", sa.Uuid(), primary_key=True),
        sa.Column("target_ordinal", sa.Integer(), primary_key=True),
        sa.Column("seat_name", sa.Text(), primary_key=True),
        sa.Column("role", sa.Text(), nullable=True),
        sa.Column("cli", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("reasoning", sa.Text(), nullable=True),
        sa.Column(
            "command_bound_model",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column(
            "command_bound_reasoning",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column("harness_version", sa.Text(), nullable=True),
        sa.Column("credential_id", sa.Uuid(), nullable=True),
        sa.Column("gateway", sa.Text(), nullable=True),
        sa.Column(
            "options",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "is_scripted",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column(
            "is_override",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.ForeignKeyConstraint(
            ("group_id", "target_ordinal"),
            ("run_group_targets.group_id", "run_group_targets.ordinal"),
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("target_ordinal >= 0", name="target_ordinal_nonnegative"),
        sa.CheckConstraint("length(btrim(seat_name)) > 0", name="seat_name_nonempty"),
        sa.CheckConstraint("length(btrim(cli)) > 0", name="cli_nonempty"),
        sa.CheckConstraint(
            "harness_version IS NULL OR length(harness_version) BETWEEN 1 AND 64",
            name="harness_version_bounded",
        ),
        sa.CheckConstraint(
            "gateway IS NULL OR gateway = 'litellm'", name="gateway_supported"
        ),
        sa.CheckConstraint(
            "jsonb_typeof(options) = 'object'", name="options_is_object"
        ),
        if_not_exists=True,
    )

    op.create_table(
        "job_team_lineups",
        sa.Column(
            "job_id",
            sa.Uuid(),
            sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("lineup_digest", sa.Text(), nullable=False),
        sa.Column("source_task_digest", sa.Text(), nullable=False),
        sa.Column("effective_team", JSONB(), nullable=False),
        sa.Column("n_seats", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            f"lineup_digest IS NULL OR lineup_digest ~ '{_DIGEST}'",
            name="lineup_digest_format",
        ),
        sa.CheckConstraint(
            f"source_task_digest IS NULL OR source_task_digest ~ '{_DIGEST}'",
            name="source_task_digest_format",
        ),
        sa.CheckConstraint("n_seats >= 1", name="n_seats_positive"),
        sa.CheckConstraint(
            "jsonb_typeof(effective_team) = 'object'",
            name="effective_team_is_object",
        ),
        if_not_exists=True,
    )

    op.create_table(
        "job_team_seats",
        sa.Column(
            "job_id",
            sa.Uuid(),
            sa.ForeignKey("job_team_lineups.job_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("seat_name", sa.Text(), primary_key=True),
        sa.Column("role", sa.Text(), nullable=True),
        sa.Column("cli", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("reasoning", sa.Text(), nullable=True),
        sa.Column("harness_version", sa.Text(), nullable=True),
        sa.Column("gateway", sa.Text(), nullable=True),
        sa.Column(
            "options",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "is_scripted",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column(
            "is_override",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.CheckConstraint("length(btrim(seat_name)) > 0", name="seat_name_nonempty"),
        sa.CheckConstraint("length(btrim(cli)) > 0", name="cli_nonempty"),
        sa.CheckConstraint(
            "harness_version IS NULL OR length(harness_version) BETWEEN 1 AND 64",
            name="harness_version_bounded",
        ),
        sa.CheckConstraint(
            "gateway IS NULL OR gateway = 'litellm'", name="gateway_supported"
        ),
        sa.CheckConstraint(
            "jsonb_typeof(options) = 'object'", name="options_is_object"
        ),
        if_not_exists=True,
    )

    op.create_table(
        "job_seat_credentials",
        sa.Column(
            "job_id",
            sa.Uuid(),
            sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("seat_name", sa.Text(), primary_key=True),
        sa.Column(
            "credential_id",
            sa.Uuid(),
            sa.ForeignKey("user_credentials.credential_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(
            ("job_id", "seat_name"),
            ("job_team_seats.job_id", "job_team_seats.seat_name"),
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("length(btrim(seat_name)) > 0", name="seat_name_nonempty"),
        if_not_exists=True,
    )
    op.create_index(
        "ix_job_seat_credentials_credential_id",
        "job_seat_credentials",
        ["credential_id"],
        if_not_exists=True,
    )

    op.create_table(
        "trial_team_members",
        sa.Column(
            "trial_id",
            sa.Uuid(),
            sa.ForeignKey("trials.trial_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("seat_name", sa.Text(), primary_key=True),
        sa.Column("role", sa.Text(), nullable=True),
        sa.Column("planned_cli", sa.Text(), nullable=True),
        sa.Column("planned_model", sa.Text(), nullable=True),
        sa.Column("planned_reasoning", sa.Text(), nullable=True),
        sa.Column("observed_cli", sa.Text(), nullable=True),
        sa.Column("observed_model", sa.Text(), nullable=True),
        sa.Column("observed_version", sa.Text(), nullable=True),
        sa.Column("lifecycle_status", sa.Text(), nullable=False),
        sa.Column("assigned", sa.Boolean(), nullable=True),
        sa.Column("assignment_count", sa.Integer(), nullable=True),
        sa.Column("startup_error", sa.Text(), nullable=True),
        sa.Column("trajectory_path", sa.Text(), nullable=True),
        sa.Column("n_steps", sa.Integer(), nullable=True),
        sa.Column("n_input_tokens", sa.BigInteger(), nullable=True),
        sa.Column("n_cache_tokens", sa.BigInteger(), nullable=True),
        sa.Column("n_output_tokens", sa.BigInteger(), nullable=True),
        sa.Column("cost_usd", sa.Float(), nullable=True),
        sa.Column("unpriced_requests", sa.Integer(), nullable=True),
        sa.Column("trace_digest", sa.Text(), nullable=True),
        sa.CheckConstraint(
            f"trace_digest IS NULL OR trace_digest ~ '{_DIGEST}'",
            name="trace_digest_format",
        ),
        sa.CheckConstraint("length(btrim(seat_name)) > 0", name="seat_name_nonempty"),
        sa.CheckConstraint(
            "lifecycle_status IN ('completed', 'unassigned', 'startup_failed', "
            "'errored', 'timed_out', 'unknown')",
            name="lifecycle_status_known",
        ),
        sa.CheckConstraint(
            "assignment_count IS NULL OR assignment_count >= 0",
            name="assignment_count_nonnegative",
        ),
        sa.CheckConstraint(
            "n_steps IS NULL OR n_steps >= 0", name="n_steps_nonnegative"
        ),
        sa.CheckConstraint(
            "n_input_tokens IS NULL OR n_input_tokens >= 0",
            name="n_input_tokens_nonnegative",
        ),
        sa.CheckConstraint(
            "n_cache_tokens IS NULL OR n_cache_tokens >= 0",
            name="n_cache_tokens_nonnegative",
        ),
        sa.CheckConstraint(
            "n_output_tokens IS NULL OR n_output_tokens >= 0",
            name="n_output_tokens_nonnegative",
        ),
        sa.CheckConstraint(
            "cost_usd IS NULL OR cost_usd >= 0", name="cost_usd_nonnegative"
        ),
        sa.CheckConstraint(
            "unpriced_requests IS NULL OR unpriced_requests >= 0",
            name="unpriced_requests_nonnegative",
        ),
        if_not_exists=True,
    )

    op.add_column(
        "run_group_targets",
        sa.Column("lineup_digest", sa.Text(), nullable=True),
        if_not_exists=True,
    )
    op.add_column(
        "run_group_targets",
        sa.Column("lineup_label", sa.Text(), nullable=True),
        if_not_exists=True,
    )
    op.add_column(
        "trials",
        sa.Column("grader_task_digest", sa.Text(), nullable=True),
        if_not_exists=True,
    )
    op.add_column(
        "trials",
        sa.Column("rubric_revision", sa.Text(), nullable=True),
        if_not_exists=True,
    )
    op.add_column(
        "trials",
        sa.Column("grade_status", sa.Text(), nullable=True),
        if_not_exists=True,
    )
    op.add_column(
        "trial_grades",
        sa.Column("grader_task_digest", sa.Text(), nullable=True),
        if_not_exists=True,
    )
    op.add_column(
        "trial_grades",
        sa.Column("rubric_revision", sa.Text(), nullable=True),
        if_not_exists=True,
    )

    for name, table, condition in _EXISTING_CHECKS:
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name}")
        op.create_check_constraint(
            op.f(name), table, condition, postgresql_not_valid=True
        )
    # Commit NOT VALID adds first so VALIDATE runs under SHARE UPDATE EXCLUSIVE.
    with op.get_context().autocommit_block():
        for name, table, _condition in _EXISTING_CHECKS:
            op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")


def downgrade() -> None:
    """Remove team persistence tables and nullable rubric/lineup columns."""
    op.drop_table("trial_team_members")
    op.drop_table("job_seat_credentials")
    op.drop_table("job_team_seats")
    op.drop_table("job_team_lineups")
    op.drop_table("run_group_team_target_seats")

    for name, table, _condition in reversed(_EXISTING_CHECKS):
        op.drop_constraint(op.f(name), table, type_="check")

    op.drop_column("trial_grades", "rubric_revision")
    op.drop_column("trial_grades", "grader_task_digest")
    op.drop_column("trials", "grade_status")
    op.drop_column("trials", "rubric_revision")
    op.drop_column("trials", "grader_task_digest")
    op.drop_column("run_group_targets", "lineup_label")
    op.drop_column("run_group_targets", "lineup_digest")
