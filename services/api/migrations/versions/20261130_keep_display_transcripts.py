"""Keep saved trial transcripts across credential changes and non-purge updates."""

from alembic import op

revision = "b7d4e2a9c1f0"
down_revision = "5d81c3f9a2b7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Drop credential-scrub invalidation triggers and preserve ready transcripts."""
    op.execute("DROP TRIGGER IF EXISTS display_scrub_gateway ON job_gateway_routes")
    op.execute("DROP TRIGGER IF EXISTS display_scrub_binding ON job_credentials")
    op.execute("DROP TRIGGER IF EXISTS display_scrub_credential ON user_credentials")
    op.execute(
        "DROP TRIGGER IF EXISTS display_scrub_association "
        "ON job_log_redaction_credentials"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS display_scrub_context ON job_log_redaction_contexts"
    )
    op.execute("DROP FUNCTION IF EXISTS invalidate_display_scrub()")
    op.execute("DROP FUNCTION IF EXISTS invalidate_display_job(uuid)")
    op.execute("DROP TRIGGER IF EXISTS job_display_enqueue ON job_submissions")
    op.execute("DROP TRIGGER IF EXISTS trial_display_enqueue ON trials")
    op.execute("""
CREATE OR REPLACE FUNCTION enqueue_display_projection() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
 IF TG_TABLE_NAME = 'tasks' THEN
  IF TG_OP = 'UPDATE' AND (OLD.digest IS DISTINCT FROM NEW.digest
   OR OLD.archive_digest IS DISTINCT FROM NEW.archive_digest) THEN
   DELETE FROM task_display_projections WHERE task_id=NEW.task_id;
  END IF;
  IF NEW.archive_digest IS NOT NULL THEN
   INSERT INTO display_projection_jobs(task_id) VALUES (NEW.task_id)
   ON CONFLICT (task_id) WHERE task_id IS NOT NULL DO UPDATE SET
    available_at=CASE WHEN display_projection_jobs.lease_id IS NULL
     THEN now() ELSE display_projection_jobs.available_at END,
    attempts=CASE WHEN display_projection_jobs.lease_id IS NULL
     THEN 0 ELSE display_projection_jobs.attempts END,
    generation=display_projection_jobs.generation+1;
  END IF;
 ELSIF TG_TABLE_NAME = 'job_submissions' THEN
  IF NEW.purged_at IS NOT NULL THEN
   DELETE FROM trial_display_projections WHERE trial_id IN
    (SELECT trial_id FROM trials WHERE job_id=NEW.job_id);
   DELETE FROM display_projection_jobs WHERE trial_id IN
    (SELECT trial_id FROM trials WHERE job_id=NEW.job_id);
  ELSE
   IF OLD.output_dir IS DISTINCT FROM NEW.output_dir THEN
    UPDATE trial_display_projections SET state='pending'
     WHERE trial_id IN (SELECT trial_id FROM trials WHERE job_id=NEW.job_id)
      AND state='ready';
   END IF;
   INSERT INTO display_projection_jobs(trial_id)
    SELECT trial_id FROM trials
     WHERE job_id=NEW.job_id
      AND (finished_at IS NOT NULL
       OR NEW.status IN ('succeeded', 'failed', 'cancelled'))
   ON CONFLICT (trial_id) WHERE trial_id IS NOT NULL DO UPDATE SET
    available_at=CASE WHEN display_projection_jobs.lease_id IS NULL
     THEN now() ELSE display_projection_jobs.available_at END,
    attempts=CASE WHEN display_projection_jobs.lease_id IS NULL
     THEN 0 ELSE display_projection_jobs.attempts END,
    generation=display_projection_jobs.generation+1;
  END IF;
 ELSE
  IF TG_OP = 'UPDATE' AND (OLD.finished_at IS DISTINCT FROM NEW.finished_at
   OR OLD.artifacts_digest IS DISTINCT FROM NEW.artifacts_digest
   OR OLD.harbor_payload IS DISTINCT FROM NEW.harbor_payload) THEN
   UPDATE trial_display_projections SET state='pending'
    WHERE trial_id=NEW.trial_id AND state='ready';
  END IF;
  IF EXISTS (
   SELECT 1 FROM job_submissions j
    WHERE j.job_id=NEW.job_id
     AND j.purged_at IS NULL
     AND (NEW.finished_at IS NOT NULL
      OR j.status IN ('failed', 'cancelled')
      OR (TG_OP = 'UPDATE' AND j.status = 'succeeded'))
  ) THEN
   INSERT INTO display_projection_jobs(trial_id) VALUES (NEW.trial_id)
   ON CONFLICT (trial_id) WHERE trial_id IS NOT NULL DO UPDATE SET
    available_at=CASE WHEN display_projection_jobs.lease_id IS NULL
     THEN now() ELSE display_projection_jobs.available_at END,
    attempts=CASE WHEN display_projection_jobs.lease_id IS NULL
     THEN 0 ELSE display_projection_jobs.attempts END,
    generation=display_projection_jobs.generation+1;
  END IF;
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER trial_display_enqueue
 AFTER INSERT OR UPDATE OF finished_at,artifacts_digest,harbor_payload ON trials
 FOR EACH ROW EXECUTE FUNCTION enqueue_display_projection();
CREATE TRIGGER job_display_enqueue
 AFTER UPDATE OF output_dir,purged_at,status ON job_submissions
 FOR EACH ROW WHEN (OLD.output_dir IS DISTINCT FROM NEW.output_dir
  OR OLD.purged_at IS DISTINCT FROM NEW.purged_at
  OR (OLD.status IS DISTINCT FROM NEW.status
   AND NEW.status IN ('succeeded', 'failed', 'cancelled')))
 EXECUTE FUNCTION enqueue_display_projection();
""")
    op.execute("""
INSERT INTO display_projection_jobs(trial_id)
 SELECT t.trial_id
  FROM trials t
  JOIN job_submissions j ON j.job_id = t.job_id
  LEFT JOIN trial_display_projections p
   ON p.trial_id = t.trial_id AND p.artifact_path = 'agent/trajectory.json'
  WHERE j.purged_at IS NULL
   AND (t.finished_at IS NOT NULL
    OR j.status IN ('succeeded', 'failed', 'cancelled'))
   AND (p.trial_id IS NULL OR p.state = 'failed')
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
    """Restore credential-scrub triggers and prior display invalidation behavior."""
    op.execute("DROP TRIGGER IF EXISTS job_display_enqueue ON job_submissions")
    op.execute("DROP TRIGGER IF EXISTS trial_display_enqueue ON trials")
    op.execute("""
CREATE OR REPLACE FUNCTION enqueue_display_projection() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
 IF TG_TABLE_NAME = 'tasks' THEN
  IF TG_OP = 'UPDATE' AND (OLD.digest IS DISTINCT FROM NEW.digest
   OR OLD.archive_digest IS DISTINCT FROM NEW.archive_digest) THEN
   DELETE FROM task_display_projections WHERE task_id=NEW.task_id;
  END IF;
  IF NEW.archive_digest IS NOT NULL THEN
   INSERT INTO display_projection_jobs(task_id) VALUES (NEW.task_id)
   ON CONFLICT (task_id) WHERE task_id IS NOT NULL DO UPDATE SET
    available_at=CASE WHEN display_projection_jobs.lease_id IS NULL
     THEN now() ELSE display_projection_jobs.available_at END,
    attempts=CASE WHEN display_projection_jobs.lease_id IS NULL
     THEN 0 ELSE display_projection_jobs.attempts END,
    generation=display_projection_jobs.generation+1;
  END IF;
 ELSIF TG_TABLE_NAME = 'job_submissions' THEN
  DELETE FROM trial_display_projections WHERE trial_id IN
   (SELECT trial_id FROM trials WHERE job_id=NEW.job_id);
  IF NEW.purged_at IS NOT NULL THEN
   DELETE FROM display_projection_jobs WHERE trial_id IN
    (SELECT trial_id FROM trials WHERE job_id=NEW.job_id);
  ELSE
   INSERT INTO display_projection_jobs(trial_id)
    SELECT trial_id FROM trials
     WHERE job_id=NEW.job_id AND finished_at IS NOT NULL
   ON CONFLICT (trial_id) WHERE trial_id IS NOT NULL DO UPDATE SET
    available_at=CASE WHEN display_projection_jobs.lease_id IS NULL
     THEN now() ELSE display_projection_jobs.available_at END,
    attempts=CASE WHEN display_projection_jobs.lease_id IS NULL
     THEN 0 ELSE display_projection_jobs.attempts END,
    generation=display_projection_jobs.generation+1;
  END IF;
 ELSE
  IF TG_OP = 'UPDATE' AND (OLD.finished_at IS DISTINCT FROM NEW.finished_at
   OR OLD.artifacts_digest IS DISTINCT FROM NEW.artifacts_digest
   OR OLD.harbor_payload IS DISTINCT FROM NEW.harbor_payload) THEN
   DELETE FROM trial_display_projections WHERE trial_id=NEW.trial_id;
  END IF;
  IF NEW.finished_at IS NOT NULL THEN
   INSERT INTO display_projection_jobs(trial_id) VALUES (NEW.trial_id)
   ON CONFLICT (trial_id) WHERE trial_id IS NOT NULL DO UPDATE SET
    available_at=CASE WHEN display_projection_jobs.lease_id IS NULL
     THEN now() ELSE display_projection_jobs.available_at END,
    attempts=CASE WHEN display_projection_jobs.lease_id IS NULL
     THEN 0 ELSE display_projection_jobs.attempts END,
    generation=display_projection_jobs.generation+1;
  END IF;
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER trial_display_enqueue
 AFTER INSERT OR UPDATE OF finished_at,artifacts_digest,harbor_payload ON trials
 FOR EACH ROW EXECUTE FUNCTION enqueue_display_projection();
CREATE TRIGGER job_display_enqueue
 AFTER UPDATE OF output_dir,purged_at,log_redaction_by_pattern,submitted_by ON
job_submissions
 FOR EACH ROW WHEN (OLD.output_dir IS DISTINCT FROM NEW.output_dir
  OR OLD.purged_at IS DISTINCT FROM NEW.purged_at
  OR OLD.submitted_by IS DISTINCT FROM NEW.submitted_by
  OR OLD.log_redaction_by_pattern IS DISTINCT FROM NEW.log_redaction_by_pattern)
 EXECUTE FUNCTION enqueue_display_projection();
CREATE FUNCTION invalidate_display_job(subject uuid) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
 DELETE FROM trial_display_projections WHERE trial_id IN
  (SELECT trial_id FROM trials WHERE job_id=subject);
 INSERT INTO display_projection_jobs(trial_id)
  SELECT t.trial_id FROM trials t JOIN job_submissions j ON j.job_id=t.job_id
  WHERE t.job_id=subject AND t.finished_at IS NOT NULL AND j.purged_at IS NULL
 ON CONFLICT (trial_id) WHERE trial_id IS NOT NULL DO UPDATE SET
  available_at=CASE WHEN display_projection_jobs.lease_id IS NULL
   THEN now() ELSE display_projection_jobs.available_at END,
  attempts=CASE WHEN display_projection_jobs.lease_id IS NULL
   THEN 0 ELSE display_projection_jobs.attempts END,
  generation=display_projection_jobs.generation+1;
END $$;
CREATE FUNCTION invalidate_display_scrub() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE subject uuid; owner_id text; context uuid;
BEGIN
 IF TG_TABLE_NAME = 'user_credentials' THEN
  owner_id=CASE WHEN TG_OP='DELETE' THEN OLD.user_id ELSE NEW.user_id END;
  UPDATE users SET display_scrub_generation=display_scrub_generation+1
   WHERE user_id=owner_id;
 ELSIF TG_TABLE_NAME = 'job_log_redaction_credentials' THEN
  context=CASE WHEN TG_OP='DELETE' THEN OLD.context_id ELSE NEW.context_id END;
  SELECT job_id INTO subject FROM job_log_redaction_contexts
   WHERE context_id=context;
  IF subject IS NOT NULL THEN PERFORM invalidate_display_job(subject); END IF;
 ELSE
  subject=CASE WHEN TG_OP='DELETE' THEN OLD.job_id ELSE NEW.job_id END;
  PERFORM invalidate_display_job(subject);
 END IF;
 RETURN NULL;
END $$;
CREATE TRIGGER display_scrub_context
 AFTER INSERT OR DELETE OR UPDATE OF secret_ref,invalidated_at,purged_at
 ON job_log_redaction_contexts FOR EACH ROW
 EXECUTE FUNCTION invalidate_display_scrub();
CREATE TRIGGER display_scrub_association
 AFTER INSERT OR UPDATE OR DELETE ON job_log_redaction_credentials
 FOR EACH ROW EXECUTE FUNCTION invalidate_display_scrub();
CREATE TRIGGER display_scrub_credential
 AFTER INSERT OR DELETE OR UPDATE OF secret_ref,fingerprint,revoked_at
 ON user_credentials FOR EACH ROW EXECUTE FUNCTION invalidate_display_scrub();
CREATE TRIGGER display_scrub_binding
 AFTER INSERT OR UPDATE OR DELETE ON job_credentials
 FOR EACH ROW EXECUTE FUNCTION invalidate_display_scrub();
CREATE TRIGGER display_scrub_gateway
 AFTER DELETE OR UPDATE OF secret_ref ON job_gateway_routes
 FOR EACH ROW EXECUTE FUNCTION invalidate_display_scrub();
""")
