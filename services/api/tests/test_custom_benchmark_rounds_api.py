"""`GET /custom-benchmarks/{id}/rounds`: a private benchmark's scores per run group.

Rows are built the way production writes them: a run group with `run_group_tasks`
and one initial `run_group_jobs` row per job (services/run_groups.py:858-890), agent
retries as extra jobs that are NOT group members (services/jobs.py:1492), trials
carrying the `evaluation_config` document `evaluation_config()` stores and the token
totals `results.py::_token_cost_totals` produces (input includes cache; None is
"not reported", 0 is "measured zero"), and a scored timeout flagged by
`_ge_timeout_zero` (results.py:1542).
"""

from __future__ import annotations

import hashlib
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    Analysis,
    AnalyzeGroupStats,
    AnalyzeModelStats,
    CompletedRound,
    CustomBenchmark,
    CustomBenchmarkTask,
    DraftRevision,
    Job,
    JobSubmission,
    LeaderboardGroup,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptInitialJob,
    RunGroupAttemptSlot,
    RunGroupJob,
    RunGroupSampleOrdinal,
    RunGroupTarget,
    RunGroupTask,
    RunGroupTaskRevision,
    ScoreRefreshQueue,
    StoredBenchmarkRoundRow,
    StoredBenchmarkRounds,
    Task,
    TaskDraft,
    Trial,
    TrialReward,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services import analyze_parts
from ge_api.services.analyze_rebuild import REBUILD_KEY
from ge_api.services.analyze_stats import mark_family_boards, rebuild_benchmark
from ge_api.services.completed_rounds import round_members
from ge_api.services.custom_benchmark_run_scores import (
    custom_benchmark_rounds,
    private_group_scope,
)
from ge_api.services.dataset_leaderboard import community_scope, eligible_round_trials
from ge_api.services.group_owners import benchmark_owner
from ge_api.services.run_group_settlement import unsettled
from ge_api.testing import (
    as_user,
    drain_score_queue,
    statement_log,
    status_read_first,
    worker_sessions,
)
from ge_core.harbor.attempt_outcome import TIMEOUT_ZERO_KEY
from ge_core.models.market import CredentialSource
from ge_core.models.trial import CostMeasurementSource, RewardStatus
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

OWNER = "dev-contributor"
STRANGER = "dev-reviewer"
ADMIN = "dev-admin"
READ_SHARE = "dev-lab"
PAGE = {"limit": 500}
FINISHED = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)


def _digest(seed: str) -> str:
    """A well-formed sha256 digest derived from `seed`."""
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


async def _benchmark(session, count: int = 3) -> tuple[CustomBenchmark, list[Task]]:
    """An owner's benchmark over `count` pinned tasks."""
    benchmark = CustomBenchmark(
        owner_id=OWNER,
        name=f"rounds-{uuid4().hex}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(benchmark)
    await session.flush()
    tasks = [
        Task(
            org=OWNER,
            name=f"t-{uuid4().hex}",
            version=1,
            digest=_digest(f"task-{uuid4()}"),
            archive_digest=_digest(f"archive-{uuid4()}"),
            contributor_id=OWNER,
            title=f"Task {index}",
        )
        for index in range(count)
    ]
    session.add_all(tasks)
    await session.flush()
    session.add_all(
        CustomBenchmarkTask(
            benchmark_id=benchmark.benchmark_id,
            ordinal=index,
            task_id=task.task_id,
            task_digest=task.digest,
        )
        for index, task in enumerate(tasks)
    )
    await session.flush()
    return benchmark, tasks


async def _group(
    session,
    benchmark: CustomBenchmark,
    tasks: list[Task],
    *,
    targets: int = 1,
    attempts: int = 1,
    submitted_by: str = OWNER,
) -> RunGroup:
    """A run group over `tasks`, with the pinned `run_group_tasks` rows."""
    group = RunGroup(
        custom_benchmark_id=benchmark.benchmark_id,
        dataset_manifest_digest=_digest("manifest"),
        submitted_by=submitted_by,
        idempotency_key=uuid4().hex,
        request_digest=_digest(f"request-{uuid4()}"),
        task_set_digest=_digest("set"),
        n_attempts=attempts,
        selected_task_count=len(tasks),
        target_count=targets,
        retry_max_retries=0,
        retry_spend_ceiling_usd=Decimal(0),
        planned_trial_count=len(tasks) * targets * attempts,
        environment="docker",
    )
    session.add(group)
    await session.flush()
    session.add_all(
        RunGroupTask(
            group_id=group.group_id,
            ordinal=index,
            task_id=task.task_id,
            task_digest=task.digest,
            archive_digest=task.archive_digest,
        )
        for index, task in enumerate(tasks)
    )
    await session.flush()
    return group


def _configuration(label: str, digest_seed: str | None = None) -> dict:
    """The stored `evaluation_config` document of a hosted run (judge included)."""
    return {
        "model_provider": "openai",
        "model_name": label,
        "harness": "codex",
        "harness_version": "1.0.0",
        "reasoning_effort": "high",
        "agent_options": {},
        "credential_source": CredentialSource.OWNER_KEYS.value,
        "environment": {"type": "docker", "source_build": False},
        "judge": {
            "backend": "task_default",
            "model": "task_default",
            "effort": "provider_default",
            "credential_source": CredentialSource.OWNER_KEYS.value,
            "credential_provider": "openai",
        },
    }


async def _trial(
    session,
    group: RunGroup,
    task: Task,
    *,
    model: str = "model-a",
    reward: float | None = 1.0,
    cost: float | None = None,
    tokens: tuple[int, int, int] | None = None,
    seconds: float = 60.0,
    timeout_zero: bool = False,
    failed: bool = False,
    configured: bool = True,
    retry_of: JobSubmission | None = None,
    member: bool = True,
    submitted_by: str = OWNER,
    finished_at: datetime = FINISHED,
    digest: str | None = None,
) -> tuple[JobSubmission, Trial]:
    """One job and its one trial; `reward` None leaves the trial ungraded, and
    `digest` is the Harbor digest that ran when it is not the task's own."""
    job = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=submitted_by,
        task_id=task.task_id,
        status=RunStatus.FAILED if failed else RunStatus.SUCCEEDED,
        harbor_job_config={},
        estimated_usd=None,
        retry_of_job_id=retry_of.job_id if retry_of is not None else None,
    )
    session.add(job)
    await session.flush()
    session.add(
        Job(
            job_id=job.job_id, n_total_trials=1, n_completed_trials=1, harbor_payload={}
        )
    )
    if member:
        session.add(
            RunGroupJob(
                group_id=group.group_id, task_id=task.task_id, job_id=job.job_id
            )
        )
    payload: dict = {"_ge_evidence_authority": "batch_attested"}
    if timeout_zero:
        payload[TIMEOUT_ZERO_KEY] = True
    n_input, n_cache, n_output = tokens if tokens is not None else (None, None, None)
    trial = Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        trial_name=f"trial-{uuid4().hex[:8]}",
        started_at=finished_at - timedelta(seconds=seconds),
        finished_at=finished_at,
        task_id=task.task_id,
        task_name=task.name,
        task_digest=digest or task.digest,
        agent_name="codex",
        model_name=model,
        model_provider="openai",
        evaluation_config=_configuration(model) if configured else None,
        evaluation_config_digest=_digest(f"config-{model}") if configured else None,
        exception_type="RuntimeError" if failed else None,
        n_input_tokens=n_input,
        n_cache_tokens=n_cache,
        n_output_tokens=n_output,
        cost_usd=cost,
        cost_measurement_source=(
            CostMeasurementSource.HARBOR_CONTEXT if cost is not None else None
        ),
        submitted_by=submitted_by,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload=payload,
    )
    session.add(trial)
    await session.flush()
    if reward is not None and not failed:
        session.add(
            TrialReward(
                trial_id=trial.trial_id,
                dimension="reward",
                value=reward,
                status=RewardStatus.SCORED,
            )
        )
        await session.flush()
    return job, trial


