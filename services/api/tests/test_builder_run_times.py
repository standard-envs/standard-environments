"""The builder's `run_times`: measured run times of catalog tasks, from the runs every
signed-in account sees, pooled across each task's versions and forks."""

from __future__ import annotations

from datetime import timedelta
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from test_benchmark_builder_tools import _tools
from test_custom_benchmark_rounds_api import FINISHED, OWNER, _group, _trial
from test_task_catalog_search import _catalog, community

from ge_api.db.tables import CustomBenchmark, CustomBenchmarkTask, JobSubmission, Task
from ge_api.services.run_list_rows import store_runs
from ge_api.services.score_projection import project_family
from ge_api.services.task_run_times import spread
from ge_core.harbor.attempt_outcome import ATTEMPT_OUTCOME_KEY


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
) -> UUID:
    """One finished run of *task* in a launch of *benchmark*: Harbor's agent phase
    lasts *agent* seconds when given, and the whole trial *wall* seconds."""
    group = await _group(session, benchmark, [task])
    job, trial = await _trial(
        session, group, task, seconds=wall, failed=failure is not None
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


async def test_a_forks_runs_count_toward_its_origin_and_its_community_member(
    session, users
) -> None:
    """Runs of the origin and of a published member forked from it pool under both,
    and the Community benchmark is asked for by its label."""
    (origin,) = await _catalog(session, 1, name="bench", seed="o")
    fork, published = await _forked(session, origin)
    _mine, private = await _forked(
        session, origin, name="Mine", seed="m", owner=OWNER, visibility="private"
    )
    jobs = [
        await _ran(session, published, fork, agent=100.0),
        await _ran(session, published, fork, agent=300.0),
        await _ran(session, private, origin, agent=200.0),
    ]
    await _settle(session, jobs)
    tools = _tools(session)

    found = await tools.call(
        "run_times", {"task_ids": [str(origin.task_id), str(fork.task_id)]}
    )
    listed = await tools.call("run_times", {"benchmark": "RandomBench (Community)"})

    figures = {
        "runs": 3,
        "median_seconds": 200.0,
        "p90_seconds": 280.0,
        "timing": "agent",
    }
    assert [
        {key: row[key] for key in figures} | {"task_id": row["task_id"]}
        for row in found["items"]
    ] == [
        {**figures, "task_id": str(origin.task_id)},
        {**figures, "task_id": str(fork.task_id)},
    ]
    assert found["not_in_catalog"] == []
    assert (listed["task_count"], listed["tasks_with_runs"]) == (1, 1)
    assert listed["items"][0]["task_id"] == str(fork.task_id)


async def test_a_run_no_signed_in_account_sees_does_not_count(session, users) -> None:
    """A private fork's run in its owner's unpublished benchmark stays out, so the
    origin says it has no runs instead of a guessed figure."""
    (origin,) = await _catalog(session, 1, name="bench", seed="p")
    origin.declared_agent_timeout_sec = 600.0
    fork, private = await _forked(
        session, origin, name="Mine", seed="m", owner=OWNER, visibility="private"
    )
    await _settle(session, [await _ran(session, private, fork, agent=500.0)])

    found = await _tools(session).call("run_times", {"task_ids": [str(origin.task_id)]})

    assert found["items"] == [
        {
            "task_id": str(origin.task_id),
            "name": origin.qualified_name,
            "declared_agent_timeout_sec": 600.0,
            "runs": 0,
            "median_seconds": None,
            "p90_seconds": None,
            "timing": None,
        }
    ]


async def test_agent_time_is_read_first_and_whole_trial_time_is_the_labelled_fallback(
    session, users
) -> None:
    """A task with an agent-timed run reports agent time only; one with none reports
    whole-trial time, which includes setup and grading, under its own label."""
    timed, untimed = await _catalog(session, 2, name="bench", seed="t")
    _fork, holder = await _forked(session, timed)
    jobs = [
        await _ran(session, holder, timed, agent=120.0, wall=400.0),
        await _ran(session, holder, timed, wall=800.0),
        await _ran(session, holder, untimed, wall=700.0),
    ]
    await _settle(session, jobs)

    found = await _tools(session).call(
        "run_times", {"task_ids": [str(timed.task_id), str(untimed.task_id)]}
    )

    assert [
        (row["runs"], row["median_seconds"], row["timing"]) for row in found["items"]
    ] == [(1, 120.0, "agent"), (1, 700.0, "whole_trial")]


async def test_a_platform_failure_stays_out_and_an_agent_failure_counts(
    session, users
) -> None:
    """A run the platform broke says nothing of the task's length; one the agent
    failed, a timeout included, does."""
    (task,) = await _catalog(session, 1, name="bench", seed="f")
    _fork, holder = await _forked(session, task)
    jobs = [
        await _ran(session, holder, task, agent=50.0, failure="runner_image_stale"),
        await _ran(session, holder, task, agent=900.0, failure="agent_timeout"),
    ]
    await _settle(session, jobs)

    found = await _tools(session).call("run_times", {"task_ids": [str(task.task_id)]})

    assert (found["items"][0]["runs"], found["items"][0]["median_seconds"]) == (
        1,
        900.0,
    )


async def test_a_benchmark_lists_its_tasks_longest_first(session, users) -> None:
    """Tasks with runs come longest first and the rest after them; the benchmark's
    own figures spread its tasks' medians."""
    short, long, idle = await _catalog(session, 3, name="ledgers", seed="b")
    _fork, holder = await _forked(session, short)
    jobs = [
        await _ran(session, holder, short, agent=60.0),
        await _ran(session, holder, long, agent=1800.0),
        await _ran(session, holder, long, agent=2200.0),
    ]
    await _settle(session, jobs)

    found = await _tools(session).call("run_times", {"benchmark": "ledgers"})

    median, p90 = spread([60.0, 2000.0])
    assert [row["task_id"] for row in found["items"]] == [
        str(long.task_id),
        str(short.task_id),
        str(idle.task_id),
    ]
    assert {key: found[key] for key in ("task_count", "tasks_with_runs", "runs")} == {
        "task_count": 3,
        "tasks_with_runs": 2,
        "runs": 3,
    }
    assert (found["median_seconds"], found["p90_seconds"]) == (
        round(median, 1),
        round(p90, 1),
    )
    assert found["next_offset"] is None


def test_spread_interpolates_as_postgres_does() -> None:
    """`percentile_cont` takes the value a fraction of the way between neighbours."""
    assert spread([100.0, 200.0, 300.0]) == (200.0, 280.0)
    assert spread([42.0]) == (42.0, 42.0)


async def test_a_task_outside_the_catalog_is_named_and_not_timed(
    session, users
) -> None:
    """An id no search could return comes back as not in the catalog."""
    stranger = uuid4()

    found = await _tools(session).call("run_times", {"task_ids": [str(stranger)]})

    assert (found["items"], found["not_in_catalog"]) == ([], [str(stranger)])


@pytest.mark.parametrize(
    ("arguments", "status"),
    [
        ({}, 422),
        ({"task_ids": [str(uuid4())], "benchmark": "ledgers"}, 422),
        ({"benchmark": "nowhere"}, 404),
    ],
)
async def test_run_times_needs_one_known_subject(session, arguments, status) -> None:
    """Neither or both of `task_ids` and `benchmark` is refused, as is a benchmark no
    search knows."""
    with pytest.raises(HTTPException) as refused:
        await _tools(session).call("run_times", arguments)

    assert refused.value.status_code == status
