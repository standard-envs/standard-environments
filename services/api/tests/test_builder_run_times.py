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
        "task_times", {"task_ids": [str(origin.task_id), str(fork.task_id)]}
    )
    listed = await tools.call("task_times", {"benchmark": "RandomBench (Community)"})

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

    found = await _tools(session).call(
        "task_times", {"task_ids": [str(origin.task_id)]}
    )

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
    whole-trial time, which includes setup, under its own label."""
    timed, untimed = await _catalog(session, 2, name="bench", seed="t")
    _fork, holder = await _forked(session, timed)
    jobs = [
        await _ran(session, holder, timed, agent=120.0, wall=400.0),
        await _ran(session, holder, timed, wall=800.0),
        await _ran(session, holder, untimed, wall=700.0),
    ]
    await _settle(session, jobs)

    found = await _tools(session).call(
        "task_times", {"task_ids": [str(timed.task_id), str(untimed.task_id)]}
    )

    assert [
        (row["runs"], row["median_seconds"], row["timing"]) for row in found["items"]
    ] == [(1, 120.0, "agent"), (1, 700.0, "whole_trial")]


async def test_a_failure_counts_only_when_the_agent_worked(session, users) -> None:
    """A platform failure and an agent failure with no model output say nothing of the
    task's length; a timeout after real work does."""
    (task,) = await _catalog(session, 1, name="bench", seed="f")
    _fork, holder = await _forked(session, task)
    jobs = [
        await _ran(session, holder, task, agent=50.0, failure="runner_image_stale"),
        await _ran(session, holder, task, agent=5.0, failure="agent_no_model_calls"),
        await _ran(session, holder, task, wall=30.0, failure="task_image_build_failed"),
        await _ran(
            session,
            holder,
            task,
            agent=900.0,
            failure="agent_timeout",
            output_tokens=40,
        ),
    ]
    await _settle(session, jobs)

    found = await _tools(session).call("task_times", {"task_ids": [str(task.task_id)]})

    assert (found["items"][0]["runs"], found["items"][0]["median_seconds"]) == (
        1,
        900.0,
    )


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


async def test_a_newer_versions_runs_count_for_the_listed_one(session, users) -> None:
    """Every version of a task pools its runs: a run of an unlisted version 2 counts
    when the catalog's version 1 is asked about."""
    (first,) = await _catalog(session, 1, name="bench", seed="ver")
    second = await _version_two(session, first)
    _fork, holder = await _forked(session, first)
    jobs = [
        await _ran(session, holder, first, agent=100.0),
        await _ran(session, holder, second, agent=300.0),
    ]
    await _settle(session, jobs)

    found = await _tools(session).call("task_times", {"task_ids": [str(first.task_id)]})

    assert (found["items"][0]["runs"], found["items"][0]["median_seconds"]) == (
        2,
        200.0,
    )


