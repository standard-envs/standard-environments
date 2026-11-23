"""Clear the agent failure text a replacement stored for a source another user ran.
Revision ID: 5d2c8e1a7b94. Revises: 4b8e2c1d9a70."""

from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

import sqlalchemy as sa
from alembic import op

from ge_core.harbor.attempt_outcome import GRADED_AGENT_ERROR_TYPES

revision: str = "5d2c8e1a7b94"
down_revision: str | None = "4b8e2c1d9a70"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Trials per UPDATE (2026-11-12: one bulk `trials` update held its row locks until the
#: job's 60-minute timeout, okf/runbooks/approved-database-migrations.md).
# Review finding shown invalid: CLAUDE.md Code rule 12 puts the dated incident that
# needs a cap beside its constant, and this is a cap on trials per UPDATE.
BATCH = 500

#: The exception types whose reward Harbor counts: the graded repair reads each back
#: from a stored message, so a replacement keeps that type name and none of its text.
# Review finding shown invalid: this runs once, at this deploy, and the repair reads the
# same registry, so a later policy change moves what each keeps together.
GRADED = sorted(GRADED_AGENT_ERROR_TYPES)

#: The next `BATCH` replacement trials after `:after` that store agent failure text, and
#: who submitted the agent run each grades: its retry chain's root, else its source job.
_ORIGINS = """
WITH RECURSIVE batch AS (
    SELECT t.trial_id
    FROM trials t
    JOIN job_submissions j ON j.job_id = t.job_id
    WHERE t.trial_id > :after
      AND (j.retry_of_trial_id IS NOT NULL OR j.source_agent_job_id IS NOT NULL)
      AND t.harbor_payload #>> '{_ge_attempt_failure,phase}' = 'agent'
      AND t.harbor_payload #>> '{_ge_attempt_failure,code}'
          IS DISTINCT FROM 'source_agent_outcome_unknown'
      AND jsonb_typeof(t.harbor_payload #> '{_ge_attempt_failure,message}') = 'string'
    ORDER BY t.trial_id
    LIMIT :size
), chain AS (
    SELECT b.trial_id AS start_id, t.trial_id AS cur_id, t.submitted_by AS owner,
           j.retry_of_trial_id AS parent, j.source_agent_job_id AS source_job,
           ARRAY[t.trial_id] AS seen
    FROM batch b
    JOIN trials t ON t.trial_id = b.trial_id
    JOIN job_submissions j ON j.job_id = t.job_id
    UNION ALL
    SELECT c.start_id, p.trial_id, p.submitted_by,
           pj.retry_of_trial_id, pj.source_agent_job_id, c.seen || p.trial_id
    FROM chain c
    JOIN trials p ON p.trial_id = c.parent
    JOIN job_submissions pj ON pj.job_id = p.job_id
    WHERE NOT (c.parent = c.cur_id AND c.source_job IS NOT NULL)
      AND NOT p.trial_id = ANY(c.seen)
), origin AS (
    SELECT DISTINCT ON (r.start_id) r.start_id,
           CASE
               WHEN r.parent IS NOT NULL AND r.parent = ANY(r.seen)
                    AND NOT (r.parent = r.cur_id AND r.source_job IS NOT NULL) THEN NULL
               WHEN r.source_job IS NOT NULL THEN
                   (SELECT s.submitted_by FROM job_submissions s
                    WHERE s.job_id = r.source_job)
               ELSE r.owner
           END AS submitter
    FROM chain r
    ORDER BY r.start_id, cardinality(r.seen) DESC
)
"""

#: One batch: cut the text from each trial whose submitter did not submit its agent run
#: (or has none), keeping a counted exception's type, and report its last key and count.
_CLEAR = (
    _ORIGINS
    + """, changed AS (
    UPDATE trials t
    SET harbor_payload = CASE
        WHEN split_part(t.harbor_payload #>> '{_ge_attempt_failure,message}', ':', 1)
             = ANY(CAST(:graded AS text[]))
        THEN jsonb_set(
            t.harbor_payload, '{_ge_attempt_failure,message}',
            to_jsonb(split_part(
                t.harbor_payload #>> '{_ge_attempt_failure,message}', ':', 1))
        )
        ELSE t.harbor_payload #- '{_ge_attempt_failure,message}'
    END
    FROM origin o
    WHERE t.trial_id = o.start_id
      AND NOT COALESCE(t.submitted_by = o.submitter, false)
    RETURNING t.trial_id
)
SELECT (SELECT trial_id FROM batch ORDER BY trial_id DESC LIMIT 1) AS last_id,
       (SELECT count(*) FROM changed) AS changed
"""
)

#: The rows `upgrade` changes, read-only and over every batch at once.
MATCHED_COUNT = (
    _ORIGINS.replace("LIMIT :size", "")
    + """
SELECT count(*) FROM trials t JOIN origin o ON o.start_id = t.trial_id
WHERE NOT COALESCE(t.submitted_by = o.submitter, false)
"""
)


def upgrade() -> None:
    """Clear the text key batch by batch, each a single statement of its own: the
    update takes no lock beyond its rows' and holds none across batches."""
    bind = op.get_bind()
    after = UUID(int=0)
    with op.get_context().autocommit_block():
        while True:
            last = bind.execute(
                sa.text(_CLEAR), {"after": after, "size": BATCH, "graded": GRADED}
            ).one()[0]
            if last is None:
                return
            after = last


def downgrade() -> None:
    """Nothing to restore: the text it removed belonged to another submitter."""