async def _replaced_slot(
    session,
    group: RunGroup,
    task: Task,
    *,
    failures: int = 1,
    errored: bool = False,
    **trial,
) -> Trial:
    """A slot whose first `failures` executions failed (with an errored trial when
    `errored`) and whose next replacement is graded, as the retry service writes it."""

    async def failed(member: bool) -> JobSubmission:
        """One failed execution; only the launch is a `run_group_jobs` member."""
        if errored:
            job, _ = await _trial(session, group, task, failed=True, member=member)
            return job
        job = JobSubmission(
            job_id=uuid4(),
            kind="harbor_run",
            submitted_by=group.submitted_by,
            task_id=task.task_id,
            status=RunStatus.FAILED,
            harbor_job_config={},
            estimated_usd=None,
        )
        session.add(job)
        await session.flush()
        if member:
            session.add(
                RunGroupJob(
                    group_id=group.group_id, task_id=task.task_id, job_id=job.job_id
                )
            )
        return job

    launch = await failed(member=True)
    if await session.get(RunGroupTarget, (group.group_id, 0)) is None:
        session.add(
            RunGroupTarget(
                group_id=group.group_id, ordinal=0, harness="codex", model_name="m"
            )
        )
        session.add(
            RunGroupSampleOrdinal(
                group_id=group.group_id, sample_ordinal=0, n_attempts=group.n_attempts
            )
        )
    await session.flush()
    slot = RunGroupAttemptSlot(
        slot_id=uuid4(),
        group_id=group.group_id,
        task_id=task.task_id,
        target_ordinal=0,
        sample_ordinal=0,
    )
    session.add(slot)
    await session.flush()
    ids = dict(slot_id=slot.slot_id, group_id=group.group_id, task_id=task.task_id)
    session.add(RunGroupAttemptInitialJob(**ids, job_id=launch.job_id))
    session.add(RunGroupAttemptExecution(**ids, attempt_number=0, job_id=launch.job_id))
    await session.flush()
    current = RunGroupAttemptCurrentExecution(
        slot_id=slot.slot_id, attempt_number=0, job_id=launch.job_id
    )
    session.add(current)
    await session.flush()
    previous, graded = launch, None
    # A replacement carries no retry_of_job_id and no run_group_jobs row.
    for attempt in range(1, failures + 1):
        if attempt < failures:
            job = await failed(member=False)
        else:
            job, graded = await _trial(session, group, task, member=False, **trial)
        session.add(
            RunGroupAttemptExecution(
                **ids,
                attempt_number=attempt,
                job_id=job.job_id,
                predecessor_attempt_number=attempt - 1,
                predecessor_job_id=previous.job_id,
            )
        )
        await session.flush()
        current.attempt_number, current.job_id = attempt, job.job_id
        await session.flush()
        previous = job
    assert graded is not None
    return graded


async def _running_current(
    session, group: RunGroup, task: Task, launch: JobSubmission
) -> None:
    """Leave the scored launch on attempt 0 and a RUNNING job as the current one."""
    if await session.get(RunGroupTarget, (group.group_id, 0)) is None:
        session.add(
            RunGroupTarget(
                group_id=group.group_id, ordinal=0, harness="codex", model_name="m"
            )
        )
        session.add(
            RunGroupSampleOrdinal(
                group_id=group.group_id, sample_ordinal=0, n_attempts=group.n_attempts
            )
        )
    await session.flush()
    slot = RunGroupAttemptSlot(
        slot_id=uuid4(),
        group_id=group.group_id,
        task_id=task.task_id,
        target_ordinal=0,
        sample_ordinal=0,
    )
    session.add(slot)
    await session.flush()
    ids = dict(slot_id=slot.slot_id, group_id=group.group_id, task_id=task.task_id)
    session.add(RunGroupAttemptInitialJob(**ids, job_id=launch.job_id))
    session.add(RunGroupAttemptExecution(**ids, attempt_number=0, job_id=launch.job_id))
    await session.flush()
    running = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=group.submitted_by,
        task_id=task.task_id,
        status=RunStatus.RUNNING,
        harbor_job_config={},
        estimated_usd=None,
    )
    session.add(running)
    await session.flush()
    session.add(
        RunGroupAttemptExecution(
            **ids,
            attempt_number=1,
            job_id=running.job_id,
            predecessor_attempt_number=0,
            predecessor_job_id=launch.job_id,
        )
    )
    await session.flush()
    session.add(
        RunGroupAttemptCurrentExecution(
            slot_id=slot.slot_id, attempt_number=1, job_id=running.job_id
        )
    )
    await session.flush()


async def _slot_revision(session, group: RunGroup, task: Task) -> str:
    """A draft revision of `task` that `group` ran in its slot, recorded as
    `run_groups.finalize_run_group` records it; returns its Harbor digest."""
    draft_id, revision_id = uuid4(), uuid4()
    revision = DraftRevision(
        revision_id=revision_id,
        draft_id=draft_id,
        parent_revision_id=None,
        sequence=1,
        manifest_digest=_digest(f"draft-archive-{uuid4()}"),
        harbor_digest=_digest(f"draft-{uuid4()}"),
        created_by=OWNER,
    )
    session.add_all(
        [
            TaskDraft(
                draft_id=draft_id,
                contributor_id=OWNER,
                org=task.org,
                name=task.name,
                base_task_id=task.task_id,
                current_revision_id=revision_id,
            ),
            revision,
        ]
    )
    await session.flush()
    session.add(
        RunGroupTaskRevision(
            group_id=group.group_id,
            task_id=task.task_id,
            draft_id=draft_id,
            revision_id=revision_id,
            revision_digest=revision.harbor_digest,
            manifest_digest=revision.manifest_digest,
        )
    )
    await session.flush()
    return revision.harbor_digest


async def _rounds(client, benchmark: CustomBenchmark, user: str = OWNER, **params):
    """GET the rounds page as `user`."""
    return await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/rounds",
        params=params,
        headers=as_user(user),
    )


async def test_one_row_per_target_with_mean_best_and_full_marks(
    client, session, users
) -> None:
    """Each target is one row with its mean score, best grade and full-marks tasks."""
    benchmark, tasks = await _benchmark(session)
    group = await _group(session, benchmark, tasks, targets=2)
    for task, reward in zip(tasks, (1.0, 0.5, 0.0), strict=True):
        await _trial(session, group, task, model="model-a", reward=reward)
        await _trial(session, group, task, model="model-b", reward=1.0)

    response = await _rounds(client, benchmark)

    assert response.status_code == 200, response.text
    page = response.json()
    assert page["total"] == 2 and page["benchmark_id"] == str(benchmark.benchmark_id)
    by_model = {row["configuration"]["model_name"]: row for row in page["items"]}
    assert by_model["model-a"]["score"] == 0.5
    assert by_model["model-a"]["best_grade"] == 1.0
    assert by_model["model-a"]["full_marks_tasks"] == 1
    assert by_model["model-b"]["full_marks_tasks"] == 3
    assert [row["configuration"]["model_name"] for row in page["items"]][0] == "model-b"
    assert all(row["complete"] and row["task_count"] == 3 for row in page["items"])
    assert all(row["group_id"] == str(group.group_id) for row in page["items"])


async def test_a_retry_job_outside_the_group_still_scores_its_task(
    client, session, users
) -> None:
    """A retry job launched outside the group still scores its task in the round."""
    benchmark, tasks = await _benchmark(session, count=2)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=1.0)
    failed, _ = await _trial(session, group, tasks[1], failed=True)
    await _trial(session, group, tasks[1], reward=0.5, retry_of=failed, member=False)

    page = (await _rounds(client, benchmark)).json()

    assert page["total"] == 1
    row = page["items"][0]
    assert row["covered_tasks"] == 2 and row["complete"] is True
    assert row["score"] == 0.75
    assert row["attempt_count"] == 3
    assert row["error_trials"] == 0


async def test_a_slot_replacement_scores_its_task_in_the_round(
    client, session, users
) -> None:
    """A replacement of a launch that failed before any trial completes the round."""
    benchmark, tasks = await _benchmark(session, count=2)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=1.0)
    await _replaced_slot(session, group, tasks[1], reward=0.5)

    page = (await _rounds(client, benchmark)).json()

    assert page["total"] == 1
    row = page["items"][0]
    assert row["covered_tasks"] == 2 and row["complete"] is True
    assert row["score"] == 0.75


async def test_a_replaced_slots_failed_attempts_are_not_errors_or_lost_attempts(
    client, session, users
) -> None:
    """Errored attempts a later replacement superseded leave no error and still count
    as attempts, as an agent retry's failed ancestors do."""
    benchmark, tasks = await _benchmark(session, count=2)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=1.0)
    await _replaced_slot(session, group, tasks[1], failures=2, errored=True, reward=0.5)

    page = (await _rounds(client, benchmark)).json()

    row = page["items"][0]
    assert row["covered_tasks"] == 2 and row["complete"] is True
    assert row["score"] == 0.75
    assert row["error_trials"] == 0
    assert row["attempt_count"] == 4
    assert page["unattributed_failures"] == []


