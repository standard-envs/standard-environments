"""The builder's `task_times`: measured run times of catalog tasks, from the runs every
signed-in account sees, pooled across each task's versions and forks."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import sqlalchemy as sa
from custom_benchmark_rounds_api_support import FINISHED, _group, _trial
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import (
    CustomBenchmark,
    JobSubmission,
    Task,
)
from ge_api.services.run_list_rows import store_runs
from ge_api.services.run_visibility import account_run_keys, audience_keys
from ge_api.services.score_projection import project_family
from ge_api.services.task_run_times import (
    RunTimes,
    build_bulk_task_run_times_query,
    bulk_task_run_times,
    spread,
)
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_OUTCOME_KEY,
)


async def _ran(
    session,
    benchmark: CustomBenchmark,
    task: Task,
    *,
    agent: float | None = None,
    wall: float = 900.0,
    failure: str | None = None,
    output_tokens: int | None = None,
    retry_of: UUID | None = None,
    void: bool = False,
) -> UUID:
    """One finished run of *task* in a launch of *benchmark*: Harbor's agent phase
    lasts *agent* seconds when given, the whole trial *wall* seconds."""
    group = await _group(session, benchmark, [task])
    tokens = None if output_tokens is None else (100, 0, output_tokens)
    job, trial = await _trial(
        session,
        group,
        task,
        seconds=wall,
        failed=failure is not None or void,
        tokens=tokens,
        retry_of=None
        if retry_of is None
        else await session.get(JobSubmission, retry_of),
    )
    job.failure_reason = failure
    if failure is not None:
        trial.harbor_payload = {**trial.harbor_payload, ATTEMPT_OUTCOME_KEY: "failed"}
    if agent is not None:
        started = FINISHED - timedelta(seconds=wall)
        trial.harbor_payload = {
            **trial.harbor_payload,
            "agent_execution": {
                "started_at": started.isoformat(),
                "finished_at": (started + timedelta(seconds=agent)).isoformat(),
            },
        }
    await session.flush()
    return job.job_id


async def _settle(session, jobs: list[UUID]) -> None:
    """Project each run's outcome and store its keys, as the run writers do."""
    families = await session.execute(
        sa.select(Task.org, Task.name)
        .join(JobSubmission, JobSubmission.task_id == Task.task_id)
        .where(JobSubmission.job_id.in_(jobs))
        .distinct()
    )
    for org, name in families.tuples():
        await project_family(session, org, name)
    await store_runs(session, jobs)


def test_spread_interpolates_as_postgres_does() -> None:
    """`percentile_cont` takes the value a fraction of the way between neighbours."""
    assert spread([100.0, 200.0, 300.0]) == (200.0, 280.0)
    assert spread([42.0]) == (42.0, 42.0)


def test_build_bulk_task_run_times_query_structure_and_audience_keys() -> None:
    """Bulk runtime SQL starts from visible trials with audience & root bounds."""
    pub_sql = str(
        build_bulk_task_run_times_query(audience_keys(None)).compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    si_sql = str(
        build_bulk_task_run_times_query(account_run_keys()).compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert "'audience:public'" in pub_sql
    assert "'audience:signed_in'" not in pub_sql
    assert "'bench:open'" not in pub_sql
    for key in ("'audience:public'", "'audience:signed_in'", "'bench:open'"):
        assert key in si_sql
    for sql in (pub_sql, si_sql):
        assert "visible_trials AS MATERIALIZED" in sql
        assert "ran_tasks AS MATERIALIZED" in sql
        assert "lineage_times AS MATERIALIZED" in sql
        assert "lineage_members" in sql
        assert "forked_from_digest IS NULL OR NOT (EXISTS" in sql
        assert "trial_agent_worked" in sql
        assert "trials.owner_only IS false" in sql
        assert "harbor_payload" not in sql
        assert "n_output_tokens" not in sql


async def test_bulk_task_run_times_filters_ids_and_prefers_agent_timing() -> None:
    """Bulk decode filters to requested IDs, prefers agent over wall, handles empty."""
    kept_agent, kept_wall, skipped_id, zero_id = (uuid4() for _ in range(4))
    rows = [
        (kept_agent, "org", "a", 3, 12.5, 20.0, 3, 50.0, 70.0),
        (kept_wall, "org", "b", 0, None, None, 2, 45.0, 60.0),
        (skipped_id, "org", "c", 1, 9.0, 9.0, 1, 15.0, 15.0),
        (zero_id, "org", "d", 0, None, None, 0, None, None),
    ]
    result = SimpleNamespace(tuples=lambda: rows)
    session = SimpleNamespace(execute=AsyncMock(return_value=result))

    # Empty task_ids or empty run_keys short-circuits without querying.
    assert await bulk_task_run_times(session, []) == {}  # type: ignore[arg-type]
    assert await bulk_task_run_times(session, [kept_agent], run_keys=()) == {}  # type: ignore[arg-type]
    session.execute.assert_not_awaited()

    filtered = await bulk_task_run_times(
        session,  # type: ignore[arg-type]
        [kept_agent, kept_wall, zero_id],
        run_keys=audience_keys(None),
    )
    assert filtered == {
        kept_agent: RunTimes(3, 12.5, 20.0, "agent", "org/a"),
        kept_wall: RunTimes(2, 45.0, 60.0, "whole_trial", "org/b"),
    }

    unfiltered = await bulk_task_run_times(session, run_keys=account_run_keys())  # type: ignore[arg-type]
    assert set(unfiltered) == {kept_agent, kept_wall, skipped_id}
