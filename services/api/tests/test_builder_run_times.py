"""The builder's `task_times`: measured run times of catalog tasks, from the runs every
signed-in account sees, pooled across each task's versions and forks."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import FINISHED, OWNER, _group, _trial
from fastapi import HTTPException
from test_benchmark_builder_tools import _tools
from test_score_projection import _regrade
from test_task_catalog_search import _catalog, community

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    JobSubmission,
    RunListKey,
    Task,
    Trial,
    TrialMetricValue,
)
from ge_api.services import benchmark_builder_tools
from ge_api.services.run_list_rows import store_runs
from ge_api.services.run_visibility import OPEN_BENCHMARK_KEY
from ge_api.services.score_projection import project_family
from ge_api.services.task_run_times import spread
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_OUTCOME_KEY,
    NO_ANSWER,
    SCORE_REASON_KEY,
)


async def _benchmark_of(session, task: Task) -> CustomBenchmark:
    """The Community benchmark *task* is a member of."""
    return await session.scalar(
        sa.select(CustomBenchmark)
        .join(CustomBenchmarkTask)
        .where(CustomBenchmarkTask.task_id == task.task_id)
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


async def _forked(
    session, origin: Task, **community_args
) -> tuple[Task, CustomBenchmark]:
    """A Community benchmark member forked from *origin*, and its benchmark."""
    (fork,) = await community(session, 1, forked_from=origin.digest, **community_args)
    return fork, await _benchmark_of(session, fork)










async def _version_two(session, first: Task) -> Task:
    """A stored version 2 of *first*, outside the catalog the tests ask about."""
    second = Task(
        org=first.org,
        name=first.name,
        version=2,
        digest=first.digest[:-4] + "beef",
        archive_digest=first.archive_digest[:-4] + "beef",
        contributor_id=first.contributor_id,
        title=first.title,
        domain=first.domain,
        state=first.state,
        provenance=first.provenance,
    )
    second.visibility = first.visibility
    session.add(second)
    await session.flush()
    return second
































def test_spread_interpolates_as_postgres_does() -> None:
    """`percentile_cont` takes the value a fraction of the way between neighbours."""
    assert spread([100.0, 200.0, 300.0]) == (200.0, 280.0)
    assert spread([42.0]) == (42.0, 42.0)