async def test_benchmark_pages_follow_on_without_repeats_or_gaps(
    session, users, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Walking `next_offset` page by page gives the one-page ranking, the timed task
    first, with each task once and no continuation after the last page."""
    *idle, timed = await _catalog(session, 5, name="ledgers", seed="pg")
    _fork, holder = await _forked(session, timed)
    await _settle(session, [await _ran(session, holder, timed, agent=300.0)])
    tools = _tools(session)
    whole = await tools.call("task_times", {"benchmark": "ledgers"})
    monkeypatch.setattr(benchmark_builder_tools, "PAGE_SIZE", 2)

    pages, offset, offsets = [], 0, []
    while offset is not None:
        page = await tools.call(
            "task_times", {"benchmark": "ledgers", "offset": offset}
        )
        pages += [row["task_id"] for row in page["items"]]
        offset = page["next_offset"]
        offsets.append(offset)

    assert pages == [row["task_id"] for row in whole["items"]]
    assert pages[0] == str(timed.task_id) and len(set(pages)) == 5
    assert offsets == [2, 4, None]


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

    found = await _tools(session).call("task_times", {"benchmark": "ledgers"})

    median, p90 = spread([60.0, 2000.0])
    assert [row["task_id"] for row in found["items"]] == [
        str(long.task_id),
        str(short.task_id),
        str(idle.task_id),
    ]
    assert {
        key: found[key]
        for key in ("task_count", "tasks_with_runs", "timed_tasks", "runs")
    } == {"task_count": 3, "tasks_with_runs": 2, "timed_tasks": 2, "runs": 3}
    assert (found["median_seconds"], found["p90_seconds"]) == (
        round(median, 1),
        round(p90, 1),
    )
    assert found["next_offset"] is None


async def test_an_attempt_a_retry_replaced_does_not_count(session, users) -> None:
    """A timed-out attempt that a successful retry replaced is not a run of its own,
    as graded-run counts and lists already treat it (`replaced_by_retry`)."""
    (task,) = await _catalog(session, 1, name="bench", seed="r")
    _fork, holder = await _forked(session, task)
    first = await _ran(
        session, holder, task, agent=900.0, failure="agent_timeout", output_tokens=40
    )
    retry = await _ran(session, holder, task, agent=300.0, retry_of=first)
    await _settle(session, [first, retry])

    found = await _tools(session).call("task_times", {"task_ids": [str(task.task_id)]})

    assert (found["items"][0]["runs"], found["items"][0]["median_seconds"]) == (
        1,
        300.0,
    )


async def test_a_run_only_signed_in_accounts_see_counts(session, users) -> None:
    """A failed run launched from a private benchmark reaches signed-in accounts but no
    visitor, who sees only completed graded runs; the builder counts it."""
    (task,) = await _catalog(session, 1, name="bench", seed="s")
    _mine, private = await _forked(
        session, task, name="Mine", seed="m", owner=OWNER, visibility="private"
    )
    job = await _ran(
        session, private, task, agent=400.0, failure="agent_timeout", output_tokens=40
    )
    await _settle(session, [job])
    keys = set(
        await session.scalars(sa.select(RunListKey.key).where(RunListKey.job_id == job))
    )

    found = await _tools(session).call("task_times", {"task_ids": [str(task.task_id)]})

    assert "audience:signed_in" in keys
    assert not keys & {"audience:public", OPEN_BENCHMARK_KEY}
    assert (found["items"][0]["runs"], found["items"][0]["median_seconds"]) == (
        1,
        400.0,
    )


async def test_void_and_purged_runs_stay_out(session, users) -> None:
    """A void trial and a purged run say nothing of the task's length."""
    (task,) = await _catalog(session, 1, name="bench", seed="v")
    _fork, holder = await _forked(session, task)
    void = await _ran(session, holder, task, agent=50.0, void=True, output_tokens=40)
    purged = await _ran(session, holder, task, agent=60.0)
    kept = await _ran(session, holder, task, agent=700.0)
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == purged)
        .values(purged_at=datetime.now(UTC))
    )
    await _settle(session, [void, purged, kept])

    found = await _tools(session).call("task_times", {"task_ids": [str(task.task_id)]})

    assert (found["items"][0]["runs"], found["items"][0]["median_seconds"]) == (
        1,
        700.0,
    )


async def test_an_owner_only_trial_in_a_shared_run_stays_out(session, users) -> None:
    """Run keys are per job, but a trial kept to its owner stays hidden in a shared run,
    as run readers hide it, so its time is not counted."""
    (task,) = await _catalog(session, 1, name="bench", seed="h")
    _fork, holder = await _forked(session, task)
    shown = await _ran(session, holder, task, agent=100.0)
    hidden = await _ran(session, holder, task, agent=900.0)
    await session.execute(
        sa.update(Trial).where(Trial.job_id == hidden).values(owner_only=True)
    )
    await _settle(session, [shown, hidden])

    found = await _tools(session).call("task_times", {"task_ids": [str(task.task_id)]})

    assert (found["items"][0]["runs"], found["items"][0]["median_seconds"]) == (
        1,
        100.0,
    )


async def test_a_regraded_run_counts_once_with_its_agent_runs_time(
    session, users
) -> None:
    """A regrade replaces the grade, not the agent's work: the run counts once, timed
    by the trial its agent ran in, not by the grading trial that now holds the grade."""
    (task,) = await _catalog(session, 1, name="bench", seed="g")
    _fork, holder = await _forked(session, task)
    first = await _ran(session, holder, task, agent=500.0)
    original = await session.scalar(sa.select(Trial).where(Trial.job_id == first))
    group = await _group(session, holder, [task])
    regrade, _trial_row = await _regrade(
        session, group, task, original, reward=0.5, status="succeeded", at=FINISHED
    )
    await _settle(session, [first, regrade.job_id])

    found = await _tools(session).call("task_times", {"task_ids": [str(task.task_id)]})

    row = found["items"][0]
    assert (row["runs"], row["median_seconds"], row["timing"]) == (1, 500.0, "agent")


