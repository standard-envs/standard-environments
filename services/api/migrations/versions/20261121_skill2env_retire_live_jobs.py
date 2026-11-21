"""Fail Skill2Env conversions still pending or running, since no worker claims the kind.
Revision ID: 0fe4b2a49b67."""

import sqlalchemy as sa
from alembic import op

revision = "0fe4b2a49b67"
down_revision = "f2a4b6c8d031"
branch_labels = None
depends_on = None

ERROR = "Skill2Env was removed on 2026-11-21; this conversion did not finish"


def upgrade() -> None:
    """End each live conversion and its generation as failed, and print how many."""
    bind = op.get_bind()
    jobs = bind.scalars(
        sa.text(
            "UPDATE job_submissions SET status = 'failed', "
            "failure_reason = 'kind_retired', failure_retryable = false, "
            "last_error = :error, finished_at = now() "
            "WHERE kind = 'skill2env_generate' AND status IN ('pending', 'running') "
            "RETURNING job_id"
        ),
        {"error": ERROR},
    ).all()
    if jobs:
        bind.execute(
            sa.text(
                "UPDATE skill2env_generations SET stage = 'failed', error = :error, "
                "completed_at = now(), updated_at = now() WHERE job_id = ANY(:jobs)"
            ),
            {"error": ERROR, "jobs": list(jobs)},
        )
    print(f"failed {len(jobs)} pending or running Skill2Env conversions", flush=True)


def downgrade() -> None:
    """No-op: a failed conversion stays failed, since no worker would run it again."""
