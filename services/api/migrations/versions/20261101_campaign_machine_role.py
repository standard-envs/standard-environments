"""Publish each campaign cell's frozen machine-measure role."""

import sqlalchemy as sa
from alembic import op

revision = "e8b6c72a419f"
down_revision = "f2c9a81d760e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Preserve raw rewards and backfill technical roles from exact captured outputs."""
    op.add_column(
        "campaign_tasks",
        sa.Column(
            "machine_result_role",
            sa.Text(),
            server_default="task_score",
            nullable=False,
        ),
    )
    op.create_check_constraint(
        "machine_result_role",
        "campaign_tasks",
        "machine_result_role IN ('task_score', 'execution_integrity')",
    )
    op.execute(
        sa.text("""
        UPDATE campaign_tasks AS cell
        SET machine_result_role = 'execution_integrity'
        WHERE cell.state = 'finished' AND EXISTS (
            SELECT 1
            FROM run_group_attempt_executions AS execution
            JOIN trials AS root ON root.job_id = execution.job_id
            JOIN trial_outcomes AS outcome ON outcome.root_trial_id = root.trial_id
            JOIN trials AS output ON output.trial_id = outcome.trial_id
            JOIN run_group_tasks AS member
              ON member.group_id = cell.group_id
             AND member.task_id = COALESCE(root.task_id, output.task_id)
            LEFT JOIN run_group_task_revisions AS revision
              ON revision.group_id = member.group_id
             AND revision.task_id = member.task_id
            WHERE execution.group_id = cell.group_id
              AND execution.task_id = cell.task_id
              AND outcome.authoritative
              AND outcome.eligible
              AND outcome.score_reward IS NOT NULL
              AND member.machine_result_role = 'execution_integrity'
              AND COALESCE(member.review_snapshot ->> 'executed_task_digest',
                           revision.revision_digest, member.task_digest)
                  = COALESCE(root.task_digest, output.task_digest)
              AND NOT EXISTS (
                  SELECT 1 FROM run_group_attempt_executions AS replacement
                  WHERE replacement.group_id = execution.group_id
                    AND replacement.task_id = execution.task_id
                    AND replacement.replaces_trial_id = root.trial_id
              )
        )
    """)
    )


def downgrade() -> None:
    """Remove the role projection while preserving original trial evidence."""
    op.drop_constraint("machine_result_role", "campaign_tasks", type_="check")
    op.drop_column("campaign_tasks", "machine_result_role")
