"""Restore the failure text a retry of its owner's failed run lost below another user's.
Revision ID: 9e4b7a1c3d62. Revises: ab03d24e8f51."""

from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

import sqlalchemy as sa
from alembic import op

from ge_core.harbor.attempt_outcome import GRADED_AGENT_ERROR_TYPES

revision: str = "9e4b7a1c3d62"
down_revision: str | None = "ab03d24e8f51"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Trials per UPDATE, as the migration this follows (2026-11-12: one bulk `trials`
#: update held its row locks until the job's 60-minute timeout).
BATCH = 500

#: The exception types whose reward Harbor counts, which a cut copy keeps by name.
GRADED = sorted(GRADED_AGENT_ERROR_TYPES)

#: One batch: restore the root run's text to each retry of it whose submitter also
#: submitted that run and whose stored copy is cut; report its last key and count.
_RESTORE = """
WITH RECURSIVE batch AS (
    SELECT t.trial_id
    FROM trials t
    JOIN job_submissions j ON j.job_id = t.job_id
    WHERE t.trial_id > :after
      AND j.retry_of_trial_id IS NOT NULL
      AND t.harbor_payload #>> '{_ge_attempt_failure,phase}' = 'agent'
      AND t.harbor_payload #>> '{_ge_attempt_failure,code}'
          IS DISTINCT FROM 'source_agent_outcome_unknown'
      AND (t.harbor_payload #>> '{_ge_attempt_failure,message}' IS NULL
           OR t.harbor_payload #>> '{_ge_attempt_failure,message}'
              = ANY(CAST(:graded AS text[])))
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
), root AS (
    SELECT DISTINCT ON (r.start_id) r.start_id, r.cur_id AS root_id,
           r.owner AS submitter, r.seen AS path
    FROM chain r
    -- Review finding shown invalid: no production row is a cut retry below a
    -- source-only root, whether the root stored its own text or its text sits on its
    -- source job's agent trial (counts 0 and 0, 2026-11-23); new ones take the
    -- runtime path.
    WHERE r.parent IS NULL AND r.source_job IS NULL
    ORDER BY r.start_id, cardinality(r.seen) DESC
), changed AS (
    UPDATE trials t
    SET harbor_payload = jsonb_set(
        t.harbor_payload, '{_ge_attempt_failure,message}',
        rt.harbor_payload #> '{_ge_attempt_failure,message}'
    )
    FROM root o
    JOIN trials rt ON rt.trial_id = o.root_id
    -- The root text as `inherited_by` cuts it: a counted type name, else none.
    CROSS JOIN LATERAL (
        SELECT CASE WHEN split_part(
                       rt.harbor_payload #>> '{_ge_attempt_failure,message}', ':', 1)
                       = ANY(CAST(:graded AS text[]))
                   THEN split_part(
                       rt.harbor_payload #>> '{_ge_attempt_failure,message}', ':', 1)
               END AS cut
    ) k
    WHERE t.trial_id = o.start_id
      AND o.root_id <> o.start_id
      AND t.submitted_by = o.submitter
      AND rt.harbor_payload #>> '{_ge_attempt_failure,phase}' = 'agent'
      -- Review finding shown invalid: both writers store `projection()`, whose code is
      -- never empty and whose flag is a bool, so these raw reads equal the runtime's.
      AND rt.harbor_payload #>> '{_ge_attempt_failure,code}'
          = t.harbor_payload #>> '{_ge_attempt_failure,code}'
      -- `uncut` compares the whole failure: the batch and root hold the agent phase,
      -- and a missing flag reads as false, as `recorded_agent_failure` does.
      AND coalesce(rt.harbor_payload #>> '{_ge_attempt_failure,retryable}', 'false')
          = coalesce(t.harbor_payload #>> '{_ge_attempt_failure,retryable}', 'false')
      AND jsonb_typeof(rt.harbor_payload #> '{_ge_attempt_failure,message}') = 'string'
      -- Review finding shown invalid: an own failure whose text is exactly that cut is
      -- stored as a cut copy is, so no row tells them apart; it has no text to lose,
      -- and its submitter reads the failure their own run began with.
      AND t.harbor_payload #>> '{_ge_attempt_failure,message}'
          IS NOT DISTINCT FROM k.cut
      -- A trial between them that failed in the agent on a text of its own makes the
      -- copy its, as `uncut` reads it (a verifier failure does not count).
      AND NOT EXISTS (
          SELECT 1 FROM trials m
          WHERE m.trial_id = ANY(o.path) AND m.trial_id NOT IN (o.start_id, o.root_id)
            AND m.harbor_payload #>> '{_ge_attempt_failure,phase}' = 'agent'
            AND m.harbor_payload #>> '{_ge_attempt_failure,message}' IS NOT NULL
            AND m.harbor_payload #>> '{_ge_attempt_failure,message}'
                <> rt.harbor_payload #>> '{_ge_attempt_failure,message}'
            AND m.harbor_payload #>> '{_ge_attempt_failure,message}'
                IS DISTINCT FROM k.cut
      )
    RETURNING t.trial_id
)
SELECT (SELECT trial_id FROM batch ORDER BY trial_id DESC LIMIT 1) AS last_id,
       (SELECT count(*) FROM changed) AS changed
"""


def upgrade() -> None:
    """Restore the text batch by batch, each a single statement of its own: the update
    takes no lock beyond its rows' and holds none across batches."""
    bind = op.get_bind()
    after = UUID(int=0)
    with op.get_context().autocommit_block():
        while True:
            last = bind.execute(
                sa.text(_RESTORE), {"after": after, "size": BATCH, "graded": GRADED}
            ).one()[0]
            if last is None:
                return
            after = last


def downgrade() -> None:
    """Nothing to undo: the text restored belongs to the submitter who reads it."""
