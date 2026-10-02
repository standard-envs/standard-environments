"""Retain each job's shared Temporal runner preparation run."""

import sqlalchemy as sa
from alembic import op

revision = "c81a9e20f601"
down_revision = "2a7c4e1f9b3d"
branch_labels = None
depends_on = None

_WAIT_REASONS = (
    "image_publish",
    "sandbox_preflight",
    "capacity",
    "studio_lane",
    "group_concurrency",
    "not_before",
)


def _replace_wait_reason_constraint(*reasons: str) -> None:
    """Release the DDL lock before scanning existing job rows."""
    name = op.f("ck_job_submissions_wait_reason_known")
    op.drop_constraint(name, "job_submissions", type_="check")
    allowed = ", ".join(repr(reason) for reason in reasons)
    op.create_check_constraint(
        name,
        "job_submissions",
        f"wait_reason IS NULL OR wait_reason IN ({allowed})",
        postgresql_not_valid=True,
    )
    with op.get_context().autocommit_block():
        op.execute(f"ALTER TABLE job_submissions VALIDATE CONSTRAINT {name}")


def upgrade() -> None:
    """Allow a preparation hold and preserve its exact Temporal run."""
    for name in ("workflow_id", "run_id", "digest", "error"):
        op.add_column("job_submissions", sa.Column("runner_image_" + name, sa.Text))
    op.add_column(
        "job_submissions",
        sa.Column("runner_image_started_at", sa.DateTime(timezone=True)),
    )
    _replace_wait_reason_constraint(*_WAIT_REASONS, "runner_image")


def downgrade() -> None:
    """Do not remove a hold while unfinished jobs still depend on it."""
    connection = op.get_bind()
    connection.execute(
        sa.text(
            "UPDATE job_submissions SET wait_reason = NULL "
            "WHERE wait_reason = 'runner_image' "
            "AND (status NOT IN ('pending', 'running') OR terminal_status IS NOT NULL)"
        )
    )
    if connection.scalar(
        sa.text(
            "SELECT count(*) FROM job_submissions WHERE wait_reason = 'runner_image'"
        )
    ):
        raise RuntimeError("drain runner image preparation holds before downgrade")
    _replace_wait_reason_constraint(*_WAIT_REASONS)
    for name in ("workflow_id", "run_id", "digest", "error", "started_at"):
        op.drop_column("job_submissions", "runner_image_" + name)
