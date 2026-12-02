"""Store shared signed-in and public Library scored-run counts (STA-208).
Revision ID: 4f8d2b7c9e11. Revises: b7d2e6a93f18."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "4f8d2b7c9e11"
down_revision: str | None = "b7d2e6a93f18"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SIGNED_IN_CHECK = "ck_canonical_dataset_publications_signed_in_runs_nonnegative"
_PUBLIC_CHECK = "ck_canonical_dataset_publications_public_runs_nonnegative"

# Compiled from `dataset_reads.publication_shared_counts_select()` so the backfill
# matches `AUDIENCES["signed_in"]` and `AUDIENCES["public"]` exactly and stays
# independent of future ORM column changes.
_BACKFILL_SQL = """
WITH RECURSIVE ranked_target_tasks AS (
    SELECT DISTINCT target_members.dataset_id AS dataset_id, ran.task_id AS task_id
    FROM (
        SELECT DISTINCT
            canonical_dataset_tasks.dataset_id AS dataset_id,
            canonical_dataset_tasks.task_id AS task_id
        FROM canonical_dataset_tasks
    ) AS target_members
    JOIN tasks AS tasks_1 ON tasks_1.task_id = target_members.task_id
    JOIN (
        SELECT
            tasks.task_id AS task_id,
            tasks.digest AS digest,
            tasks.org AS org,
            tasks.name AS name,
            tasks.version AS version
        FROM tasks
        UNION ALL
        SELECT
            task_run_returns.fork_task_id AS fork_task_id,
            task_run_returns.fork_digest AS fork_digest,
            task_run_returns.parent_org AS parent_org,
            task_run_returns.parent_name AS parent_name,
            task_run_returns.parent_version AS parent_version
        FROM task_run_returns
    ) AS ran
      ON tasks_1.org = ran.org
     AND tasks_1.name = ran.name
     AND tasks_1.version >= ran.version
),
superseded_agent_jobs(job_id) AS (
    SELECT coalesce(
        superseding_retry.retry_of_job_id,
        (
            SELECT run_group_attempt_executions.predecessor_job_id
            FROM run_group_attempt_executions
            WHERE run_group_attempt_executions.job_id = superseding_retry.job_id
              AND run_group_attempt_executions.attempt_number > 0
              AND NOT EXISTS (
                  SELECT 1
                  FROM run_group_attempt_current_executions
                  WHERE run_group_attempt_current_executions.job_id
                        = run_group_attempt_executions.predecessor_job_id
              )
        )
    ) AS job_id
    FROM (
        SELECT job_submissions.job_id AS job_id
        FROM job_submissions
        WHERE job_submissions.retry_of_job_id IS NOT NULL
        UNION
        SELECT run_group_attempt_executions.job_id AS job_id
        FROM run_group_attempt_executions
        WHERE run_group_attempt_executions.attempt_number > 0
    ) AS retry_jobs
    JOIN job_submissions AS superseding_retry
      ON superseding_retry.job_id = retry_jobs.job_id
    WHERE superseding_retry.status = 'succeeded'
      AND superseding_retry.retry_of_trial_id IS NULL
      AND EXISTS (
          SELECT 1 FROM trials WHERE trials.job_id = superseding_retry.job_id
      )
      AND coalesce(
          superseding_retry.retry_of_job_id,
          (
              SELECT run_group_attempt_executions.predecessor_job_id
              FROM run_group_attempt_executions
              WHERE run_group_attempt_executions.job_id = superseding_retry.job_id
                AND run_group_attempt_executions.attempt_number > 0
                AND NOT EXISTS (
                    SELECT 1
                    FROM run_group_attempt_current_executions
                    WHERE run_group_attempt_current_executions.job_id
                          = run_group_attempt_executions.predecessor_job_id
                )
          )
      ) IS NOT NULL
    UNION
    SELECT coalesce(
        superseded_parent.retry_of_job_id,
        (
            SELECT run_group_attempt_executions.predecessor_job_id
            FROM run_group_attempt_executions
            WHERE run_group_attempt_executions.job_id = superseded_parent.job_id
              AND run_group_attempt_executions.attempt_number > 0
              AND NOT EXISTS (
                  SELECT 1
                  FROM run_group_attempt_current_executions
                  WHERE run_group_attempt_current_executions.job_id
                        = run_group_attempt_executions.predecessor_job_id
              )
        )
    ) AS job_id
    FROM superseded_agent_jobs
    JOIN job_submissions AS superseded_parent
      ON superseded_parent.job_id = superseded_agent_jobs.job_id
    WHERE coalesce(
        superseded_parent.retry_of_job_id,
        (
            SELECT run_group_attempt_executions.predecessor_job_id
            FROM run_group_attempt_executions
            WHERE run_group_attempt_executions.job_id = superseded_parent.job_id
              AND run_group_attempt_executions.attempt_number > 0
              AND NOT EXISTS (
                  SELECT 1
                  FROM run_group_attempt_current_executions
                  WHERE run_group_attempt_current_executions.job_id
                        = run_group_attempt_executions.predecessor_job_id
              )
        )
    ) IS NOT NULL
),
ranked_eligible_jobs AS (
    SELECT
        ranked_target_tasks.dataset_id AS dataset_id,
        job_submissions.job_id AS job_id,
        EXISTS (
            SELECT 1
            FROM tasks
            WHERE tasks.task_id = job_submissions.task_id
              AND (
                  tasks.visibility = 'benchmark'
                  OR EXISTS (
                      SELECT 1
                      FROM task_run_returns, tasks AS tasks_2
                      WHERE task_run_returns.fork_task_id = tasks.task_id
                        AND task_run_returns.parent_task_id = tasks_2.task_id
                        AND tasks_2.visibility = 'benchmark'
                  )
              )
        ) AS is_public
    FROM ranked_target_tasks
    JOIN job_submissions
      ON job_submissions.task_id = ranked_target_tasks.task_id
    WHERE job_submissions.kind = 'harbor_run'
      AND job_submissions.status = 'succeeded'
      AND EXISTS (
          SELECT 1
          FROM jobs
          WHERE jobs.job_id = job_submissions.job_id
            AND jobs.n_total_trials > 0
            AND jobs.n_total_trials = (
                SELECT count(trials.trial_id)
                FROM trials
                WHERE trials.job_id = job_submissions.job_id
            )
      )
      AND EXISTS (
          SELECT 1
          FROM trials
          WHERE trials.job_id = job_submissions.job_id
            AND NOT EXISTS (
                SELECT 1
                FROM job_submissions AS job_submissions_1
                JOIN trials AS trials_1
                  ON trials_1.job_id = job_submissions_1.job_id
                WHERE job_submissions_1.retry_of_trial_id = trials.trial_id
                  AND job_submissions_1.grading_purpose = 'replace'
                  AND job_submissions_1.status = 'succeeded'
                  AND job_submissions_1.purged_at IS NULL
                  AND EXISTS (
                      SELECT 1
                      FROM trial_rewards
                      WHERE trial_rewards.trial_id = trials_1.trial_id
                        AND trial_rewards.dimension = 'reward'
                        AND trial_rewards.status = 'scored'
                  )
                  AND NOT EXISTS (
                      SELECT 1
                      FROM trial_rewards
                      WHERE trial_rewards.trial_id = trials_1.trial_id
                        AND trial_rewards.status = 'errored'
                  )
            )
            AND NOT EXISTS (
                SELECT 1
                FROM job_submissions AS job_submissions_2
                JOIN job_submissions AS job_submissions_3
                  ON job_submissions_3.retry_of_trial_id
                     = job_submissions_2.retry_of_trial_id
                 AND job_submissions_3.job_id != job_submissions_2.job_id
                 AND job_submissions_3.grading_purpose = 'replace'
                 AND job_submissions_3.status = 'succeeded'
                 AND job_submissions_3.purged_at IS NULL
                 AND (
                     job_submissions_3.submitted_at > job_submissions_2.submitted_at
                     OR (
                         job_submissions_3.submitted_at = job_submissions_2.submitted_at
                         AND job_submissions_3.job_id > job_submissions_2.job_id
                     )
                 )
                JOIN trials AS trials_2
                  ON trials_2.job_id = job_submissions_3.job_id
                WHERE job_submissions_2.job_id = trials.job_id
                  AND job_submissions_2.retry_of_trial_id IS NOT NULL
                  AND EXISTS (
                      SELECT 1
                      FROM trial_rewards
                      WHERE trial_rewards.trial_id = trials_2.trial_id
                        AND trial_rewards.dimension = 'reward'
                        AND trial_rewards.status = 'scored'
                  )
                  AND NOT EXISTS (
                      SELECT 1
                      FROM trial_rewards
                      WHERE trial_rewards.trial_id = trials_2.trial_id
                        AND trial_rewards.status = 'errored'
                  )
            )
            AND NOT EXISTS (
                SELECT 1
                FROM job_submissions AS job_submissions_4
                WHERE job_submissions_4.job_id = trials.job_id
                  AND job_submissions_4.grading_purpose = 'additional'
            )
            AND trials.finished_at IS NOT NULL
            AND trials.exception_type IS NULL
            AND (trials.harbor_payload ->> '_ge_evidence_authority')
                IS DISTINCT FROM 'absent'
            AND (trials.harbor_payload ->> '_ge_attempt_outcome')
                IS DISTINCT FROM 'failed'
            AND (
                (trials.harbor_payload ->> '_ge_score_reason')
                IS DISTINCT FROM 'no_answer'
                OR coalesce(trials.n_output_tokens, 0) > 0
                OR jsonb_path_exists(
                    trials.harbor_payload,
                    CAST(
                        '$ ? (@.agent_result.n_output_tokens > 0'
                        ' || @.step_results[*].agent_result.n_output_tokens > 0)'
                        AS JSONPATH
                    )
                )
            )
            AND EXISTS (
                SELECT 1
                FROM trial_rewards
                WHERE trial_rewards.trial_id = trials.trial_id
                  AND trial_rewards.dimension = 'reward'
                  AND trial_rewards.status = 'scored'
            )
            AND NOT EXISTS (
                SELECT 1
                FROM trial_rewards
                WHERE trial_rewards.trial_id = trials.trial_id
                  AND trial_rewards.status = 'errored'
            )
      )
      AND coalesce(
          (
              SELECT regraded_trial.job_id
              FROM trials AS regraded_trial
              WHERE regraded_trial.trial_id = job_submissions.retry_of_trial_id
          ),
          job_submissions.job_id
      ) NOT IN (SELECT DISTINCT superseded_agent_jobs.job_id FROM superseded_agent_jobs)
      AND job_submissions.purged_at IS NULL
      AND coalesce(
          coalesce(
              CAST((job_submissions.harbor_job_config ->> 'owner_only') AS BOOLEAN),
              false
          )
          OR coalesce(
              CAST(
                  (job_submissions.harbor_job_config['skill_overlay'] ->> 'owner_only')
                  AS BOOLEAN
              ),
              false
          ),
          false
      ) IS false
      AND EXISTS (
          SELECT 1
          FROM tasks
          WHERE tasks.task_id = job_submissions.task_id
            AND (
                tasks.visibility = 'benchmark'
                OR (tasks.visibility = 'listed' AND tasks.state = 'accepted')
                OR EXISTS (
                    SELECT 1
                    FROM task_run_returns, tasks AS tasks_3
                    WHERE task_run_returns.fork_task_id = tasks.task_id
                      AND task_run_returns.parent_task_id = tasks_3.task_id
                      AND tasks_3.visibility = 'benchmark'
                )
            )
      )
      AND NOT EXISTS (
          SELECT 1
          FROM tasks
          WHERE tasks.task_id = job_submissions.task_id
            AND tasks.generated_origin = 'unapproved'
      )
      AND NOT EXISTS (
          SELECT 1
          FROM draft_revision_runs
          WHERE draft_revision_runs.job_id = job_submissions.job_id
      )
),
counts AS (
    SELECT
        dataset_id,
        count(DISTINCT job_id)::bigint AS signed_in_count,
        count(DISTINCT job_id)
            FILTER (WHERE is_public)::bigint AS public_count
    FROM ranked_eligible_jobs
    GROUP BY dataset_id
)
UPDATE canonical_dataset_publications p
SET
    signed_in_scored_run_count = coalesce(c.signed_in_count, 0),
    public_scored_run_count = coalesce(c.public_count, 0)
