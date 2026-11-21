"""Fail Skill2Env conversions still pending or running, since no worker claims the kind.
Revision ID: 0fe4b2a49b67."""

import sqlalchemy as sa
from alembic import op

revision = "0fe4b2a49b67"
down_revision = "f2a4b6c8d031"
branch_labels = None
depends_on = None

ERROR = "Skill2Env was removed on 2026-11-21; this conversion did not finish"
CHECK = "ck_job_submissions_skill2env_retired"


def upgrade() -> None:
    """Refuse live conversions from now on, fail those already live, print the count."""
    # A process still on old code can admit or claim one after this runs; the check
    # refuses that write. Added first, so its lock keeps new rows out until commit.
    name = op.f(CHECK)
    op.create_check_constraint(
        name,
        "job_submissions",
        "kind <> 'skill2env_generate' OR status NOT IN ('pending', 'running')",
        postgresql_not_valid=True,
    )
    bind = op.get_bind()
    # Clearing the workflow makes `_owned_session` raise `StaleRun` on an old worker's
    # terminal write, so a conversion it still holds cannot come back completed.
    jobs = bind.scalars(
        sa.text(
            "UPDATE job_submissions SET status = 'failed', "
            "failure_reason = 'kind_retired', failure_retryable = false, "
            "last_error = :error, finished_at = now(), workflow_run_id = NULL "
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
    # Release the DDL lock before scanning existing job rows.
    with op.get_context().autocommit_block():
        op.execute(f"ALTER TABLE job_submissions VALIDATE CONSTRAINT {name}")


def downgrade() -> None:
    """Drop only the check: a failed conversion stays failed, as nothing reruns it."""
    op.drop_constraint(op.f(CHECK), "job_submissions", type_="check")
