"""Store per-task counts and readiness on Zero canonical member rows (STA-307).

Revision ID: e3b7a9d41c20
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "e3b7a9d41c20"
down_revision: str | Sequence[str] | None = "d9f4a2b8c1e7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MEMBER_CHECKS = (
    ("ck_canonical_dataset_task_members_si_runs_nonneg", "signed_in_run_count >= 0"),
    (
        "ck_canonical_dataset_task_members_si_trials_nonneg",
        "signed_in_graded_trial_count >= 0",
    ),
    ("ck_canonical_dataset_task_members_pub_runs_nonneg", "public_run_count >= 0"),
    (
        "ck_canonical_dataset_task_members_pub_trials_nonneg",
        "public_graded_trial_count >= 0",
    ),
)

_VIEWER_CHECKS = (
    ("ck_canonical_task_viewer_counts_runs_nonneg", "run_count >= 0"),
    ("ck_canonical_task_viewer_counts_trials_nonneg", "graded_trial_count >= 0"),
)

# Backfill baseline shared counts (`signed_in` / `public`), `audience:evidence` overrides
# where private/unreviewed runs differ, and baseline `run_readiness`; worker startup
# reconciles any per-user overrides (`refresh_all_canonical_task_counts`).
_BACKFILL_MEMBERS = """
WITH RECURSIVE target_families AS (
    SELECT DISTINCT org, name FROM canonical_dataset_task_members
),
family_tasks AS (
    SELECT t.org, t.name, t.task_id
    FROM target_families f
    JOIN tasks t ON t.org = f.org AND t.name = f.name
    UNION ALL
    SELECT r.parent_org AS org, r.parent_name AS name, r.fork_task_id AS task_id
    FROM target_families f
    JOIN task_run_returns r ON r.parent_org = f.org AND r.parent_name = f.name
),
superseded_agent_jobs(job_id) AS (
    SELECT coalesce(
        superseding_retry.retry_of_job_id,
        (
            SELECT e.predecessor_job_id
            FROM run_group_attempt_executions e
            WHERE e.job_id = superseding_retry.job_id
              AND e.attempt_number > 0
              AND NOT EXISTS (
                  SELECT 1 FROM run_group_attempt_current_executions c
                  WHERE c.job_id = e.predecessor_job_id
              )
        )
    ) AS job_id
    FROM (
        SELECT job_id FROM job_submissions WHERE retry_of_job_id IS NOT NULL
        UNION
        SELECT job_id FROM run_group_attempt_executions WHERE attempt_number > 0
    ) retry_jobs
    JOIN job_submissions superseding_retry ON superseding_retry.job_id = retry_jobs.job_id
    WHERE superseding_retry.status = 'succeeded'
      AND superseding_retry.retry_of_trial_id IS NULL
      AND EXISTS (SELECT 1 FROM trials tr WHERE tr.job_id = superseding_retry.job_id)
      AND coalesce(
          superseding_retry.retry_of_job_id,
          (
              SELECT e.predecessor_job_id
              FROM run_group_attempt_executions e
              WHERE e.job_id = superseding_retry.job_id
                AND e.attempt_number > 0
                AND NOT EXISTS (
                    SELECT 1 FROM run_group_attempt_current_executions c
                    WHERE c.job_id = e.predecessor_job_id
                )
          )
      ) IS NOT NULL
    UNION
    SELECT coalesce(
        superseded_parent.retry_of_job_id,
        (
            SELECT e.predecessor_job_id
            FROM run_group_attempt_executions e
            WHERE e.job_id = superseded_parent.job_id
              AND e.attempt_number > 0
              AND NOT EXISTS (
                  SELECT 1 FROM run_group_attempt_current_executions c
                  WHERE c.job_id = e.predecessor_job_id
              )
        )
    ) AS job_id
    FROM superseded_agent_jobs
    JOIN job_submissions superseded_parent ON superseded_parent.job_id = superseded_agent_jobs.job_id
    WHERE coalesce(
        superseded_parent.retry_of_job_id,
        (
            SELECT e.predecessor_job_id
            FROM run_group_attempt_executions e
            WHERE e.job_id = superseded_parent.job_id
              AND e.attempt_number > 0
              AND NOT EXISTS (
                  SELECT 1 FROM run_group_attempt_current_executions c
                  WHERE c.job_id = e.predecessor_job_id
              )
        )
    ) IS NOT NULL
),
complete_grade_trials AS (
    SELECT tr.trial_id, tr.job_id, tr.owner_only, tr.finished_at, tr.exception_type,
           tr.n_output_tokens, tr.harbor_payload
    FROM trials tr
    WHERE EXISTS (SELECT 1 FROM trial_rewards r WHERE r.trial_id = tr.trial_id AND r.dimension = 'reward' AND r.status = 'scored')
      AND NOT EXISTS (SELECT 1 FROM trial_rewards r WHERE r.trial_id = tr.trial_id AND r.status = 'errored')
),
counted_trials AS (
    SELECT tr.trial_id, tr.job_id, tr.owner_only
    FROM complete_grade_trials tr
    WHERE tr.finished_at IS NOT NULL
      AND tr.exception_type IS NULL
      AND (tr.harbor_payload ->> '_ge_evidence_authority') IS DISTINCT FROM 'absent'
      AND (tr.harbor_payload ->> '_ge_attempt_outcome') IS DISTINCT FROM 'failed'
      AND (
          (tr.harbor_payload ->> '_ge_score_reason') IS DISTINCT FROM 'no_answer'
          OR coalesce(tr.n_output_tokens, 0) > 0
          OR jsonb_path_exists(
              tr.harbor_payload,
              CAST('$ ? (@.agent_result.n_output_tokens > 0 || @.step_results[*].agent_result.n_output_tokens > 0)' AS JSONPATH)
          )
      )
),
authoritative_counted_trials AS (
    SELECT ct.trial_id, ct.job_id, ct.owner_only
    FROM counted_trials ct
    JOIN job_submissions js ON js.job_id = ct.job_id
    WHERE js.grading_purpose IS DISTINCT FROM 'additional'
      AND NOT EXISTS (
          SELECT 1 FROM job_submissions rj JOIN complete_grade_trials rct ON rct.job_id = rj.job_id
          WHERE rj.retry_of_trial_id = ct.trial_id AND rj.grading_purpose = 'replace' AND rj.status = 'succeeded' AND rj.purged_at IS NULL
      )
      AND NOT EXISTS (
          SELECT 1 FROM job_submissions oj JOIN job_submissions lj
            ON lj.retry_of_trial_id = oj.retry_of_trial_id AND lj.job_id != oj.job_id
           AND lj.grading_purpose = 'replace' AND lj.status = 'succeeded' AND lj.purged_at IS NULL
           AND (lj.submitted_at > oj.submitted_at OR (lj.submitted_at = oj.submitted_at AND lj.job_id > oj.job_id))
          JOIN complete_grade_trials lct ON lct.job_id = lj.job_id
          WHERE oj.job_id = ct.job_id AND oj.retry_of_trial_id IS NOT NULL
      )
),
open_shared_groups AS (
    SELECT rg.group_id
    FROM run_groups rg
    JOIN custom_benchmarks cb ON cb.benchmark_id = rg.custom_benchmark_id
    WHERE NOT rg.owner_only
      AND NOT EXISTS (
          SELECT 1 FROM run_group_task_revisions rgr
          WHERE rgr.group_id = rg.group_id
      )
      AND cb.visibility = 'public'
      AND cb.archived_at IS NULL
      AND cb.deletion_started_at IS NULL
      AND NOT EXISTS (
          SELECT 1 FROM run_group_tasks rgt
          JOIN tasks gt ON gt.task_id = rgt.task_id
          WHERE rgt.group_id = rg.group_id AND gt.generated_origin = 'unapproved'
      )
),
open_shared_direct_jobs AS (
    SELECT rgj.job_id
    FROM run_group_jobs rgj
    JOIN open_shared_groups osg ON osg.group_id = rgj.group_id
    UNION
    SELECT rge.job_id
    FROM run_group_attempt_executions rge
    JOIN open_shared_groups osg ON osg.group_id = rge.group_id
    JOIN job_submissions js ON js.job_id = rge.job_id
    WHERE js.task_id IS NOT DISTINCT FROM rge.task_id
),
open_shared_lineage AS (
    SELECT first.job_id AS root, first.job_id, first.task_id,
           first.retry_of_job_id, first.source_agent_job_id, first.retry_of_trial_id
    FROM job_submissions first
    WHERE first.retry_of_job_id IS NOT NULL
       OR first.source_agent_job_id IS NOT NULL
       OR first.retry_of_trial_id IS NOT NULL
    UNION
    SELECT ol.root, p.job_id, p.task_id,
           p.retry_of_job_id, p.source_agent_job_id, p.retry_of_trial_id
    FROM open_shared_lineage ol
    LEFT JOIN trials st ON st.trial_id = ol.retry_of_trial_id
    JOIN job_submissions p ON (
        p.job_id = ol.retry_of_job_id
        OR p.job_id = ol.source_agent_job_id
        OR p.job_id = st.job_id
    )
    WHERE ol.task_id IS NOT DISTINCT FROM p.task_id
       OR (p.task_id IS NULL AND st.job_id = p.job_id AND ol.task_id = st.task_id)
       OR EXISTS (
           SELECT 1 FROM tasks bt
           WHERE bt.task_id = ol.task_id
             AND (
                 bt.visibility = 'benchmark'
                 OR (bt.visibility = 'listed' AND bt.state = 'accepted')
                 OR EXISTS (
                     SELECT 1 FROM custom_benchmark_tasks cbt
                     JOIN custom_benchmarks cb ON cb.benchmark_id = cbt.benchmark_id
                     WHERE cbt.task_id = bt.task_id
                       AND bt.generated_origin IS DISTINCT FROM 'unapproved'
                       AND cb.visibility = 'public'
                       AND cb.archived_at IS NULL
                       AND cb.deletion_started_at IS NULL
                 )
                 OR EXISTS (
                     SELECT 1 FROM task_run_returns tr
                     JOIN tasks prt ON prt.task_id = tr.parent_task_id
                     WHERE tr.fork_task_id = bt.task_id AND prt.visibility = 'benchmark'
                 )
             )
       )
),
eligible_jobs AS (
    SELECT
        ft.org,
        ft.name,
        js.job_id,
        (
            coalesce((js.harbor_job_config ->> 'owner_only')::boolean, false) IS FALSE
            AND coalesce(((js.harbor_job_config -> 'skill_overlay') ->> 'owner_only')::boolean, false) IS FALSE
        ) AS no_private_evidence,
        (
            NOT EXISTS (
                SELECT 1 FROM tasks t WHERE t.task_id = js.task_id AND t.generated_origin = 'unapproved'
            )
            AND NOT EXISTS (
                SELECT 1 FROM draft_revision_runs d WHERE d.job_id = js.job_id
            )
        ) AS not_unreviewed_or_draft,
        EXISTS (
            SELECT 1 FROM tasks t
            WHERE t.task_id = js.task_id
              AND (
                  t.visibility = 'benchmark'
                  OR EXISTS (
                      SELECT 1 FROM task_run_returns tr, tasks pt
                      WHERE tr.fork_task_id = t.task_id AND tr.parent_task_id = pt.task_id AND pt.visibility = 'benchmark'
                  )
              )
        ) AS visitor_task,
        EXISTS (
            SELECT 1 FROM tasks t
            WHERE t.task_id = js.task_id
              AND (
                  t.visibility = 'benchmark'
                  OR (t.visibility = 'listed' AND t.state = 'accepted')
                  OR EXISTS (
                      SELECT 1 FROM task_run_returns tr, tasks pt
                      WHERE tr.fork_task_id = t.task_id AND tr.parent_task_id = pt.task_id AND pt.visibility = 'benchmark'
                  )
              )
        ) AS public_task,
        (
            EXISTS (
                SELECT 1 FROM open_shared_direct_jobs od WHERE od.job_id = js.job_id
            )
            OR EXISTS (
                SELECT 1 FROM open_shared_lineage ol
                JOIN open_shared_direct_jobs od ON od.job_id = ol.job_id
                WHERE ol.root = js.job_id
            )
        ) AS open_benchmark_shared
    FROM family_tasks ft
    JOIN job_submissions js ON js.task_id = ft.task_id
    WHERE js.kind = 'harbor_run'
      AND js.status = 'succeeded'
      AND js.purged_at IS NULL
      AND EXISTS (
          SELECT 1 FROM jobs jb
          WHERE jb.job_id = js.job_id
            AND jb.n_total_trials > 0
            AND jb.n_total_trials = (SELECT count(*) FROM trials tr WHERE tr.job_id = js.job_id)
      )
      AND EXISTS (
          SELECT 1 FROM authoritative_counted_trials act WHERE act.job_id = js.job_id
      )
      AND coalesce(
          (SELECT rt.job_id FROM trials rt WHERE rt.trial_id = js.retry_of_trial_id),
          js.job_id
      ) NOT IN (SELECT DISTINCT job_id FROM superseded_agent_jobs)
),
eligible_trials AS (
    SELECT
        ej.org,
        ej.name,
        act.trial_id,
        ej.no_private_evidence AND act.owner_only IS FALSE AS trial_allowed,
        ej.public_task AND ej.not_unreviewed_or_draft AS public_trial,
        ej.no_private_evidence AND act.owner_only IS FALSE AND ej.not_unreviewed_or_draft AND ej.visitor_task AS visitor_trial,
        ej.open_benchmark_shared AS open_bench_trial
    FROM eligible_jobs ej
    JOIN authoritative_counted_trials act ON act.job_id = ej.job_id
),
job_counts AS (
    SELECT
        org,
        name,
        count(*) FILTER (WHERE no_private_evidence AND ((not_unreviewed_or_draft AND public_task) OR open_benchmark_shared))::int AS si_runs,
        count(*) FILTER (WHERE no_private_evidence AND not_unreviewed_or_draft AND visitor_task)::int AS pub_runs,
        count(*) FILTER (WHERE no_private_evidence)::int AS ev_runs
    FROM eligible_jobs
    GROUP BY org, name
),
trial_counts AS (
    SELECT
        org,
        name,
        count(*) FILTER (WHERE trial_allowed AND (public_trial OR open_bench_trial))::int AS si_trials,
        count(*) FILTER (WHERE visitor_trial)::int AS pub_trials,
        count(*) FILTER (WHERE trial_allowed)::int AS ev_trials
    FROM eligible_trials
    GROUP BY org, name
),
updated_members AS (
    UPDATE canonical_dataset_task_members m
    SET
        signed_in_run_count = coalesce(jc.si_runs, 0),
        signed_in_graded_trial_count = coalesce(tc.si_trials, 0),
        public_run_count = coalesce(jc.pub_runs, 0),
        public_graded_trial_count = coalesce(tc.pub_trials, 0),
        run_readiness = CASE
            WHEN t.archive_digest IS NULL THEN jsonb_build_object(
                'runnable', false,
                'admission', 'no_bundle',
                'reason', 'the version has no stored bundle to run'
            )
            WHEN t.generated_origin IS NOT NULL THEN CASE
                WHEN orig.task_id IS NOT NULL AND orig.digest = t.digest AND orig.evidence_digest IS NOT NULL THEN jsonb_build_object(
                    'runnable', true,
                    'admission', 'generated',
                    'reason', CASE WHEN orig.validated_at IS NOT NULL THEN NULL ELSE 'its first run is admitted on the creation receipt, read at launch' END
                )
                ELSE jsonb_build_object(
                    'runnable', false,
                    'admission', 'needs_revalidation',
                    'reason', 'a generated version that changed since its receipt needs revalidation'
                )
            END
            WHEN t.runtime_image_policy IS DISTINCT FROM 'on_demand'
                 AND t.runtime_verifier_environment_mode IS NOT NULL
                 AND t.runtime_has_explicit_steps IS NOT NULL
                 AND t.runtime_image_references IS NOT NULL THEN jsonb_build_object(
                'runnable', true,
                'admission', 'image',
                'reason', NULL
            )
            WHEN t.state = 'accepted' THEN jsonb_build_object(
                'runnable', true,
                'admission', 'accepted',
                'reason', NULL
            )
            WHEN t.digest IS NOT NULL
                 AND t.visibility IN ('private', 'shared', 'collaborative')
                 AND vgr.schema_valid IS TRUE THEN jsonb_build_object(
                'runnable', true,
                'admission', 'trusted',
                'reason', NULL
            )
            WHEN t.runtime_image_policy IS DISTINCT FROM 'on_demand' THEN jsonb_build_object(
                'runnable', false,
                'admission', 'unindexed',
                'reason', 'its runtime is not indexed, so whether it builds images on demand is unknown; re-push it, or have it accepted'
            )
            WHEN t.visibility IN ('private', 'shared', 'collaborative') THEN jsonb_build_object(
                'runnable', false,
                'admission', 'needs_trust',
                'reason', 'it builds its images on demand and failed the server''s schema check, so its author fixes and re-pushes it'
            )
            ELSE jsonb_build_object(
                'runnable', false,
                'admission', 'needs_review',
                'reason', 'it builds its images on demand and runs once review accepts it'
            )
        END
    FROM tasks t
    LEFT JOIN job_counts jc ON jc.org = t.org AND jc.name = t.name
    LEFT JOIN trial_counts tc ON tc.org = t.org AND tc.name = t.name
    LEFT JOIN skill2env_task_origins orig ON orig.task_id = t.task_id
    LEFT JOIN validity_gate_results vgr ON vgr.task_id = t.task_id
    WHERE m.task_id = t.task_id
)
INSERT INTO canonical_task_viewer_counts (key, task_org, task_name, run_count, graded_trial_count)
SELECT
    'audience:evidence',
    tf.org,
    tf.name,
    coalesce(jc.ev_runs, 0),
    coalesce(tc.ev_trials, 0)
