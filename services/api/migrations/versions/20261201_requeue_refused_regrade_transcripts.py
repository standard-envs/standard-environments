"""Requeue refused-regrade transcripts saved as absent before the agent-tree fallback."""

from alembic import op

revision = "e3b9c7a1d5f2"
down_revision = "7c3e9a1f5b20"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Queue each regraded trial whose transcript was saved unavailable (STA-170)."""
    op.execute("""
INSERT INTO display_projection_jobs(trial_id)
 SELECT t.trial_id
  FROM trials t
  JOIN job_submissions j ON j.job_id = t.job_id
  JOIN trial_display_projections p
   ON p.trial_id = t.trial_id AND p.artifact_path = 'agent/trajectory.json'
  WHERE j.purged_at IS NULL
   AND p.state = 'unavailable'
   AND t.harbor_payload #>> '{config,source_trial,path}' IS NOT NULL
   AND EXISTS (
    SELECT 1 FROM job_provider_phases ph
     WHERE ph.job_id = t.job_id AND ph.phase = 'agent'
      AND ph.output_digest IS NOT NULL)
ON CONFLICT (trial_id) WHERE trial_id IS NOT NULL DO UPDATE SET
 available_at=CASE WHEN display_projection_jobs.lease_id IS NULL
  THEN now() ELSE display_projection_jobs.available_at END,
 attempts=CASE WHEN display_projection_jobs.lease_id IS NULL
  THEN 0 ELSE display_projection_jobs.attempts END,
 error=CASE WHEN display_projection_jobs.lease_id IS NULL
  THEN NULL ELSE display_projection_jobs.error END,
 generation=display_projection_jobs.generation+1
""")


def downgrade() -> None:
    """Nothing to undo: a queued preparation only rebuilds a transcript."""
