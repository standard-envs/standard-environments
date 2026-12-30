"""Private dependencies of a public Analyze answer, including denied selections."""

from collections.abc import Collection
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    AnalyzeDatasetModelStats,
    AnalyzeDatasetStats,
    AnalyzeGroupStats,
    AnalyzeModelStats,
    CanonicalDatasetPublication,
    CustomBenchmark,
)
from ge_api.services.run_group_membership import MEMBERSHIP_TABLES

#: Every membership can supply shared evidence to a descendant of its job.
_MEMBERSHIPS = " UNION ALL ".join(
    "SELECT j.board_id, m.group_id FROM jobs j "
    f"JOIN {table.__tablename__} m USING(job_id)"
    for table in MEMBERSHIP_TABLES
)

#: Follow all possible evidence paths, including ones currently private. An event
#: opening one of them must reach the same board as an event closing it.
_INPUTS = f"""
WITH RECURSIVE
boards AS (
    SELECT g.board_id, g.benchmark_id, NULL::uuid dataset_id, j.board_id judge_id,
           g.trial_ids || j.trial_ids trials, g.run_group_ids || j.run_group_ids runs,
           g.group_id, NULL::uuid settings_id, g.task_ids
    FROM analyze_group_stats g LEFT JOIN analyze_judge_stats j USING (benchmark_id)
    WHERE g.board_id = ANY(:boards)
    UNION ALL
    SELECT board_id, benchmark_id, NULL::uuid, NULL::uuid, trial_ids, run_group_ids,
           NULL::uuid, settings_id, task_ids
    FROM analyze_model_stats WHERE board_id = ANY(:boards)
    UNION ALL
    SELECT d.board_id, NULL::uuid, d.dataset_id, j.board_id judge_id,
           d.trial_ids || j.trial_ids trials, d.run_group_ids || j.run_group_ids runs,
           d.group_id, NULL::uuid settings_id, d.task_ids
    FROM analyze_dataset_stats d
    LEFT JOIN analyze_dataset_judge_stats j USING (dataset_id)
    WHERE d.board_id = ANY(:boards)
    UNION ALL
    SELECT board_id, NULL::uuid, dataset_id, NULL::uuid, trial_ids, run_group_ids,
           NULL::uuid, settings_id, task_ids
    FROM analyze_dataset_model_stats WHERE board_id = ANY(:boards)
),
covered AS (SELECT board_id, unnest(trials) trial_id FROM boards),
roots AS (
    SELECT DISTINCT board_id, root_trial_id FROM covered
    JOIN trial_outcomes USING(trial_id)
),
grades AS (
    SELECT board_id, grade_trial_id, grading_job_id
    FROM roots JOIN trial_grades ON run_trial_id = root_trial_id
),
siblings AS (
    SELECT board_id, trial_id FROM roots JOIN trial_outcomes USING(root_trial_id)
),
reports AS (
    SELECT DISTINCT board_id, analysis_id, a.group_id
    FROM siblings JOIN analysis_attempts USING(trial_id)
    JOIN analyses a USING(analysis_id)
),
executions AS (
    SELECT board_id, job_id FROM reports
    JOIN run_group_attempt_executions USING(group_id)
),
sources AS (
    SELECT board_id, trial_id FROM executions JOIN trials USING(job_id)
),
replacements AS (
    SELECT board_id, job_id FROM sources
    JOIN job_submissions ON retry_of_trial_id = trial_id
),
evidence AS (
    SELECT * FROM covered UNION SELECT * FROM siblings
    UNION SELECT board_id, root_trial_id FROM roots
    UNION SELECT board_id, grade_trial_id FROM grades
    UNION SELECT * FROM sources
    UNION SELECT board_id, trial_id FROM replacements JOIN trials USING(job_id)
),
initial AS (
    SELECT board_id, job_id FROM evidence JOIN trials USING(trial_id)
    UNION SELECT board_id, grading_job_id FROM grades
    UNION SELECT board_id, job_id FROM reports JOIN analysis_jobs USING(analysis_id)
    UNION SELECT * FROM executions UNION SELECT * FROM replacements
),
jobs(board_id, job_id) AS (
    SELECT * FROM initial
    UNION
    SELECT j.board_id, p.id FROM jobs j JOIN job_submissions s USING(job_id)
    LEFT JOIN trials t ON t.trial_id = s.retry_of_trial_id
    CROSS JOIN LATERAL
        unnest(ARRAY[s.source_agent_job_id,s.retry_of_job_id,t.job_id]) p(id)
    WHERE p.id IS NOT NULL
),
runs AS (
    SELECT board_id, unnest(runs) group_id FROM boards
    UNION SELECT board_id, group_id FROM reports
    UNION ({_MEMBERSHIPS})
),
named AS (
    SELECT board_id, unnest(task_ids) task_id FROM boards
    UNION SELECT board_id, task_id FROM evidence JOIN trials USING(trial_id)
    UNION SELECT board_id, task_id FROM jobs JOIN job_submissions USING(job_id)
    UNION SELECT board_id, task_id FROM runs JOIN run_group_tasks USING(group_id)
    UNION SELECT board_id, task_id FROM boards
        JOIN custom_benchmark_tasks USING(benchmark_id)
    UNION SELECT b.board_id, jsonb_array_elements_text(g.definition->'task_ids')::uuid
    FROM boards b JOIN leaderboard_groups g ON g.custom_benchmark_id=b.benchmark_id
        AND g.group_id=b.group_id
    UNION SELECT b.board_id, jsonb_array_elements_text(g.definition->'task_ids')::uuid
    FROM boards b JOIN leaderboard_groups g ON g.dataset_id=b.dataset_id
        AND g.group_id=b.group_id
),
origins(board_id, task_id) AS (
    SELECT * FROM named
    UNION
    SELECT o.board_id, p.task_id FROM origins o JOIN tasks t USING(task_id)
    JOIN tasks p ON p.digest = t.forked_from_digest
),
datasets AS (
    SELECT board_id, dataset_id FROM origins JOIN canonical_dataset_tasks USING(task_id)
),
grant_boards AS (
    SELECT b.board_id, cb.owner_id, cb.organization_id
    FROM boards b
    JOIN custom_benchmarks cb USING (benchmark_id)
    WHERE NOT (
        cb.visibility = 'public'
        AND cb.archived_at IS NULL
        AND cb.deletion_started_at IS NULL
    )
    OR EXISTS (
        SELECT 1 FROM public_analyze_states s
        WHERE s.board_id = b.board_id AND NOT s.waiting
    )
    OR EXISTS (
        SELECT 1 FROM analyze_board_grants g
        WHERE g.board_id = b.board_id
    )
    OR EXISTS (
        SELECT 1 FROM analyze_board_states g
        WHERE g.board_id = b.board_id
    )
    UNION ALL
    SELECT b.board_id, g.created_by, NULL::uuid
    FROM boards b
    JOIN leaderboard_groups g
      ON g.dataset_id = b.dataset_id AND g.group_id = b.group_id
    WHERE b.dataset_id IS NOT NULL
      AND g.kind = 'custom'
      AND g.created_by IS NOT NULL
    UNION ALL
    SELECT b.board_id, s.created_by, NULL::uuid
    FROM boards b
    JOIN leaderboard_model_settings s ON s.id = b.settings_id
    WHERE b.dataset_id IS NOT NULL
      AND s.kind = 'custom'
      AND s.created_by IS NOT NULL
),
inputs(board_id, id) AS (
    SELECT board_id,
           unnest(ARRAY[board_id, benchmark_id, dataset_id, judge_id, settings_id])
    FROM boards
    UNION ALL SELECT board_id, md5('judge/' || benchmark_id::text)::uuid
        FROM boards WHERE benchmark_id IS NOT NULL AND group_id IS NOT NULL
    UNION ALL SELECT board_id, md5(benchmark_id::text || '/' || group_id::text)::uuid
        FROM boards WHERE benchmark_id IS NOT NULL AND group_id IS NOT NULL
    UNION ALL SELECT board_id, md5('judge/' || dataset_id::text)::uuid
        FROM boards WHERE dataset_id IS NOT NULL AND group_id IS NOT NULL
    UNION ALL SELECT board_id, md5(dataset_id::text || '/' || group_id::text)::uuid
        FROM boards WHERE dataset_id IS NOT NULL AND group_id IS NOT NULL
    UNION ALL SELECT b.board_id, md5('dataset_auto/' || b.dataset_id::text)::uuid
        FROM boards b
        WHERE b.dataset_id IS NOT NULL AND b.group_id IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM leaderboard_groups lg
              WHERE lg.dataset_id = b.dataset_id
                AND lg.group_id = b.group_id
                AND lg.system_key IS DISTINCT FROM 'automatic'
          )
    UNION ALL SELECT board_id, md5(jsonb_build_array(t.org,t.name)::text)::uuid
        FROM named JOIN tasks t USING(task_id)
    UNION ALL SELECT board_id, trial_id FROM evidence
    UNION ALL SELECT board_id, analysis_id FROM reports
    UNION ALL SELECT board_id, job_id FROM jobs
    UNION ALL SELECT board_id, retry_of_trial_id FROM jobs
        JOIN job_submissions USING(job_id)
    UNION ALL SELECT board_id, group_id FROM runs
    UNION ALL SELECT board_id, custom_benchmark_id FROM runs
        JOIN run_groups USING(group_id)
    UNION ALL SELECT board_id, task_id FROM origins
    UNION ALL SELECT board_id, parent_task_id FROM named JOIN task_run_returns
        ON fork_task_id = task_id
    UNION ALL SELECT board_id, benchmark_id FROM named
        JOIN custom_benchmark_tasks USING(task_id)
    UNION ALL SELECT board_id, dataset_id FROM datasets
    UNION ALL SELECT board_id, definition_id FROM datasets JOIN dataset_pipeline_runs
        ON publication_dataset_id = dataset_id
    UNION ALL SELECT board_id, md5(t.forked_from_digest)::uuid FROM origins
        JOIN tasks t USING(task_id)
    UNION ALL SELECT board_id, md5('user/' || owner_id)::uuid FROM grant_boards
    UNION ALL SELECT board_id, organization_id FROM grant_boards
    UNION ALL SELECT g.board_id,
            md5('bench_share/' || cbt.benchmark_id::text || '/' || g.owner_id)::uuid
        FROM origins o JOIN grant_boards g USING (board_id)
        JOIN custom_benchmark_tasks cbt USING (task_id)
    UNION ALL SELECT g.board_id,
            md5('bench_share/' || rg.custom_benchmark_id::text
                || '/' || g.owner_id)::uuid
        FROM runs r JOIN grant_boards g USING (board_id)
        JOIN run_groups rg USING (group_id)
        WHERE rg.custom_benchmark_id IS NOT NULL
    UNION ALL SELECT o.board_id, t.organization_id
        FROM origins o JOIN grant_boards g USING (board_id)
        JOIN tasks t USING (task_id)
    UNION ALL SELECT r.board_id, rg.organization_id
        FROM runs r JOIN grant_boards g USING (board_id)
        JOIN run_groups rg USING (group_id)
    UNION ALL SELECT j.board_id, js.organization_id
        FROM jobs j JOIN grant_boards g USING (board_id)
        JOIN job_submissions js USING (job_id)
)
SELECT i.board_id, array_agg(DISTINCT i.id),
       EXISTS (SELECT 1 FROM grant_boards g WHERE g.board_id = i.board_id)
       OR EXISTS (
           SELECT 1 FROM boards b
           WHERE b.board_id = i.board_id AND b.dataset_id IS NOT NULL
       )
FROM inputs i
WHERE i.id IS NOT NULL GROUP BY i.board_id
"""