async def test_a_failed_regrade_leaves_its_run_counted_once(session, users) -> None:
    """A regrade that fails replaces nothing, so both trials stay authoritative; the
    run they share is still one run, timed once."""
    (task,) = await _catalog(session, 1, name="bench", seed="fr")
    _fork, holder = await _forked(session, task)
    first = await _ran(session, holder, task, agent=500.0, output_tokens=40)
    original = await session.scalar(sa.select(Trial).where(Trial.job_id == first))
    group = await _group(session, holder, [task])
    regrade, graded = await _regrade(
        session, group, task, original, reward=None, status="failed", at=FINISHED
    )
    regrade.failure_reason = "verifier_not_scored"
    graded.harbor_payload = {**graded.harbor_payload, ATTEMPT_OUTCOME_KEY: "failed"}
    await session.flush()
    await _settle(session, [first, regrade.job_id])

    found = await _tools(session).call("task_times", {"task_ids": [str(task.task_id)]})

    row = found["items"][0]
    assert (row["runs"], row["median_seconds"]) == (1, 500.0)


async def test_a_failed_regrade_on_another_version_counts_its_run_once(
    session, users
) -> None:
    """A regrade graded against a newer version still regrades one run, so the pair
    counts once wherever each outcome's task id points."""
    (task,) = await _catalog(session, 1, name="bench", seed="fv")
    newer = await _version_two(session, task)
    _fork, holder = await _forked(session, task)
    first = await _ran(session, holder, task, agent=500.0, output_tokens=40)
    original = await session.scalar(sa.select(Trial).where(Trial.job_id == first))
    group = await _group(session, holder, [newer])
    regrade, graded = await _regrade(
        session, group, newer, original, reward=None, status="failed", at=FINISHED
    )
    regrade.failure_reason = "verifier_not_scored"
    graded.harbor_payload = {**graded.harbor_payload, ATTEMPT_OUTCOME_KEY: "failed"}
    await session.flush()
    await _settle(session, [first, regrade.job_id])

    found = await _tools(session).call("task_times", {"task_ids": [str(task.task_id)]})

    row = found["items"][0]
    assert (row["runs"], row["median_seconds"]) == (1, 500.0)


async def test_a_purged_run_stays_out_though_its_regrade_survives(
    session, users
) -> None:
    """The time is the purged run's own, so its regrade does not bring it back."""
    (task,) = await _catalog(session, 1, name="bench", seed="pr")
    _fork, holder = await _forked(session, task)
    first = await _ran(session, holder, task, agent=500.0)
    original = await session.scalar(sa.select(Trial).where(Trial.job_id == first))
    group = await _group(session, holder, [task])
    regrade, _graded = await _regrade(
        session, group, task, original, reward=0.5, status="succeeded", at=FINISHED
    )
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == first)
        .values(purged_at=datetime.now(UTC))
    )
    await _settle(session, [first, regrade.job_id])

    found = await _tools(session).call("task_times", {"task_ids": [str(task.task_id)]})

    assert (found["items"][0]["runs"], found["items"][0]["timing"]) == (0, None)


async def test_a_no_answer_counts_only_after_real_work(session, users) -> None:
    """A scored no-answer with no model output is left out, as scoring leaves it out;
    one after real work counts, like any failure that shows the task's length."""
    (task,) = await _catalog(session, 1, name="bench", seed="na")
    _fork, holder = await _forked(session, task)
    idle = await _ran(session, holder, task, agent=5.0)
    worked = await _ran(session, holder, task, agent=800.0, output_tokens=40)
    for job in (idle, worked):
        trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job))
        trial.harbor_payload = {**trial.harbor_payload, SCORE_REASON_KEY: NO_ANSWER}
    await session.flush()
    await _settle(session, [idle, worked])

    found = await _tools(session).call("task_times", {"task_ids": [str(task.task_id)]})

    assert (found["items"][0]["runs"], found["items"][0]["median_seconds"]) == (
        1,
        800.0,
    )