FROM (
    SELECT p0.dataset_id, c0.signed_in_count, c0.public_count
    FROM canonical_dataset_publications p0
    LEFT JOIN counts c0 ON c0.dataset_id = p0.dataset_id
) c
WHERE p.dataset_id = c.dataset_id
  AND (
      p.signed_in_scored_run_count IS DISTINCT FROM coalesce(c.signed_in_count, 0)
      OR p.public_scored_run_count IS DISTINCT FROM coalesce(c.public_count, 0)
  );
"""


def upgrade() -> None:
    """Add stored ranking columns, narrow the membership trigger, and backfill."""
    op.add_column(
        "canonical_dataset_publications",
        sa.Column(
            "signed_in_scored_run_count",
            sa.BigInteger(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.add_column(
        "canonical_dataset_publications",
        sa.Column(
            "public_scored_run_count",
            sa.BigInteger(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.create_check_constraint(
        op.f(_SIGNED_IN_CHECK),
        "canonical_dataset_publications",
        "signed_in_scored_run_count >= 0",
    )
    op.create_check_constraint(
        op.f(_PUBLIC_CHECK),
        "canonical_dataset_publications",
        "public_scored_run_count >= 0",
    )
    # Narrow the publication-side membership trigger so updating stored counts never
    # rescans `canonical_dataset_tasks`; INSERT and any `dataset_id` change still check.
    op.execute(
        "DROP TRIGGER trg_canonical_dataset_membership_publication "
        "ON canonical_dataset_publications"
    )
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER trg_canonical_dataset_membership_publication
        AFTER INSERT ON canonical_dataset_publications
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        EXECUTE FUNCTION validate_canonical_dataset_membership();
        CREATE CONSTRAINT TRIGGER trg_canonical_dataset_membership_publication_id
        AFTER UPDATE ON canonical_dataset_publications
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        WHEN (OLD.dataset_id IS DISTINCT FROM NEW.dataset_id)
        EXECUTE FUNCTION validate_canonical_dataset_membership();
        """
    )
    # Narrow `catalog_search_changed` on publications to the columns the search index
    # builder actually reads (`dataset_id`, `name`, `created_at`) so count updates never
    # trigger full catalog search rebuilds.
    op.execute("DROP TRIGGER catalog_search_changed ON canonical_dataset_publications")
    op.execute(
        """
        CREATE TRIGGER catalog_search_changed
        AFTER INSERT OR DELETE OR UPDATE OF dataset_id, name, created_at OR TRUNCATE
        ON canonical_dataset_publications
        FOR EACH STATEMENT
        EXECUTE FUNCTION notify_catalog_search_changed();
        """
    )
    op.execute(_BACKFILL_SQL)


