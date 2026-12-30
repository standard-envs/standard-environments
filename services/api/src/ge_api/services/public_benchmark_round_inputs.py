"""Dependencies of Run scores answers, including denied evidence."""

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.run_group_membership import MEMBERSHIP_TABLES

type Watch = tuple[str, UUID]

_MEMBERS = " UNION ALL ".join(
    f"SELECT m.job_id, m.task_id FROM runs JOIN {table.__tablename__} m USING(group_id)"
    for table in MEMBERSHIP_TABLES
)
_SHARED = " UNION ALL ".join(
    f"SELECT m.group_id FROM watched_jobs JOIN {table.__tablename__} m USING(job_id)"
    for table in MEMBERSHIP_TABLES
)

# Match both sides of the pass-three endpoints for public and authorized pages.
# Do not filter to visible groups, settled jobs or currently eligible trials.
_INPUTS = sa.text(f"""
WITH RECURSIVE
header AS (
    SELECT * FROM stored_benchmark_rounds WHERE benchmark_id = :benchmark
),
owner_account AS (
    SELECT owner_id, organization_id FROM custom_benchmarks
    WHERE benchmark_id = :benchmark
),
accounts AS (
    SELECT owner_id AS account_id FROM owner_account
    UNION SELECT user_id FROM custom_benchmark_shares WHERE benchmark_id = :benchmark
),
runs(group_id) AS (
    SELECT group_id FROM run_groups WHERE custom_benchmark_id = :benchmark
    UNION SELECT unnest(run_group_ids || named_run_group_ids) FROM header
),
members AS ({_MEMBERS}),
slots AS (
    SELECT slot_id, task_id FROM runs JOIN run_group_attempt_slots USING(group_id)
),
launched(job_id) AS (
    SELECT job_id FROM members
    UNION SELECT job_id FROM slots
        JOIN run_group_attempt_current_executions USING(slot_id)
),
outcomes AS (
    SELECT trial_id, root_trial_id, o.job_id FROM launched l
    JOIN trial_outcomes o ON o.root_agent_job_id = l.job_id
),
evidence(trial_id) AS (
    SELECT unnest(page_trial_ids || trial_ids) FROM header
    UNION SELECT trial_id FROM outcomes
    UNION SELECT root_trial_id FROM outcomes
    UNION SELECT trial_id FROM launched JOIN trials USING(job_id)
),
initial(job_id) AS (
    SELECT job_id FROM launched
    UNION SELECT job_id FROM outcomes
    UNION SELECT job_id FROM evidence JOIN trials USING(trial_id)
),
jobs(job_id) AS (
    SELECT job_id FROM initial
    UNION
    SELECT parent.id FROM jobs JOIN job_submissions j USING(job_id)
    LEFT JOIN trials t ON t.trial_id = j.retry_of_trial_id
    CROSS JOIN LATERAL unnest(
        ARRAY[j.source_agent_job_id,j.retry_of_job_id,t.job_id]
    ) parent(id)
    WHERE parent.id IS NOT NULL
),
sources(trial_id) AS (
    SELECT trial_id FROM evidence
    UNION SELECT retry_of_trial_id FROM jobs JOIN job_submissions USING(job_id)
),
regrades AS (
    SELECT job_id, source_agent_job_id FROM sources
    JOIN job_submissions ON retry_of_trial_id = trial_id
),
watched_jobs(job_id) AS (
    SELECT job_id FROM jobs
    UNION SELECT job_id FROM regrades
    UNION SELECT source_agent_job_id FROM regrades WHERE source_agent_job_id IS NOT NULL
),
related(group_id) AS (
    SELECT group_id FROM runs UNION ({_SHARED})
),
named(task_id) AS (
    SELECT unnest(task_ids) FROM header
    UNION SELECT task_id FROM members
    UNION SELECT task_id FROM slots
    UNION SELECT task_id FROM related JOIN run_group_tasks USING(group_id)
    UNION SELECT task_id FROM watched_jobs JOIN job_submissions USING(job_id)
    UNION SELECT task_id FROM sources JOIN trials USING(trial_id)
    UNION SELECT task_id FROM custom_benchmark_tasks WHERE benchmark_id = :benchmark
),
versions(task_id) AS (
    SELECT task_id FROM named
    UNION SELECT v.task_id FROM named JOIN tasks n USING(task_id)
        JOIN tasks v ON (v.org,v.name) = (n.org,n.name)
),
inputs(kind, source_id) AS (
    SELECT 'user', md5(account_id)::uuid FROM accounts
    UNION ALL SELECT 'identity', md5(jsonb_build_array(provider, subject)::text)::uuid
        FROM accounts JOIN identities ON user_id = account_id
    UNION ALL SELECT 'board', board_id
        FROM analyze_group_stats WHERE benchmark_id = :benchmark
    UNION ALL SELECT 'board', board_id
        FROM analyze_judge_stats WHERE benchmark_id = :benchmark
    UNION ALL SELECT 'group', group_id FROM related
    UNION ALL SELECT 'slot', slot_id FROM slots
    UNION ALL SELECT 'job', job_id FROM watched_jobs
    UNION ALL SELECT 'organization', organization_id FROM owner_account
    UNION ALL SELECT 'organization', organization_id FROM related
        JOIN run_groups USING(group_id)
    UNION ALL SELECT 'organization', organization_id FROM watched_jobs
        JOIN job_submissions USING(job_id)
    UNION ALL SELECT 'organization', organization_id FROM versions
        JOIN tasks USING(task_id)
    UNION ALL SELECT 'trial', trial_id FROM sources
    UNION ALL SELECT 'trial', trial_id FROM regrades JOIN trials USING(job_id)
    UNION ALL SELECT 'task', task_id FROM versions
    UNION ALL SELECT 'task', parent_task_id FROM versions JOIN task_run_returns
        ON fork_task_id = task_id
    UNION ALL SELECT 'family', md5(jsonb_build_array(org, name)::text)::uuid
        FROM named JOIN tasks USING(task_id)
    UNION ALL SELECT 'benchmark', benchmark_id FROM versions
        JOIN custom_benchmark_tasks USING(task_id)
    UNION ALL SELECT 'benchmark', custom_benchmark_id FROM related
        JOIN run_groups USING(group_id)
)
SELECT DISTINCT kind, source_id FROM inputs WHERE source_id IS NOT NULL
""").bindparams(sa.bindparam("benchmark", type_=sa.Uuid))


async def round_inputs(session: AsyncSession, benchmark_id: UUID) -> set[Watch]:
    """List the endpoints whose changes can revoke or restore this answer."""
    rows = await session.execute(_INPUTS, {"benchmark": benchmark_id})
    return {(kind, source) for kind, source in rows}