async def test_a_completed_round_names_a_replacements_run_group(session, users):
    """A completed round's member that a slot replacement ran names that run group."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    replaced = await _replaced_slot(session, group, tasks[0])
    members = await round_members(
        session,
        CompletedRound(member_trial_ids=[replaced.trial_id]),
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
    )
    assert [m.run_group_id for m in members] == [group.group_id]


async def test_a_draft_trial_counts_in_the_slot_its_group_ran_it_in(
    client, session, users
) -> None:
    """A trial of the draft revision a group recorded for a member scores that
    member's task in that group's round."""
    benchmark, tasks = await _benchmark(session)
    group = await _group(session, benchmark, tasks)
    drafted = await _slot_revision(session, group, tasks[0])
    await _trial(session, group, tasks[0], reward=1.0, digest=drafted)
    for task in tasks[1:]:
        await _trial(session, group, task, reward=0.0)

    page = (await _rounds(client, benchmark)).json()

    assert page["total"] == 1
    row = page["items"][0]
    assert row["covered_tasks"] == 3 and row["complete"] is True
    assert abs(row["score"] - 1 / 3) < 1e-9


async def test_a_draft_trial_never_joins_a_group_that_did_not_run_it(
    client, session, users
) -> None:
    """The revision digest pins a draft trial to the group that recorded it."""
    benchmark, tasks = await _benchmark(session, count=2)
    drafting = await _group(session, benchmark, tasks)
    drafted = await _slot_revision(session, drafting, tasks[0])
    committed = await _group(session, benchmark, tasks)
    await _trial(session, committed, tasks[0], reward=1.0, digest=drafted)
    await _trial(session, committed, tasks[1], reward=0.0)

    page = (await _rounds(client, benchmark)).json()

    assert page["total"] == 1
    row = page["items"][0]
    assert row["group_id"] == str(committed.group_id)
    assert row["covered_tasks"] == 1 and row["complete"] is False


async def test_two_launches_of_one_target_stay_two_rows(client, session, users) -> None:
    """Two launches of one target are two rows; a group filter keeps only its own."""
    benchmark, tasks = await _benchmark(session, count=2)
    first = await _group(session, benchmark, tasks)
    second = await _group(session, benchmark, tasks)
    for group, reward in ((first, 1.0), (second, 0.0)):
        for task in tasks:
            await _trial(session, group, task, reward=reward)

    page = (await _rounds(client, benchmark)).json()

    assert page["total"] == 2
    assert {row["group_id"] for row in page["items"]} == {
        str(first.group_id),
        str(second.group_id),
    }
    assert [row["score"] for row in page["items"]] == [1.0, 0.0]
    filtered = (await _rounds(client, benchmark, group_id=str(second.group_id))).json()
    assert [row["group_id"] for row in filtered["items"]] == [str(second.group_id)]


async def test_attempts_of_one_target_are_numbered_rounds(
    client, session, users
) -> None:
    """Repeated attempts of one target are numbered as successive rounds."""
    benchmark, tasks = await _benchmark(session, count=2)
    group = await _group(session, benchmark, tasks, attempts=2)
    for attempt, reward in enumerate((1.0, 0.0)):
        for index, task in enumerate(tasks):
            await _trial(
                session,
                group,
                task,
                reward=reward,
                finished_at=FINISHED + timedelta(hours=attempt, minutes=index),
            )

    page = (await _rounds(client, benchmark)).json()

    assert sorted((row["round_number"], row["score"]) for row in page["items"]) == [
        (1, 1.0),
        (2, 0.0),
    ]


async def test_a_round_still_running_is_flagged_incomplete_and_ranked_last(
    client, session, users
) -> None:
    """A round with tasks still running is marked incomplete and ranked after complete
    ones."""
    benchmark, tasks = await _benchmark(session)
    group = await _group(session, benchmark, tasks, targets=2)
    for task in tasks:
        await _trial(session, group, task, model="model-a", reward=0.4)
    await _trial(session, group, tasks[0], model="model-b", reward=1.0)

    page = (await _rounds(client, benchmark)).json()

    assert [row["configuration"]["model_name"] for row in page["items"]] == [
        "model-a",
        "model-b",
    ]
    assert [(row["complete"], row["covered_tasks"]) for row in page["items"]] == [
        (True, 3),
        (False, 1),
    ]


async def test_tokens_cost_and_runtime_sum_only_what_was_reported(
    client, session, users
) -> None:
    """Tokens, cost and runtime add up only the trials that reported them."""
    benchmark, tasks = await _benchmark(session)
    group = await _group(session, benchmark, tasks)
    reported = [
        (1.0, 0.10, (1000, 400, 100)),
        (0.5, 0.20, (2000, 500, 200)),
        (0.0, None, None),
    ]
    for task, (reward, cost, tokens) in zip(tasks, reported, strict=True):
        await _trial(session, group, task, reward=reward, cost=cost, tokens=tokens)

    row = (await _rounds(client, benchmark)).json()["items"][0]

    assert row["input_tokens"] == 3000
    assert row["cache_tokens"] == 900
    assert row["output_tokens"] == 300
    assert row["token_covered_tasks"] == 2
    assert row["cache_ratio"] == 0.3
    assert round(row["cost_usd"], 6) == 0.30
    assert row["cost_covered_tasks"] == 2
    assert round(row["reward_per_dollar"], 6) == 5.0
    assert row["runtime_seconds"] == 180.0 and row["runtime_covered_tasks"] == 3


async def test_nothing_reported_stays_null_not_zero(client, session, users) -> None:
    """With nothing reported, token and cost fields stay null rather than zero."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=0.5)

    row = (await _rounds(client, benchmark)).json()["items"][0]

    assert row["input_tokens"] is None and row["cache_ratio"] is None
    assert row["cost_usd"] is None and row["reward_per_dollar"] is None
    assert row["cost_per_full_marks_task"] is None
    assert row["full_marks_tasks"] == 0


async def test_cost_per_full_marks_task_divides_all_cost_by_full_marks(
    client, session, users
) -> None:
    """Cost per full-marks task divides the round's cost by its full-marks tasks."""
    benchmark, tasks = await _benchmark(session)
    group = await _group(session, benchmark, tasks)
    for task, reward in zip(tasks, (1.0, 1.0, 0.2), strict=True):
        await _trial(session, group, task, reward=reward, cost=0.10)

    row = (await _rounds(client, benchmark)).json()["items"][0]

    assert row["full_marks_tasks"] == 2
    assert round(row["cost_per_full_marks_task"], 6) == 0.15


async def test_retry_and_timeout_rates_come_from_attempts_and_the_payload_flag(
    client, session, users
) -> None:
    """The retry rate comes from attempt counts and the timeout rate from the payload
    flag."""
    benchmark, tasks = await _benchmark(session, count=2)
    group = await _group(session, benchmark, tasks)
    failed, _ = await _trial(session, group, tasks[0], failed=True)
    await _trial(session, group, tasks[0], reward=1.0, retry_of=failed, member=False)
    await _trial(session, group, tasks[1], reward=0.0, timeout_zero=True)

    row = (await _rounds(client, benchmark)).json()["items"][0]

    assert row["retry_rate"] == 0.5
    assert row["timeout_trials"] == 1 and row["timeout_rate"] == 0.5


async def test_error_rate_counts_failed_trials_and_reports_unattributed_ones(
    client, session, users
) -> None:
    """Failed trials count toward the error rate; unclaimed ones are listed apart."""
    benchmark, tasks = await _benchmark(session, count=3)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=1.0)
    await _trial(session, group, tasks[1], reward=1.0)
    await _trial(session, group, tasks[2], failed=True)
    await _trial(session, group, tasks[2], failed=True, configured=False)

    page = (await _rounds(client, benchmark)).json()

    row = page["items"][0]
    assert row["covered_tasks"] == 2 and row["complete"] is False
    assert row["error_trials"] == 1 and round(row["error_rate"], 6) == round(1 / 3, 6)
    assert page["unattributed_failures"] == [
        {"group_id": str(group.group_id), "failed_trials": 1}
    ]


async def test_failures_before_any_round_still_show_on_the_first_page(
    client, session, users
) -> None:
    """A group whose trials all failed before a configuration resolved has no round,
    so its failures are listed on the first page instead of vanishing."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], failed=True, configured=False)

    page = (await _rounds(client, benchmark)).json()
    assert page["items"] == []
    assert page["unattributed_failures"] == [
        {"group_id": str(group.group_id), "failed_trials": 1}
    ]
    later = (await _rounds(client, benchmark, offset=50)).json()
    assert later["unattributed_failures"] == []


async def test_a_group_filter_lists_only_that_groups_unattributed_failures(
    client, session, users
) -> None:
    """Reading one run group's rounds never reports another group's failures."""
    benchmark, tasks = await _benchmark(session, count=1)
    first = await _group(session, benchmark, tasks)
    second = await _group(session, benchmark, tasks)
    await _trial(session, first, tasks[0], failed=True, configured=False)
    await _trial(session, second, tasks[0], reward=1.0)

    page = (await _rounds(client, benchmark, group_id=str(second.group_id))).json()
    assert [row["group_id"] for row in page["items"]] == [str(second.group_id)]
    assert page["unattributed_failures"] == []


async def test_rounds_require_benchmark_access_and_include_all_its_submitters(
    client, session, users
) -> None:
    """Benchmark access exposes its ordinary runs without exposing it to outsiders."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=1.0)
    other = await _group(session, benchmark, tasks, submitted_by=STRANGER)
    await _trial(session, other, tasks[0], reward=0.0, submitted_by=STRANGER)

    assert (await _rounds(client, benchmark, user=STRANGER)).status_code == 404
    owner = (await _rounds(client, benchmark)).json()
    admin = (await _rounds(client, benchmark, user=ADMIN)).json()

    assert {row["group_id"] for row in owner["items"]} == {
        str(group.group_id),
        str(other.group_id),
    }
    assert admin["items"] == owner["items"]


async def test_hidden_run_groups_do_not_set_the_rounds_status(
    client, session, users
) -> None:
    """Another user's owner-only group never colours the page's status, so its queued
    family can neither mislabel the scores nor reveal that hidden work is running."""
    session.info["score_projector"] = False
    benchmark, tasks = await _benchmark(session, count=2)
    group = await _group(session, benchmark, tasks[:1])
    await _trial(session, group, tasks[0], reward=1.0)
    hidden = await _group(session, benchmark, tasks[1:], submitted_by=STRANGER)
    hidden.owner_only = True
    await drain_score_queue(session)
    session.add(ScoreRefreshQueue(task_org=tasks[1].org, task_name=tasks[1].name))
    await session.flush()
    page = (await _rounds(client, benchmark)).json()
    assert page["scores_updating"] is False