def downgrade() -> None:
    """Restore broad triggers and drop the stored ranking columns."""
    op.execute("DROP TRIGGER catalog_search_changed ON canonical_dataset_publications")
    op.execute(
        """
        CREATE TRIGGER catalog_search_changed
        AFTER INSERT OR DELETE OR UPDATE OR TRUNCATE
        ON canonical_dataset_publications
        FOR EACH STATEMENT
        EXECUTE FUNCTION notify_catalog_search_changed();
        """
    )
    op.execute(
        "DROP TRIGGER trg_canonical_dataset_membership_publication_id "
        "ON canonical_dataset_publications"
    )
    op.execute(
        "DROP TRIGGER trg_canonical_dataset_membership_publication "
        "ON canonical_dataset_publications"
    )
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER trg_canonical_dataset_membership_publication
        AFTER INSERT OR UPDATE ON canonical_dataset_publications
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        EXECUTE FUNCTION validate_canonical_dataset_membership();
        """
    )
    op.drop_constraint(
        op.f(_PUBLIC_CHECK), "canonical_dataset_publications", type_="check"
    )
    op.drop_constraint(
        op.f(_SIGNED_IN_CHECK), "canonical_dataset_publications", type_="check"
    )
    op.drop_column("canonical_dataset_publications", "public_scored_run_count")
    op.drop_column("canonical_dataset_publications", "signed_in_scored_run_count")
