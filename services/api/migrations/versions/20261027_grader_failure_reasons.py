"""Grader failures stored as `grader_transport` take the reason and text of the
exception Harbor recorded, as the worker now writes them.

Revision ID: 98edd63ee752
Revises: 3c9e1a7d5b20
"""

import sqlalchemy as sa
from alembic import op

revision = "98edd63ee752"
down_revision = "3c9e1a7d5b20"
branch_labels = None
depends_on = None

#: `ge_core.retry_policy`'s grading exceptions on 2026-10-27, frozen with this revision.
_VERIFIER_EXCEPTIONS = (
    "VerifierTimeoutError",
    "VerifierTransportError",
    "ApiUsageLimitError",
    "TaskImageBuildSetupError",
    "AddTestsDirError",
    "DownloadVerifierDirError",
    "RewardFileEmptyError",
    "RewardFileNotFoundError",
    "VerifierOutputParseError",
)


def upgrade() -> None:
    """Relabel each such job from its first trial's exception (`_grading_failure`), its
    text cut as `bounded_message` cuts it: 166 characters of head, 331 of tail."""
    op.get_bind().execute(
        sa.text(
            """
            WITH first_exception AS (
                SELECT DISTINCT ON (t.job_id) t.job_id, t.exception_type,
                    btrim(regexp_replace(coalesce(
                        t.harbor_payload->'exception_info'->>'exception_message', ''
                    ), '\\s+', ' ', 'g')) AS message
                FROM trials t
                JOIN job_submissions j ON j.job_id = t.job_id
                WHERE j.failure_reason = 'grader_transport'
                  AND j.failure_stage = 'grader'
                  -- Review: none of these jobs had an AgentTimeoutError trial on
                  -- 2026-10-27 and a timeout-zero trial stores no exception_type, so
                  -- no job the graded-timeout backfill could flip gains a last_error.
                  AND t.exception_type IS NOT NULL
                ORDER BY t.job_id, t.started_at, t.trial_id
            ), detail AS (
                SELECT job_id, exception_type,
                    CASE WHEN message = '' THEN exception_type
                         ELSE exception_type || ': ' || message END AS text
                FROM first_exception
            )
            UPDATE job_submissions j SET
                failure_reason = CASE
                    WHEN d.exception_type = 'RegradeError'
                        THEN 'source_evidence_invalid'
                    WHEN d.exception_type = ANY(:verifier) THEN 'verifier_not_scored'
                    ELSE 'grader_exception' END,
                last_error = coalesce(j.last_error, CASE
                    WHEN length(d.text) <= 500 THEN d.text
                    ELSE left(d.text, 166) || ' … ' || right(d.text, 331) END)
            FROM detail d
            WHERE j.job_id = d.job_id
            """
        ),
        {"verifier": list(_VERIFIER_EXCEPTIONS)},
    )


def downgrade() -> None:
    """Keep the relabelled reasons: `grader_transport` named a connection failure none
    of these jobs had, and the earlier code reads every reason written here."""