async def test_reading_rounds_writes_no_round_registry_rows(
    client, session, users
) -> None:
    """Reading rounds writes no completed-round or analysis rows."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=1.0)

    assert (await _rounds(client, benchmark)).status_code == 200

    for table in (CompletedRound, Analysis):
        assert await session.scalar(sa.select(sa.func.count()).select_from(table)) == 0


async def test_a_private_benchmark_trial_never_reaches_the_public_scope(
    session, users
) -> None:
    """A private benchmark's trial counts in its own scope, never the public one."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=1.0)

    await drain_score_queue(session)
    private = eligible_round_trials(
        private_group_scope(
            benchmark.benchmark_id,
            benchmark.owner_id,
            Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        )
    )
    public = eligible_round_trials(community_scope(uuid4()))

    assert await session.scalar(sa.select(sa.func.count()).select_from(private)) == 1
    assert await session.scalar(sa.select(sa.func.count()).select_from(public)) == 0
    rounds = await custom_benchmark_rounds(
        session,
        benchmark,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        limit=10,
        offset=0,
    )
    assert rounds.total == 1


async def test_the_community_scope_keeps_the_public_task_clause(session) -> None:
    """The community scope still joins public dataset tasks and pools into one round."""
    sql = str(eligible_round_trials(community_scope(UUID(int=1))).compile())

    assert "canonical_dataset_tasks" in sql
    # Retry lineage reads slot executions; only private scopes pool by a group's pins.
    for private_join in ("run_group_jobs", "run_group_tasks", "scored_group"):
        assert private_join not in sql
    assert "'community'" in sql


async def test_mixed_retained_and_legacy_round_does_not_claim_full_usage(
    client, session, users
) -> None:
    """Known estimates include measured siblings without inventing their inventory."""
    benchmark, tasks = await _benchmark(session, count=2)
    group = await _group(session, benchmark, tasks)
    _, trial = await _trial(session, group, tasks[0])
    trial.harbor_payload = {
        **trial.harbor_payload,
        "_ge_retained_metrics": {
            "total_trajectories": 8,
            "observed_trajectories": 8,
            "estimated_cost_usd": 0.5,
            "estimated_trajectories": 8,
        },
    }
    await _trial(session, group, tasks[1], cost=0.25)
    await session.flush()
    row = (await _rounds(client, benchmark)).json()["items"][0]
    retained = row["retained_metrics"]
    assert retained["estimated_cost_usd"] == 0.75
    assert retained["estimated_trajectories"] == 8
    assert retained["total_trajectories"] == 8
    assert retained["missing_trajectory_inventory"] is True


async def test_retry_round_retains_only_the_counted_attempts_receipts(
    client, session, users
) -> None:
    """A round's retained usage is each task's counted attempt: not its retried
    ancestors, regrade copies or other tasks' attempts."""
    benchmark, tasks = await _benchmark(session, count=2)
    group = await _group(session, benchmark, tasks)
    first, ancestor = await _trial(session, group, tasks[0], failed=True)
    retry, leaf = await _trial(session, group, tasks[0], retry_of=first, member=False)
    _, sibling = await _trial(session, group, tasks[1])
    for trial, tokens, estimate in (
        (ancestor, 100, 0.1),
        (leaf, 200, 0.2),
        (sibling, 300, 0.3),
    ):
        trial.harbor_payload = {
            **trial.harbor_payload,
            "_ge_retained_metrics": {
                "total_trajectories": 1,
                "observed_trajectories": 1,
                "known_prompt_tokens": tokens,
                "prompt_tokens_covered_trajectories": 1,
                "estimated_cost_usd": estimate,
                "estimated_trajectories": 1,
            },
        }
    _, unrelated = await _trial(session, group, tasks[1], failed=True, member=False)
    unrelated.job_id = first.job_id
    unrelated.harbor_payload = leaf.harbor_payload
    for index in range(2):
        regrade, copied = await _trial(
            session,
            group,
            tasks[0],
            member=False,
            finished_at=FINISHED + timedelta(seconds=index + 1),
        )
        regrade.retry_of_trial_id = leaf.trial_id
        regrade.source_agent_job_id = retry.job_id
        copied.harbor_payload = leaf.harbor_payload
    await session.flush()
    row = (await _rounds(client, benchmark)).json()["items"][0]
    assert row["covered_tasks"] == 2
    retained = row["retained_metrics"]
    assert retained["total_trajectories"] == 2
    assert retained["known_prompt_tokens"] == 500
    assert retained["estimated_trajectories"] == 2
    assert abs(retained["estimated_cost_usd"] - 0.5) < 1e-12


async def test_a_round_keeps_a_task_whose_earlier_attempt_left_no_trial(
    client, session, users
) -> None:
    """A counted attempt is listed in the round whatever its earlier launch left."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    leaf = await _replaced_slot(session, group, tasks[0], reward=1.0)
    leaf.harbor_payload = {
        **leaf.harbor_payload,
        "_ge_retained_metrics": {
            "total_trajectories": 1,
            "observed_trajectories": 1,
            "known_prompt_tokens": 70,
            "prompt_tokens_covered_trajectories": 1,
        },
    }
    await session.flush()
    row = (await _rounds(client, benchmark)).json()["items"][0]
    assert row["covered_tasks"] == 1
    assert row["retained_metrics"]["known_prompt_tokens"] == 70


async def test_same_task_siblings_keep_their_own_retained_usage(client, session, users):
    """Separate trials of one task in a job do not inherit each other's usage."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks, attempts=2)
    job, first = await _trial(session, group, tasks[0])
    _, second = await _trial(
        session,
        group,
        tasks[0],
        member=False,
        finished_at=FINISHED + timedelta(seconds=1),
    )
    second.job_id = job.job_id
    inventory = await session.get(Job, job.job_id)
    inventory.n_total_trials = 2
    inventory.n_completed_trials = 2
    for trial, tokens in ((first, 100), (second, 200)):
        trial.harbor_payload = {
            **trial.harbor_payload,
            "_ge_retained_metrics": {
                "total_trajectories": 1,
                "observed_trajectories": 1,
                "known_prompt_tokens": tokens,
                "prompt_tokens_covered_trajectories": 1,
            },
        }
    await session.flush()
    rows = (await _rounds(client, benchmark)).json()["items"]
    assert sorted(row["retained_metrics"]["known_prompt_tokens"] for row in rows) == [
        100,
        200,
    ]


async def test_rounds_say_when_scores_are_updating_or_stale(
    client, session, users
) -> None:
    """Run scores carry the leaderboards' flags: a queued round task is updating,
    and one whose last projection failed is stale."""
    session.info["score_projector"] = False
    benchmark, tasks = await _benchmark(session, 2)
    group = await _group(session, benchmark, tasks)
    for task in tasks:
        await _trial(session, group, task, reward=1.0)
    # Project only: a rebuild stores rounds, and this read is the live one.
    await drain_score_queue(session, rebuild=False)
    with statement_log(session) as statements:
        page = (await _rounds(client, benchmark)).json()
    assert (page["scores_updating"], page["scores_stale"]) == (False, False)
    assert status_read_first(statements)

    session.add(ScoreRefreshQueue(task_org=tasks[0].org, task_name=tasks[0].name))
    await session.flush()
    page = (await _rounds(client, benchmark)).json()
    assert (page["scores_updating"], page["scores_stale"]) == (True, False)

    session.add(
        ScoreRefreshQueue(
            task_org=tasks[1].org,
            task_name=tasks[1].name,
            failed_at=datetime.now(UTC),
            last_error="RuntimeError: bad source row",
        )
    )
    await session.flush()
    assert (await _rounds(client, benchmark)).json()["scores_stale"] is True


async def _members(client, benchmark: CustomBenchmark) -> list[dict]:
    """GET the benchmark's member tasks as its owner."""
    response = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/tasks", headers=as_user(OWNER)
    )
    assert response.status_code == 200, response.text
    return response.json()["items"]


async def test_a_regrade_of_a_replaced_attempt_is_not_counted(
    client, session, users
) -> None:
    """A member's graded trials and runs leave out a regrade of an attempt that a
    successful replacement superseded, one or two attempts back, as rounds do."""
    for failures in (1, 2):
        benchmark, tasks = await _benchmark(session, count=1)
        group = await _group(session, benchmark, tasks)
        await _replaced_slot(session, group, tasks[0], failures=failures, errored=True)
        launch = (
            await session.execute(
                sa.select(RunGroupAttemptInitialJob.job_id).where(
                    RunGroupAttemptInitialJob.group_id == group.group_id
                )
            )
        ).scalar_one()
        errored = (
            await session.execute(sa.select(Trial).where(Trial.job_id == launch))
        ).scalar_one()
        regrade, _ = await _trial(session, group, tasks[0], member=False, reward=0.0)
        regrade.retry_of_trial_id = errored.trial_id
        regrade.source_agent_job_id = launch
        await session.flush()
        [member] = await _members(client, benchmark)
        assert (member["run_count"], member["graded_trial_count"]) == (1, 1), failures
        listed = await _graded_run_lists(client, tasks[0])
        assert str(regrade.job_id) not in listed["by_tasks"] | listed["runs"], failures
        assert len(listed["by_tasks"]) == len(listed["runs"]) == 1, failures


