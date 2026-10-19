"""Prepared task and chunked completed trajectory display models."""

from alembic import op

revision = "a9e6c023d710"
down_revision = "a4c2f90b1d37"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add derived displays and enqueue new publications and terminal ingests."""
    op.execute(
        "ALTER TABLE users ADD COLUMN "
        "display_scrub_generation BIGINT NOT NULL DEFAULT 0"
    )
    op.execute("""
CREATE TABLE task_display_projections (
	task_id UUID NOT NULL, 
	source_digest TEXT NOT NULL, 
	archive_digest TEXT NOT NULL, 
	source_revision TEXT NOT NULL, 
	projector_version INTEGER NOT NULL, 
	state TEXT NOT NULL, 
	document JSONB, 
	reason TEXT, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_task_display_projections PRIMARY KEY (task_id), 
        CONSTRAINT ck_task_display_projections_state CHECK (state IN
('pending','ready','unavailable','failed')),
        CONSTRAINT fk_task_display_projections_task_id FOREIGN KEY(task_id)
REFERENCES tasks (task_id) ON DELETE CASCADE
)
""")
    op.execute("""
CREATE TABLE trial_display_projections (
	trial_id UUID NOT NULL, 
	artifact_path TEXT NOT NULL, 
	revision TEXT NOT NULL, 
	source_revision TEXT NOT NULL, 
	projector_version INTEGER NOT NULL, 
	scrub_version INTEGER NOT NULL, 
	scrub_fingerprint TEXT NOT NULL, 
	scrub_owner_id TEXT,
	scrub_generation BIGINT DEFAULT 0 NOT NULL,
	state TEXT NOT NULL, 
	metadata JSONB, 
	chunk_count INTEGER NOT NULL, 
	total_bytes BIGINT NOT NULL, 
	reason TEXT, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
        CONSTRAINT pk_trial_display_projections PRIMARY KEY (trial_id,
artifact_path),
        CONSTRAINT
uq_trial_display_projections_trial_id_artifact_path_revision UNIQUE (trial_id,
artifact_path, revision),
        CONSTRAINT ck_trial_display_projections_state CHECK (state IN
('pending','ready','unavailable','failed')),
        CONSTRAINT fk_trial_display_projections_trial_id FOREIGN KEY(trial_id)
REFERENCES trials (trial_id) ON DELETE CASCADE
)
""")
    op.execute("""
CREATE TABLE trial_display_chunks (
	trial_id UUID NOT NULL, 
	artifact_path TEXT NOT NULL, 
	revision TEXT NOT NULL, 
	chunk_index INTEGER NOT NULL, 
	step_index INTEGER NOT NULL, 
	part_index INTEGER NOT NULL, 
	part_count INTEGER NOT NULL, 
	content TEXT NOT NULL, 
        CONSTRAINT pk_trial_display_chunks PRIMARY KEY (trial_id,
artifact_path, revision, chunk_index),
        CONSTRAINT fk_trial_display_chunks_trial_id_artifact_path_revision
FOREIGN KEY(trial_id, artifact_path, revision) REFERENCES
trial_display_projections (trial_id, artifact_path, revision) ON DELETE
CASCADE,
        CONSTRAINT ck_trial_display_chunks_content_bytes CHECK
(octet_length(content) <= 131072),
        CONSTRAINT ck_trial_display_chunks_position CHECK (chunk_index >= 0
AND step_index >= 0 AND part_index >= 0 AND part_index < part_count)
)
""")
    op.execute("""
CREATE TABLE display_projection_jobs (
	job_id UUID DEFAULT gen_random_uuid() NOT NULL, 
	task_id UUID, 
	trial_id UUID, 
	available_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	lease_id UUID, 
	attempts INTEGER DEFAULT '0' NOT NULL, 
	generation INTEGER DEFAULT '1' NOT NULL, 
	error TEXT, 
	CONSTRAINT pk_display_projection_jobs PRIMARY KEY (job_id), 
        CONSTRAINT ck_display_projection_jobs_one_subject CHECK ((task_id IS
NULL) <> (trial_id IS NULL)),
        CONSTRAINT fk_display_projection_jobs_task_id FOREIGN KEY(task_id)
REFERENCES tasks (task_id) ON DELETE CASCADE,
        CONSTRAINT fk_display_projection_jobs_trial_id FOREIGN KEY(trial_id)
REFERENCES trials (trial_id) ON DELETE CASCADE
)
""")
    op.execute("""
CREATE INDEX ix_display_projection_jobs_available_at ON
display_projection_jobs (available_at)
""")
    op.execute("""
CREATE UNIQUE INDEX uq_display_projection_jobs_task ON display_projection_jobs
(task_id) WHERE task_id IS NOT NULL
""")
    op.execute("""
CREATE UNIQUE INDEX uq_display_projection_jobs_trial ON
display_projection_jobs (trial_id) WHERE trial_id IS NOT NULL
""")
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
CREATE TRIGGER task_display_enqueue
 AFTER INSERT OR UPDATE OF digest,archive_digest ON tasks
 FOR EACH ROW EXECUTE FUNCTION enqueue_display_projection();
CREATE TRIGGER trial_display_enqueue
 AFTER INSERT OR UPDATE OF finished_at,artifacts_digest,harbor_payload ON
trials
 FOR EACH ROW EXECUTE FUNCTION enqueue_display_projection();
CREATE TRIGGER job_display_enqueue
 AFTER UPDATE OF output_dir,purged_at,log_redaction_by_pattern,submitted_by ON
job_submissions
 FOR EACH ROW WHEN (OLD.output_dir IS DISTINCT FROM NEW.output_dir
  OR OLD.purged_at IS DISTINCT FROM NEW.purged_at
  OR OLD.submitted_by IS DISTINCT FROM NEW.submitted_by
  OR OLD.log_redaction_by_pattern IS DISTINCT FROM
NEW.log_redaction_by_pattern)
 EXECUTE FUNCTION enqueue_display_projection();
""")

    op.execute("""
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


def downgrade() -> None:
    """Remove derived state while preserving retained task and trial evidence."""
    op.execute("DROP TRIGGER display_scrub_gateway ON job_gateway_routes")
    op.execute("DROP TRIGGER display_scrub_binding ON job_credentials")
    op.execute("DROP TRIGGER display_scrub_credential ON user_credentials")
    op.execute(
        "DROP TRIGGER display_scrub_association ON job_log_redaction_credentials"
    )
    op.execute("DROP TRIGGER display_scrub_context ON job_log_redaction_contexts")
    op.execute("DROP FUNCTION invalidate_display_scrub()")
    op.execute("DROP FUNCTION invalidate_display_job(uuid)")
    op.execute("DROP TRIGGER job_display_enqueue ON job_submissions")
    op.execute("DROP TRIGGER trial_display_enqueue ON trials")
    op.execute("DROP TRIGGER task_display_enqueue ON tasks")
    op.execute("DROP FUNCTION enqueue_display_projection()")
    op.drop_table("display_projection_jobs")
    op.drop_table("trial_display_chunks")
    op.drop_table("trial_display_projections")
    op.drop_table("task_display_projections")
    op.drop_column("users", "display_scrub_generation")
