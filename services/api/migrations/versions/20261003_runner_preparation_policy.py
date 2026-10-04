"""Select one leased runner preparation identity per deployment and environment."""

import sqlalchemy as sa
from alembic import op

revision = "b95e8a0c7d21"
down_revision = "c81a9e20f601"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Persist selected references independently of Temporal build IDs."""
    op.create_table(
        "runner_preparation_policies",
        sa.Column("deployment", sa.Text, primary_key=True),
        sa.Column("environment", sa.Text, primary_key=True),
        sa.Column("preparation_identity", sa.Text, nullable=False),
        sa.Column("request_workflow_id", sa.Text, nullable=False),
        sa.Column("configured_reference", sa.Text, nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )


def downgrade() -> None:
    """Refuse to drop selected policy while unfinished image-lane jobs depend on it."""
    if op.get_bind().scalar(
        sa.text(
            "SELECT count(*) FROM job_submissions WHERE (wait_reason = 'runner_image' "
            "OR runner_image_workflow_id LIKE '%/reference/%' OR environment IN "
            "(SELECT environment FROM runner_preparation_policies "
            "WHERE deployment = job_submissions.deployment)) "
            "AND status IN ('pending', 'running') AND terminal_status IS NULL"
        )
    ):
        raise RuntimeError("drain runner preparation policy jobs before downgrade")
    op.drop_table("runner_preparation_policies")