async def _graded_run_lists(client, task: Task) -> dict[str, set[str]]:
    """Job ids of the task's graded-runs panel list and its graded-only Runs page."""
    panel = await client.post(
        "/runs/by-tasks", headers=as_user(OWNER), json={"task_ids": [str(task.task_id)]}
    )
    runs = await client.get(
        f"/runs?task_id={task.task_id}&graded_only=true", headers=as_user(OWNER)
    )
    assert panel.status_code == runs.status_code == 200, panel.text + runs.text
    return {
        "by_tasks": {row["job_id"] for row in panel.json()["tasks"][0]["items"]},
        "runs": {row["job_id"] for row in runs.json()["items"]},
    }


async def test_a_regrade_of_a_run_nothing_replaced_still_counts(
    client, session, users
) -> None:
    """A regrade of a run no retry superseded counts as that run's one graded trial."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    job, graded = await _trial(session, group, tasks[0])
    regrade, _ = await _trial(session, group, tasks[0], member=False, reward=0.5)
    regrade.retry_of_trial_id = graded.trial_id
    regrade.source_agent_job_id = job.job_id
    await session.flush()
    [member] = await _members(client, benchmark)
    assert (member["run_count"], member["graded_trial_count"]) == (1, 1)


async def test_a_regrade_on_a_newer_task_version_fills_its_runs_slot(
    client, session, users
) -> None:
    """A counted regrade grades on the task's newest version; the last grade of the
    lineage fills the slot its run launched in, so the task still counts."""
    benchmark, tasks = await _benchmark(session, count=1)
    _, successors = await _benchmark(session, count=1)
    old, successor = tasks[0], successors[0]
    successor.org, successor.name = old.org, old.name
    successor.version = old.version + 1
    group = await _group(session, benchmark, tasks)
    job, graded = await _trial(session, group, old, reward=0.25)
    regrade, _ = await _trial(session, group, successor, member=False, reward=0.75)
    regrade.retry_of_trial_id = graded.trial_id
    regrade.source_agent_job_id = job.job_id
    await session.flush()
    response = await _rounds(client, benchmark)
    assert response.status_code == 200, response.text
    [row] = response.json()["items"]
    assert (row["covered_tasks"], row["complete"], row["score"]) == (1, True, 0.75)


async def test_a_grade_only_slot_replacement_counts_as_its_own_run(
    client, session, users
) -> None:
    """A slot replacement that regrades the launch's agent run (its
    `source_agent_job_id`, as `run_group_retries` writes it) counts as its own run."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    graded = await _replaced_slot(session, group, tasks[0], errored=True)
    launch = (
        await session.execute(
            sa.select(RunGroupAttemptInitialJob.job_id).where(
                RunGroupAttemptInitialJob.group_id == group.group_id
            )
        )
    ).scalar_one()
    replacement = await session.get(JobSubmission, graded.job_id)
    replacement.source_agent_job_id = launch
    await session.flush()
    [member] = await _members(client, benchmark)
    assert (member["run_count"], member["graded_trial_count"]) == (1, 1)


async def test_a_grade_only_replacement_supersedes_a_regrade_of_the_attempt(
    client, session, users
) -> None:
    """Rounds rank a succeeded grade-only replacement and drop a separate regrade of
    the attempt it replaced; the member counts and graded-run lists agree."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    graded = await _replaced_slot(session, group, tasks[0], errored=True)
    launch = (
        await session.execute(
            sa.select(RunGroupAttemptInitialJob.job_id).where(
                RunGroupAttemptInitialJob.group_id == group.group_id
            )
        )
    ).scalar_one()
    replacement = await session.get(JobSubmission, graded.job_id)
    replacement.source_agent_job_id = launch
    errored = (
        await session.execute(sa.select(Trial).where(Trial.job_id == launch))
    ).scalar_one()
    regrade, _ = await _trial(session, group, tasks[0], member=False, reward=0.0)
    regrade.retry_of_trial_id = errored.trial_id
    regrade.source_agent_job_id = launch
    await session.flush()
    [row] = (await _rounds(client, benchmark)).json()["items"]
    assert row["score"] == 1.0
    [member] = await _members(client, benchmark)
    assert (member["run_count"], member["graded_trial_count"]) == (1, 1)
    listed = await _graded_run_lists(client, tasks[0])
    assert listed["by_tasks"] == listed["runs"] == {str(replacement.job_id)}


async def test_benchmark_helper_names_never_collide_under_shared_uuid_prefixes(
    session, users, bundle_storage, monkeypatch
) -> None:
    """Distinct UUIDs sharing an 8-hex prefix still produce unique benchmark and task
    names across `_benchmark` and its sibling seeding helpers."""
    import test_run_groups_drafts as drafts
    import test_score_drain as score_drain

    seq = count(1)

    def shared_prefix_uuid() -> UUID:
        """Yield distinct UUIDv4 values whose leading 8 hex digits all match."""
        return UUID(f"deadbeef-0000-4000-8000-{next(seq):012x}")

    for module in (sys.modules[__name__], drafts, score_drain):
        monkeypatch.setattr(module, "uuid4", shared_prefix_uuid)

    first_bench, first_tasks = await _benchmark(session, count=2)
    second_bench, second_tasks = await _benchmark(session, count=2)
    published = score_drain._new_tasks(2)
    session.add_all(published)
    await session.flush()
    draft_bench_id, draft_tasks = await drafts._benchmark(
        session, bundle_storage, count=2
    )
    second_draft_id, second_draft_tasks = await drafts._benchmark(
        session, bundle_storage, count=1
    )

    assert first_bench.name != second_bench.name
    assert draft_bench_id != second_draft_id
    all_tasks = [
        *first_tasks,
        *second_tasks,
        *published,
        *draft_tasks,
        *second_draft_tasks,
    ]
    assert len({task.name for task in all_tasks}) == len(all_tasks)


def _uses_private_round_scores(statements: list[str]) -> bool:
    """Whether a logged statement built the live rounds CTE."""
    return any("private_round_scores" in statement for statement in statements)


async def test_stored_rounds_read_runs_no_private_round_scores(
    client, session, users
) -> None:
    """After the owner's pass, a covered rounds read returns the seeded row and runs
    no private_round_scores statement."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=1.0)
    await rebuild_benchmark(worker_sessions(session), benchmark.benchmark_id)
    session.info["score_projector"] = False  # the harness's drain is no part of a read
    with statement_log(session) as statements:
        response = await _rounds(client, benchmark)
    assert response.status_code == 200, response.text
    page = response.json()
    assert page["total"] == 1
    assert page["items"][0]["score"] == 1.0
    assert not _uses_private_round_scores(statements)


async def test_rounds_with_no_pass_are_built_live(client, session, users) -> None:
    """A benchmark the pass has not stored is still built live."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=1.0)
    # Project the graded trial. A rebuild would store rounds and this read would
    # no longer be the live build.
    await drain_score_queue(session, rebuild=False)
    session.info["score_projector"] = False  # the harness's drain is no part of a read
    with statement_log(session) as statements:
        response = await _rounds(client, benchmark)
    assert response.status_code == 200, response.text
    assert response.json()["total"] == 1
    assert _uses_private_round_scores(statements)


def _round_rows(page: dict) -> dict:
    """The rows a stored read must match: items, total and unattributed failures."""
    return {
        "items": page["items"],
        "total": page["total"],
        "unattributed_failures": page["unattributed_failures"],
    }


async def _share(session, benchmark, user: str, *, can_edit: bool) -> None:
    """Grant `user` a benchmark share."""
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=user,
            granted_by=OWNER,
            can_edit=can_edit,
        )
    )
    await session.flush()


async def _store(session, benchmark) -> None:
    """Project grades without storing, then store once through the owner's pass."""
    await drain_score_queue(session, rebuild=False)
    await rebuild_benchmark(worker_sessions(session), benchmark.benchmark_id)


async def _deny_stored(*_args, **_kwargs) -> bool:
    """Force the route onto the live build."""
    return False


async def _assert_stored_matches_live(client, session, benchmark, monkeypatch) -> None:
    """Each covered reader is served stored rows equal to that reader's live build."""
    session.info["score_projector"] = False  # the harness's drain is no part of a read
    stored = {}
    for user in (OWNER, STRANGER, READ_SHARE, ADMIN):
        with statement_log(session) as statements:
            response = await _rounds(client, benchmark, user=user, **PAGE)
        assert response.status_code == 200, response.text
        assert not _uses_private_round_scores(statements)
        stored[user] = _round_rows(response.json())
    monkeypatch.setattr(
        "ge_api.routers.custom_benchmarks.viewer_may_read_stored_page",
        _deny_stored,
    )
    for user in (OWNER, STRANGER, READ_SHARE, ADMIN):
        with statement_log(session) as statements:
            response = await _rounds(client, benchmark, user=user, **PAGE)
        assert response.status_code == 200, response.text
        assert _uses_private_round_scores(statements)
        assert _round_rows(response.json()) == stored[user]


async def _stored_counts(session, benchmark_id: UUID) -> tuple[int, int]:
    """How many stored headers and rows this benchmark has."""
    header = await session.scalar(
        sa.select(sa.func.count())
        .select_from(StoredBenchmarkRounds)
        .where(StoredBenchmarkRounds.benchmark_id == benchmark_id)
    )
    rows = await session.scalar(
        sa.select(sa.func.count())
        .select_from(StoredBenchmarkRoundRow)
        .where(StoredBenchmarkRoundRow.benchmark_id == benchmark_id)
    )
    return int(header or 0), int(rows or 0)