async def test_a_partial_agent_time_gives_way_to_the_whole_trial(
    session, users
) -> None:
    """An agent time missing a step's timing is stored incomplete, so the task is timed
    by its whole trial and never ranked short on a partial figure."""
    (task,) = await _catalog(session, 1, name="bench", seed="pt")
    _fork, holder = await _forked(session, task)
    job = await _ran(session, holder, task, agent=30.0, wall=700.0)
    await _settle(session, [job])
    await session.execute(
        sa.update(TrialMetricValue)
        .where(
            TrialMetricValue.trial_id
            == sa.select(Trial.trial_id).where(Trial.job_id == job).scalar_subquery(),
            TrialMetricValue.metric_key == "agent_execution_seconds",
        )
        .values(complete=False)
    )

    found = await _tools(session).call("task_times", {"task_ids": [str(task.task_id)]})

    row = found["items"][0]
    assert (row["runs"], row["median_seconds"], row["timing"]) == (
        1,
        700.0,
        "whole_trial",
    )


async def test_agent_timed_tasks_lead_and_alone_make_the_figures(
    session, users
) -> None:
    """Whole-trial time is not compared with agent time: agent-timed tasks list first,
    and the benchmark's figures name how many tasks they come from."""
    timed, untimed = await _catalog(session, 2, name="ledgers", seed="k")
    _fork, holder = await _forked(session, timed)
    jobs = [
        await _ran(session, holder, timed, agent=600.0, wall=700.0),
        await _ran(session, holder, untimed, wall=800.0),
    ]
    await _settle(session, jobs)

    found = await _tools(session).call("task_times", {"benchmark": "ledgers"})

    assert [row["task_id"] for row in found["items"]] == [
        str(timed.task_id),
        str(untimed.task_id),
    ]
    assert {
        key: found[key]
        for key in ("tasks_with_runs", "timed_tasks", "runs", "median_seconds")
    } == {"tasks_with_runs": 2, "timed_tasks": 1, "runs": 1, "median_seconds": 600.0}


async def test_members_sharing_an_origin_count_its_runs_once(session, users) -> None:
    """Two members forked from one task pool the same runs, so the benchmark counts
    them, and weighs their median, once."""
    (origin,) = await _catalog(session, 1, name="bench", seed="d")
    first, second = await community(session, 2, forked_from=origin.digest)
    holder = await _benchmark_of(session, first)
    await _settle(session, [await _ran(session, holder, origin, agent=100.0)])

    found = await _tools(session).call(
        "task_times", {"benchmark": "RandomBench (Community)"}
    )

    assert [row["runs"] for row in found["items"]] == [1, 1]
    assert {key: found[key] for key in ("tasks_with_runs", "timed_tasks", "runs")} == {
        "tasks_with_runs": 2,
        "timed_tasks": 1,
        "runs": 1,
    }
    assert {row["task_id"] for row in found["items"]} == {
        str(first.task_id),
        str(second.task_id),
    }


def test_spread_interpolates_as_postgres_does() -> None:
    """`percentile_cont` takes the value a fraction of the way between neighbours."""
    assert spread([100.0, 200.0, 300.0]) == (200.0, 280.0)
    assert spread([42.0]) == (42.0, 42.0)


async def test_a_task_outside_the_catalog_is_named_and_not_timed(
    session, users
) -> None:
    """An id no search could return comes back as not in the catalog."""
    stranger = uuid4()

    found = await _tools(session).call("task_times", {"task_ids": [str(stranger)]})

    assert (found["items"], found["not_in_catalog"]) == ([], [str(stranger)])


@pytest.mark.parametrize(
    ("arguments", "status"),
    [
        ({}, 422),
        ({"task_ids": [str(uuid4())], "benchmark": "ledgers"}, 422),
        ({"benchmark": "nowhere"}, 404),
        ({"task_ids": [str(uuid4())], "offset": 25}, 422),
    ],
)
async def test_run_times_needs_one_known_subject(session, arguments, status) -> None:
    """Neither or both of `task_ids` and `benchmark` is refused, as is a benchmark no
    search knows and an `offset` beside `task_ids`, which lists every task asked for."""
    with pytest.raises(HTTPException) as refused:
        await _tools(session).call("task_times", arguments)

    assert refused.value.status_code == status