FROM target_families tf
LEFT JOIN job_counts jc ON jc.org = tf.org AND jc.name = tf.name
LEFT JOIN trial_counts tc ON tc.org = tf.org AND tc.name = tf.name
WHERE coalesce(jc.ev_runs, 0) != coalesce(jc.si_runs, 0)
   OR coalesce(tc.ev_trials, 0) != coalesce(tc.si_trials, 0)
ON CONFLICT (key, task_org, task_name) DO UPDATE SET
    run_count = EXCLUDED.run_count,
    graded_trial_count = EXCLUDED.graded_trial_count;
"""


def upgrade() -> None:
    """Add per-task count/readiness columns, viewer override table, and backfill."""
    op.add_column(
        "canonical_dataset_task_members",
        sa.Column(
            "signed_in_run_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.add_column(
        "canonical_dataset_task_members",
        sa.Column(
            "signed_in_graded_trial_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.add_column(
        "canonical_dataset_task_members",
        sa.Column(
            "public_run_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.add_column(
        "canonical_dataset_task_members",
        sa.Column(
            "public_graded_trial_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.add_column(
        "canonical_dataset_task_members",
        sa.Column("run_readiness", JSONB(none_as_null=True), nullable=True),
    )
    for name, expr in _MEMBER_CHECKS:
        op.create_check_constraint(op.f(name), "canonical_dataset_task_members", expr)
    op.create_index(
        "ix_canonical_task_members_family",
        "canonical_dataset_task_members",
        ["org", "name"],
    )

    op.create_table(
        "canonical_task_viewer_counts",
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("task_org", sa.Text(), nullable=False),
        sa.Column("task_name", sa.Text(), nullable=False),
        sa.Column("run_count", sa.Integer(), nullable=False),
        sa.Column("graded_trial_count", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("key", "task_org", "task_name"),
    )
    for name, expr in _VIEWER_CHECKS:
        op.create_check_constraint(op.f(name), "canonical_task_viewer_counts", expr)
    op.create_index(
        "ix_canonical_task_viewer_counts_family",
        "canonical_task_viewer_counts",
        ["task_org", "task_name"],
    )
    op.execute(_BACKFILL_MEMBERS)


def downgrade() -> None:
    """Drop stored per-task counts, viewer overrides, and readiness columns."""
    op.drop_index(
        "ix_canonical_task_viewer_counts_family",
        table_name="canonical_task_viewer_counts",
    )
    for name, _ in reversed(_VIEWER_CHECKS):
        op.drop_constraint(op.f(name), "canonical_task_viewer_counts", type_="check")
    op.drop_table("canonical_task_viewer_counts")

    op.drop_index(
        "ix_canonical_task_members_family",
        table_name="canonical_dataset_task_members",
    )
    for name, _ in reversed(_MEMBER_CHECKS):
        op.drop_constraint(op.f(name), "canonical_dataset_task_members", type_="check")
    for column in (
        "run_readiness",
        "public_graded_trial_count",
        "public_run_count",
        "signed_in_graded_trial_count",
        "signed_in_run_count",
    ):
        op.drop_column("canonical_dataset_task_members", column)