async def test_stored_rounds_match_the_live_build_for_every_covered_reader(
    client, session, users, monkeypatch
) -> None:
    """The owner, an edit share, a read share and an admin match the live rows."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=1.0)
    await _trial(session, group, tasks[0], failed=True, configured=False)
    await _share(session, benchmark, STRANGER, can_edit=True)
    await _share(session, benchmark, READ_SHARE, can_edit=False)
    await _store(session, benchmark)
    await _assert_stored_matches_live(client, session, benchmark, monkeypatch)


async def test_stored_rounds_match_live_with_a_retry_and_an_incomplete_round(
    client, session, users, monkeypatch
) -> None:
    """A retried slot and an incomplete round store the same rows the live build
    returns."""
    benchmark, tasks = await _benchmark(session)
    group = await _group(session, benchmark, tasks, targets=2)
    await _replaced_slot(session, group, tasks[0], model="model-a", reward=0.4)
    for task in tasks[1:]:
        await _trial(session, group, task, model="model-a", reward=0.4)
    await _trial(session, group, tasks[0], model="model-b", reward=1.0)
    await _share(session, benchmark, STRANGER, can_edit=True)
    await _share(session, benchmark, READ_SHARE, can_edit=False)
    await _store(session, benchmark)
    await _assert_stored_matches_live(client, session, benchmark, monkeypatch)


async def test_a_reader_the_coverage_excludes_is_built_live(
    client, session, users
) -> None:
    """An admin who owns a private run on the benchmark is built live; the owner
    stays on the stored rows and never sees that run."""
    benchmark, tasks = await _benchmark(session, count=1)
    owned = await _group(session, benchmark, tasks)
    await _trial(session, owned, tasks[0], reward=1.0)
    private = await _group(session, benchmark, tasks, submitted_by=ADMIN)
    private.owner_only = True
    await session.flush()
    await _trial(session, private, tasks[0], reward=0.0, submitted_by=ADMIN)
    await drain_score_queue(session, rebuild=False)
    await rebuild_benchmark(worker_sessions(session), benchmark.benchmark_id)
    session.info["score_projector"] = False  # the harness's drain is no part of a read
    with statement_log(session) as statements:
        owner = await _rounds(client, benchmark)
    assert owner.status_code == 200, owner.text
    assert not _uses_private_round_scores(statements)
    assert {row["group_id"] for row in owner.json()["items"]} == {str(owned.group_id)}
    with statement_log(session) as statements:
        admin = await _rounds(client, benchmark, user=ADMIN)
    assert admin.status_code == 200, admin.text
    assert _uses_private_round_scores(statements)
    assert {row["group_id"] for row in admin.json()["items"]} == {
        str(owned.group_id),
        str(private.group_id),
    }


async def test_run_end_stores_rounds_once_and_a_mid_run_trial_stores_none(
    session, users
) -> None:
    """A graded trial mid-run writes no stored rounds; the owner's pass writes one
    header, and a second pass keeps that one header."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=1.0)
    with statement_log(session) as statements:
        await drain_score_queue(session, rebuild=False)
    assert not any("stored_benchmark_round" in statement for statement in statements)
    assert await _stored_counts(session, benchmark.benchmark_id) == (0, 0)
    await rebuild_benchmark(worker_sessions(session), benchmark.benchmark_id)
    assert await _stored_counts(session, benchmark.benchmark_id) == (1, 1)
    await rebuild_benchmark(worker_sessions(session), benchmark.benchmark_id)
    assert await _stored_counts(session, benchmark.benchmark_id) == (1, 1)


async def test_group_filter_matches_stored_rows_to_the_live_build(
    client, session, users, monkeypatch
) -> None:
    """A group filter on stored rows equals that group's live page."""
    benchmark, tasks = await _benchmark(session, count=1)
    first = await _group(session, benchmark, tasks)
    second = await _group(session, benchmark, tasks)
    await _trial(session, first, tasks[0], reward=1.0)
    await _trial(session, second, tasks[0], reward=0.0)
    await _store(session, benchmark)
    session.info["score_projector"] = False  # the harness's drain is no part of a read
    with statement_log(session) as statements:
        stored = await _rounds(client, benchmark, group_id=str(second.group_id), **PAGE)
    assert stored.status_code == 200, stored.text
    assert not _uses_private_round_scores(statements)
    assert [row["group_id"] for row in stored.json()["items"]] == [str(second.group_id)]
    monkeypatch.setattr(
        "ge_api.routers.custom_benchmarks.viewer_may_read_stored_page",
        _deny_stored,
    )
    with statement_log(session) as statements:
        live = await _rounds(client, benchmark, group_id=str(second.group_id), **PAGE)
    assert live.status_code == 200, live.text
    assert _uses_private_round_scores(statements)
    assert _round_rows(live.json()) == _round_rows(stored.json())


async def _legacy_board(session, benchmark) -> UUID:
    """The untouched benchmark's Group 1 board, after the pass refreshed it."""
    board_id = await session.scalar(
        sa.select(AnalyzeGroupStats.board_id).where(
            AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id,
            AnalyzeGroupStats.group_id == UUID(int=0),
            AnalyzeGroupStats.partition_id == "",
        )
    )
    assert board_id is not None
    return board_id


def _covers(comparison_id: UUID, name: str, run_id: UUID) -> dict:
    """A saved comparison whose definition covers one run and no other."""
    return {
        "group_id": str(comparison_id),
        "name": name,
        "legacy": False,
        "run_group_ids": [str(run_id)],
        "task_version_from": 1,
        "task_version_to": 1,
        "harness_versions": {"codex": ["1.0.0"]},
        "task_versions": "combine",
        "harnesses": "combine",
        "harness_version_mode": "combine",
    }


async def _save_comparisons(session, benchmark, definitions: list[dict]) -> None:
    """Replace the benchmark's saved groups, as an editor's save does."""
    owner = benchmark_owner(benchmark)
    await session.execute(sa.delete(LeaderboardGroup).where(owner.holds()))
    session.add_all(
        owner.row(UUID(item["group_id"]), index, item)
        for index, item in enumerate(definitions)
    )
    await session.flush()


def _placeholder(benchmark, comparison_id: UUID) -> AnalyzeGroupStats:
    """A held board with empty runs, the row a mark lands on before refresh."""
    return AnalyzeGroupStats(
        benchmark_id=benchmark.benchmark_id,
        group_id=comparison_id,
        partition_id="",
        trial_ids=[],
        run_group_ids=[],
    )


async def test_a_held_mark_keeps_stored_rounds_updating(client, session, users) -> None:
    """An empty queue plus a held mark keeps stored rounds updating, and the rows
    stay the stored page."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=1.0)
    await _store(session, benchmark)
    session.info["score_projector"] = False  # the harness's drain is no part of a read
    await analyze_parts.mark_boards(session, [await _legacy_board(session, benchmark)])
    await session.flush()
    with statement_log(session) as statements:
        response = await _rounds(client, benchmark)
    assert response.status_code == 200, response.text
    page = response.json()
    assert (page["scores_updating"], page["scores_stale"]) == (True, False)
    assert page["total"] == 1
    assert not _uses_private_round_scores(statements)


async def test_a_filtered_stored_read_ignores_another_groups_score_state(
    client, session, users
) -> None:
    """A stored read of one group does not inherit another group's queue row or mark."""
    benchmark, tasks = await _benchmark(session, count=2)
    first = await _group(session, benchmark, tasks[:1])
    second = await _group(session, benchmark, tasks[1:])
    await _trial(session, first, tasks[0], reward=1.0)
    await _trial(session, second, tasks[1], reward=0.5)
    await drain_score_queue(session, rebuild=False)
    loud_id, quiet_id = uuid4(), uuid4()
    await _save_comparisons(
        session,
        benchmark,
        [
            _covers(loud_id, "Loud", first.group_id),
            _covers(quiet_id, "Quiet", second.group_id),
        ],
    )
    session.add_all(
        [_placeholder(benchmark, loud_id), _placeholder(benchmark, quiet_id)]
    )
    await session.flush()
    benchmark_id = benchmark.benchmark_id
    first_id, second_id = first.group_id, second.group_id
    queued_org, queued_name = tasks[0].org, tasks[0].name
    page = SimpleNamespace(benchmark_id=benchmark_id)
    await rebuild_benchmark(worker_sessions(session), benchmark_id)
    session.expire_all()
    found = (
        await session.execute(
            sa.select(
                AnalyzeGroupStats.board_id, AnalyzeGroupStats.run_group_ids
            ).where(
                AnalyzeGroupStats.benchmark_id == benchmark_id,
                AnalyzeGroupStats.group_id == loud_id,
                AnalyzeGroupStats.partition_id == "",
            )
        )
    ).one()
    assert list(found.run_group_ids) == []
    session.info["score_projector"] = False  # the harness's drain is no part of a read
    session.add(ScoreRefreshQueue(task_org=queued_org, task_name=queued_name))
    await session.flush()
    quiet = await _rounds(client, page, group_id=str(second_id))
    assert quiet.status_code == 200, quiet.text
    assert (quiet.json()["scores_updating"], quiet.json()["scores_stale"]) == (
        False,
        False,
    )
    loud = await _rounds(client, page, group_id=str(first_id))
    assert (loud.json()["scores_updating"], loud.json()["scores_stale"]) == (
        True,
        False,
    )

    await session.execute(
        sa.delete(ScoreRefreshQueue).where(
            ScoreRefreshQueue.task_org == queued_org,
            ScoreRefreshQueue.task_name == queued_name,
        )
    )
    await analyze_parts.mark_boards(session, [found.board_id])
    await session.flush()
    quiet = await _rounds(client, page, group_id=str(second_id))
    assert (quiet.json()["scores_updating"], quiet.json()["scores_stale"]) == (
        False,
        False,
    )
    covered = await _rounds(client, page, group_id=str(first_id))
    assert (covered.json()["scores_updating"], covered.json()["scores_stale"]) == (
        True,
        False,
    )
    with statement_log(session) as statements:
        whole = await _rounds(client, page)
    assert whole.json()["scores_updating"] is True
    assert whole.json()["scores_stale"] is False
    assert not _uses_private_round_scores(statements)


