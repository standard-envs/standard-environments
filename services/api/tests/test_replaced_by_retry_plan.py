"""`replaced_by_retry` is the superseded-run rule graded counts and run lists share.
These tests check which runs it leaves out and that it scans the superseded ids once."""

import sqlalchemy as sa
from catalog_query_work_support import _plan_nodes
from custom_benchmark_leaderboard_support import _launch
from custom_benchmark_rounds_api_support import _benchmark, _replaced_slot, _trial
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import JobSubmission, RunGroupAttemptInitialJob, Trial
from ge_api.services.agent_receipts import replaced_by_retry
from ge_api.services.run_list_rows import _facts

#: Enough three-retry chains that the closure's estimate (75 rows a chain) outgrows a
#: 64kB hash.
CHAINS, RETRIES = 60, 3


async def test_superseded_runs_and_their_regrades_are_not_graded(session, users):
    """A run a retry replaced, a replaced group slot's launch and a regrade of that
    launch are left out of graded runs; the retry and the replacement stay in."""
    benchmark, tasks = await _benchmark(session, 2)
    group = await _launch(session, benchmark, tasks, tasks)
    parent, _ = await _trial(session, group, tasks[0])
    retry, _ = await _trial(session, group, tasks[0], retry_of=parent)
    replacement = await _replaced_slot(session, group, tasks[1], errored=True)
    launch = await session.scalar(
        sa.select(RunGroupAttemptInitialJob.job_id).where(
            RunGroupAttemptInitialJob.task_id == tasks[1].task_id
        )
    )
    errored = await session.scalar(sa.select(Trial).where(Trial.job_id == launch))
    # As `retry_grading_job` writes a regrade of the launch's errored trial.
    regrade, _ = await _trial(session, group, tasks[1], member=False, reward=0.0)
    regrade.retry_of_trial_id = errored.trial_id
    regrade.source_agent_job_id = launch
    await session.flush()
    jobs = {
        "parent": parent.job_id,
        "retry": retry.job_id,
        "launch": launch,
        "replacement": replacement.job_id,
        "regrade": regrade.job_id,
    }
    facts = {
        row.job_id: row.graded
        for row in await session.execute(_facts([*jobs.values()]))
    }
    kept = set(
        await session.scalars(
            sa.select(JobSubmission.job_id).where(~replaced_by_retry())
        )
    )

    assert {name: facts[job] for name, job in jobs.items()} == {
        "parent": False,
        "retry": True,
        "launch": False,
        "replacement": True,
        "regrade": False,
    }
    assert {name for name, job in jobs.items() if job in kept} == {
        "retry",
        "replacement",
    }


async def test_superseded_runs_are_matched_once_however_large_the_estimate(
    session, users
):
    """The planner overestimates the retry closure about 40 times; the rule must still
    hash it once, since rescanning it for each run took over 10 s at 23,763 runs."""
    benchmark, tasks = await _benchmark(session, CHAINS)
    group = await _launch(session, benchmark, tasks, tasks)
    for task in tasks:
        job, _ = await _trial(session, group, task, failed=True)
        for _ in range(RETRIES - 1):
            job, _ = await _trial(session, group, task, failed=True, retry_of=job)
        await _trial(session, group, task, retry_of=job)
    await session.flush()
    await session.execute(
        sa.text("ANALYZE job_submissions, trials, run_group_attempt_executions")
    )
    # Set the smallest hash memory Postgres allows, so a small estimate overflows it.
    await session.execute(sa.text("SET LOCAL work_mem = '64kB'"))
    await session.execute(sa.text("SET LOCAL hash_mem_multiplier = 1"))
    kept = (
        sa.select(sa.func.count())
        .select_from(JobSubmission)
        .where(~replaced_by_retry())
    )
    sql = kept.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    plan = (await session.scalar(sa.text(f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}")))[0][
        "Plan"
    ]
    scans = [
        node
        for node in _plan_nodes(plan)
        if node["Node Type"] == "CTE Scan"
        and node.get("CTE Name") == "superseded_agent_jobs"
    ]

    found = [
        (node["Plan Rows"], node["Actual Rows"], node["Actual Loops"]) for node in scans
    ]
    # Postgres hashes the IN test only if rows x (width + 24 bytes) fit hash memory, so
    # an estimate that fits would let the unfixed rule pass here too.
    assert all(n["Plan Rows"] * (n["Plan Width"] + 24) > 64 * 1024 for n in scans), (
        found
    )
    assert [node["Actual Loops"] for node in scans] == [1], found
    assert await session.scalar(kept) == CHAINS