async def board_inputs(
    session: AsyncSession, board_ids: Collection[UUID]
) -> tuple[dict[UUID, set[UUID]], set[UUID]]:
    """List watched inputs for live custom and dataset boards and grant watches."""
    named = sa.any_(uuid_array(board_ids))
    live = list(
        await session.scalars(
            sa.union_all(
                *(
                    sa.select(table.board_id)
                    .join(
                        CustomBenchmark,
                        CustomBenchmark.benchmark_id == table.benchmark_id,
                    )
                    .where(
                        table.board_id == named,
                        CustomBenchmark.deletion_started_at.is_(None),
                    )
                    for table in (AnalyzeGroupStats, AnalyzeModelStats)
                ),
                *(
                    sa.select(table.board_id)
                    .join(
                        CanonicalDatasetPublication,
                        CanonicalDatasetPublication.dataset_id == table.dataset_id,
                    )
                    .where(table.board_id == named)
                    for table in (AnalyzeDatasetStats, AnalyzeDatasetModelStats)
                ),
            )
        )
    )
    if not live:
        return {}, set()
    query = sa.text(_INPUTS).bindparams(
        sa.bindparam("boards", live, type_=sa.ARRAY(sa.Uuid))
    )
    inputs: dict[UUID, set[UUID]] = {}
    grant_watched: set[UUID] = set()
    for board, ids, watched in await session.execute(query):
        inputs[board] = set(ids)
        if watched:
            grant_watched.add(board)
    return inputs, grant_watched