async def test_a_finished_run_outside_saved_comparisons_asks_for_rounds(
    session, users
) -> None:
    """A completed run outside every saved comparison still asks for a rebuild,
    and that pass stores the run."""
    benchmark, tasks = await _benchmark(session, count=2)
    kept = await _group(session, benchmark, tasks[:1])
    await _trial(session, kept, tasks[0], reward=1.0)
    await drain_score_queue(session, rebuild=False)
    session.sync_session.info.pop(REBUILD_KEY, None)
    await _save_comparisons(
        session,
        benchmark,
        [
            {
                "group_id": str(uuid4()),
                "name": "Kept",
                "legacy": False,
                "task_ids": [str(tasks[0].task_id)],
                "task_version_from": 1,
                "task_version_to": 1,
                "harness_versions": {"codex": ["1.0.0"]},
                "task_versions": "combine",
                "harnesses": "combine",
                "harness_version_mode": "combine",
            }
        ],
    )
    benchmark_id = benchmark.benchmark_id
    await rebuild_benchmark(worker_sessions(session), benchmark_id)
    session.sync_session.info.pop(REBUILD_KEY, None)
    missed = await _group(session, benchmark, tasks[1:])
    await _trial(session, missed, tasks[1], reward=0.5)
    missed_id = missed.group_id
    await drain_score_queue(session, rebuild=False)
    asked = session.sync_session.info.get(REBUILD_KEY, set())
    assert ("benchmark", benchmark_id) in asked
    await rebuild_benchmark(worker_sessions(session), benchmark_id)
    session.expire_all()
    stored = set(
        await session.scalars(
            sa.select(StoredBenchmarkRoundRow.group_id).where(
                StoredBenchmarkRoundRow.benchmark_id == benchmark_id
            )
        )
    )
    assert missed_id in stored


def _comparison_on(task: Task) -> dict:
    """One saved comparison whose definition is exactly `task`."""
    return {
        "group_id": str(uuid4()),
        "name": "Kept",
        "legacy": False,
        "task_ids": [str(task.task_id)],
        "task_version_from": 1,
        "task_version_to": 1,
        "harness_versions": {"codex": ["1.0.0"]},
        "task_versions": "combine",
        "harnesses": "combine",
        "harness_version_mode": "combine",
    }


async def test_a_finished_run_outside_saved_comparisons_stays_updating(
    client, session, users
) -> None:
    """A finished run outside every saved comparison stays updating until stored."""
    benchmark, tasks = await _benchmark(session, count=2)
    kept = await _group(session, benchmark, tasks[:1])
    await _trial(session, kept, tasks[0], reward=1.0)
    await drain_score_queue(session, rebuild=False)
    session.sync_session.info.pop(REBUILD_KEY, None)
    await _save_comparisons(session, benchmark, [_comparison_on(tasks[0])])
    benchmark_id, kept_id = benchmark.benchmark_id, kept.group_id
    await rebuild_benchmark(worker_sessions(session), benchmark_id)
    session.sync_session.info.pop(REBUILD_KEY, None)
    missed = await _group(session, benchmark, tasks[1:])
    await _trial(session, missed, tasks[1], reward=0.5)
    missed_id = missed.group_id
    await drain_score_queue(session, rebuild=False)
    session.info["score_projector"] = False
    page = SimpleNamespace(benchmark_id=benchmark_id)
    gap = await _rounds(client, page)
    assert gap.status_code == 200, gap.text
    body = gap.json()
    assert (body["scores_updating"], body["scores_stale"]) == (True, False)
    assert str(missed_id) not in {row["group_id"] for row in body["items"]}
    assert [row["score"] for row in body["items"]] == [1.0]
    kept_only = await _rounds(client, page, group_id=str(kept_id))
    assert kept_only.status_code == 200, kept_only.text
    assert kept_only.json()["scores_updating"] is False
    await rebuild_benchmark(worker_sessions(session), benchmark_id)
    session.expire_all()
    session.info["score_projector"] = False
    done = await _rounds(client, page)
    assert done.status_code == 200, done.text
    assert done.json()["scores_updating"] is False
    assert str(missed_id) in {row["group_id"] for row in done.json()["items"]}


async def test_a_going_run_outside_saved_comparisons_stays_settled(
    client, session, users
) -> None:
    """A run still going does not light stored rounds while one trial is scored."""
    benchmark, tasks = await _benchmark(session, count=2)
    kept = await _group(session, benchmark, tasks[:1])
    await _trial(session, kept, tasks[0], reward=1.0)
    await drain_score_queue(session, rebuild=False)
    session.sync_session.info.pop(REBUILD_KEY, None)
    await _save_comparisons(session, benchmark, [_comparison_on(tasks[0])])
    benchmark_id = benchmark.benchmark_id
    await rebuild_benchmark(worker_sessions(session), benchmark_id)
    session.sync_session.info.pop(REBUILD_KEY, None)
    going = await _group(session, benchmark, tasks[1:])
    launch, trial = await _trial(session, going, tasks[1], reward=0.5)
    await _running_current(session, going, tasks[1], launch)
    going_id = going.group_id
    assert await unsettled(session, [going_id], paused=False)
    await drain_score_queue(session, rebuild=False)
    assert await unsettled(session, [going_id], paused=False)
    scope = private_group_scope(
        benchmark_id, OWNER, Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    )
    visible = set(
        await session.scalars(sa.select(eligible_round_trials(scope).c.trial_id))
    )
    assert trial.trial_id in visible
    session.info["score_projector"] = False
    page = SimpleNamespace(benchmark_id=benchmark_id)
    response = await _rounds(client, page)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["scores_updating"] is False
    assert str(going_id) not in {row["group_id"] for row in body["items"]}


async def test_a_hidden_run_does_not_light_stored_round_flags(
    client, session, users
) -> None:
    """A named run the viewer cannot see does not light scores_updating or
    scores_stale on a stored rounds read."""
    benchmark, tasks = await _benchmark(session, count=2)
    owned = await _group(session, benchmark, tasks[:1])
    await _trial(session, owned, tasks[0], reward=1.0)
    hidden = await _group(session, benchmark, tasks[1:], submitted_by=ADMIN)
    hidden.owner_only = True
    await session.flush()
    await _trial(session, hidden, tasks[1], reward=0.0, submitted_by=ADMIN)
    benchmark_id = benchmark.benchmark_id
    owned_id, hidden_id = owned.group_id, hidden.group_id
    hidden_org, hidden_name = tasks[1].org, tasks[1].name
    owned_org, owned_name = tasks[0].org, tasks[0].name
    await drain_score_queue(session, rebuild=False)
    await rebuild_benchmark(worker_sessions(session), benchmark_id)
    page = SimpleNamespace(benchmark_id=benchmark_id)
    session.info["score_projector"] = False  # the harness's drain is no part of a read
    before = await _rounds(client, page, group_id=str(hidden_id))
    assert before.status_code == 200, before.text
    assert (before.json()["scores_updating"], before.json()["scores_stale"]) == (
        False,
        False,
    )
    session.add(ScoreRefreshQueue(task_org=hidden_org, task_name=hidden_name))
    await session.flush()
    with statement_log(session) as statements:
        leaked = await _rounds(client, page, group_id=str(hidden_id))
    assert leaked.status_code == 200, leaked.text
    assert (leaked.json()["scores_updating"], leaked.json()["scores_stale"]) == (
        False,
        False,
    )
    assert not _uses_private_round_scores(statements)
    session.add(ScoreRefreshQueue(task_org=owned_org, task_name=owned_name))
    await session.flush()
    own = await _rounds(client, page, group_id=str(owned_id))
    assert (own.json()["scores_updating"], own.json()["scores_stale"]) == (True, False)


@contextmanager
def _notified(session) -> Iterator[list[tuple]]:
    """The parameters of each `pg_notify` the session's engine sends in the block."""
    sent: list[tuple] = []

    def _record(_conn, _cursor, statement, parameters, *_args) -> None:
        """Keep the parameters of a notify."""
        if "pg_notify" in statement:
            sent.append(tuple(parameters))

    engine = session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", _record)
    try:
        yield sent
    finally:
        event.remove(engine, "before_cursor_execute", _record)


async def test_a_replaced_generation_is_served_live(client, session, users) -> None:
    """A page replaced after authorization is served live, not from the new rows."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=1.0)
    await _store(session, benchmark)
    session.info["score_projector"] = False
    header = await session.get(StoredBenchmarkRounds, benchmark.benchmark_id)
    assert header is not None
    authorized_at = header.computed_at
    async with worker_sessions(session)() as nested, nested.begin():
        stored = await nested.scalar(
            sa.select(StoredBenchmarkRoundRow).where(
                StoredBenchmarkRoundRow.benchmark_id == benchmark.benchmark_id
            )
        )
        assert stored is not None
        stored.score = 9.9
        stored.payload = {**stored.payload, "score": 9.9}
        stamped = await nested.get(StoredBenchmarkRounds, benchmark.benchmark_id)
        assert stamped is not None
        stamped.computed_at = authorized_at + timedelta(seconds=5)
    response = await _rounds(client, benchmark)
    assert response.status_code == 200, response.text
    scores = [row["score"] for row in response.json()["items"]]
    assert 9.9 not in scores
    assert scores == [1.0]


async def test_a_store_notifies_scores(session, users) -> None:
    """Storing rounds notifies the open scores subject in the same commit."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=1.0)
    await drain_score_queue(session, rebuild=False)
    with _notified(session) as sent:
        await rebuild_benchmark(worker_sessions(session), benchmark.benchmark_id)
    assert ("ge_live_changes", "scores") in sent


async def test_a_family_with_no_board_still_owns_rounds(session, users) -> None:
    """A held family outside every saved comparison still owns a rounds rebuild."""
    benchmark, tasks = await _benchmark(session, count=2)
    await _group(session, benchmark, tasks[1:])
    await _save_comparisons(
        session,
        benchmark,
        [
            {
                "group_id": str(uuid4()),
                "name": "Other",
                "legacy": False,
                "task_ids": [str(tasks[0].task_id)],
                "task_version_from": 1,
                "task_version_to": 1,
                "harness_versions": {"codex": ["1.0.0"]},
                "task_versions": "combine",
                "harnesses": "combine",
                "harness_version_mode": "combine",
            }
        ],
    )
    owners = await mark_family_boards(session, {(tasks[1].org, tasks[1].name)})
    boards = await session.scalar(
        sa.select(sa.func.count())
        .select_from(AnalyzeGroupStats)
        .where(AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id)
    )
    models = await session.scalar(
        sa.select(sa.func.count())
        .select_from(AnalyzeModelStats)
        .where(AnalyzeModelStats.benchmark_id == benchmark.benchmark_id)
    )
    assert (boards, models) == (0, 0)
    assert ("benchmark", benchmark.benchmark_id) in owners


async def test_a_hidden_named_run_ignores_a_marked_legacy_board(
    client, session, users
) -> None:
    """A named run the viewer cannot see ignores a marked legacy board."""
    benchmark, tasks = await _benchmark(session, count=2)
    owned = await _group(session, benchmark, tasks[:1])
    await _trial(session, owned, tasks[0], reward=1.0)
    hidden = await _group(session, benchmark, tasks[1:], submitted_by=ADMIN)
    hidden.owner_only = True
    await session.flush()
    await _trial(session, hidden, tasks[1], reward=0.0, submitted_by=ADMIN)
    benchmark_id, hidden_id = benchmark.benchmark_id, hidden.group_id
    await _store(session, benchmark)
    session.info["score_projector"] = False
    page = SimpleNamespace(benchmark_id=benchmark_id)
    await analyze_parts.mark_boards(session, [await _legacy_board(session, page)])
    await session.flush()
    named = await _rounds(client, page, group_id=str(hidden_id))
    assert named.status_code == 200, named.text
    assert named.json()["scores_updating"] is False
    whole = await _rounds(client, page)
    assert whole.json()["scores_updating"] is True


async def test_a_failed_second_store_keeps_the_first_rounds(
    session, users, monkeypatch
) -> None:
    """A store that fails while writing the header keeps the previous rounds."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=1.0)
    await _store(session, benchmark)
    assert await _stored_counts(session, benchmark.benchmark_id) == (1, 1)
    real_add = AsyncSession.add

    def _fail_header(self, obj, *args, **kwargs):
        """Raise on the stored header and add every other object."""
        if isinstance(obj, StoredBenchmarkRounds):
            raise RuntimeError("stored header failed")
        return real_add(self, obj, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "add", _fail_header)
    passed = await rebuild_benchmark(worker_sessions(session), benchmark.benchmark_id)
    assert passed.failed is True
    assert await _stored_counts(session, benchmark.benchmark_id) == (1, 1)


async def test_stored_offset_matches_the_live_page(
    client, session, users, monkeypatch
) -> None:
    """The second stored round matches the live page at the same offset."""
    benchmark, tasks = await _benchmark(session, count=1)
    higher = await _group(session, benchmark, tasks)
    lower = await _group(session, benchmark, tasks)
    await _trial(session, higher, tasks[0], reward=1.0)
    await _trial(session, lower, tasks[0], reward=0.0)
    await _store(session, benchmark)
    session.info["score_projector"] = False
    stored = await _rounds(client, benchmark, limit=1, offset=1)
    assert stored.status_code == 200, stored.text
    monkeypatch.setattr(
        "ge_api.routers.custom_benchmarks.viewer_may_read_stored_page",
        _deny_stored,
    )
    live = await _rounds(client, benchmark, limit=1, offset=1)
    assert live.status_code == 200, live.text
    assert _round_rows(live.json()) == _round_rows(stored.json())
    assert stored.json()["items"][0]["score"] == 0.0


async def test_a_bad_stored_payload_is_served_live(client, session, users) -> None:
    """A stored round payload the read cannot parse is served from the live build."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=1.0)
    await _store(session, benchmark)
    stored = await session.scalar(
        sa.select(StoredBenchmarkRoundRow).where(
            StoredBenchmarkRoundRow.benchmark_id == benchmark.benchmark_id
        )
    )
    assert stored is not None
    stored.payload = {}
    await session.flush()
    session.info["score_projector"] = False
    response = await _rounds(client, benchmark)
    assert response.status_code == 200, response.text
    assert [row["score"] for row in response.json()["items"]] == [1.0]


def _is_rounds_count(statement) -> bool:
    """A rounds total: both stored tables and a count, split or beside the page."""
    text = str(statement.compile(compile_kwargs={"literal_binds": False})).lower()
    return (
        "count(" in text
        and "stored_benchmark_round_rows" in text
        and "stored_benchmark_rounds" in text
    )


async def test_a_count_and_page_share_one_generation(
    client, session, users, monkeypatch
) -> None:
    """A generation replaced after the rounds count is not a positive empty page."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=1.0)
    await _store(session, benchmark)
    session.info["score_projector"] = False
    stored = await session.scalar(
        sa.select(StoredBenchmarkRoundRow).where(
            StoredBenchmarkRoundRow.benchmark_id == benchmark.benchmark_id
        )
    )
    assert stored is not None
    stored.score = 4.0
    stored.payload = {**stored.payload, "score": 4.0}
    await session.flush()
    real_execute = AsyncSession.execute
    real_scalar = AsyncSession.scalar
    moved = False

    async def _shift() -> None:
        """Move the generation the count already read, once."""
        nonlocal moved
        moved = True
        header = await session.get(StoredBenchmarkRounds, benchmark.benchmark_id)
        assert header is not None
        authorized_at = header.computed_at
        async with worker_sessions(session)() as nested, nested.begin():
            row = await nested.scalar(
                sa.select(StoredBenchmarkRoundRow).where(
                    StoredBenchmarkRoundRow.benchmark_id == benchmark.benchmark_id
                )
            )
            assert row is not None
            row.score = 9.9
            row.payload = {**row.payload, "score": 9.9}
            stamped = await nested.get(StoredBenchmarkRounds, benchmark.benchmark_id)
            assert stamped is not None
            stamped.computed_at = authorized_at + timedelta(seconds=5)

    async def _move_after_count_execute(self, statement, *args, **kwargs):
        """After the rounds count returns, replay it and move that generation."""
        result = await real_execute(self, statement, *args, **kwargs)
        if moved or not _is_rounds_count(statement):
            return result
        rows = result.all()
        await _shift()
        return SimpleNamespace(
            all=lambda: rows,
            one_or_none=lambda: rows[0] if rows else None,
        )

    async def _move_after_count_scalar(self, statement, *args, **kwargs):
        """After a split rounds count returns, move the generation it counted."""
        result = await real_scalar(self, statement, *args, **kwargs)
        if moved or not _is_rounds_count(statement):
            return result
        await _shift()
        return result

    monkeypatch.setattr(AsyncSession, "execute", _move_after_count_execute)
    monkeypatch.setattr(AsyncSession, "scalar", _move_after_count_scalar)
    response = await _rounds(client, benchmark)
    assert response.status_code == 200, response.text
    body = response.json()
    assert not (body["total"] > 0 and body["items"] == [])
    assert body["total"] == 1
    assert [row["score"] for row in body["items"]] == [4.0]
    assert moved is True


def test_run_scores_guide_names_the_coverage_fallback() -> None:
    """The Run scores guide says a reader coverage excludes is served live."""
    seed = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "ge_api"
        / "docs_seed"
        / "custom-benchmarks.json"
    )
    assert "when that coverage excludes the reader" in seed.read_text()
