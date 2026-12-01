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
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    DraftRevision,
    Job,
    JobSubmission,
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
    Task,
    TaskDraft,
    Trial,
    TrialReward,
)
from ge_api.testing import (
    as_user,
)
from ge_core.harbor.attempt_outcome import TIMEOUT_ZERO_KEY
from ge_core.models.market import CredentialSource
from ge_core.models.trial import CostMeasurementSource, RewardStatus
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


async def _members(client, benchmark: CustomBenchmark) -> list[dict]:
    """GET the benchmark's member tasks as its owner."""
    response = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/tasks", headers=as_user(OWNER)
    )
    assert response.status_code == 200, response.text
    return response.json()["items"]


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


def _uses_private_round_scores(statements: list[str]) -> bool:
    """Whether a logged statement built the live rounds CTE."""
    return any("private_round_scores" in statement for statement in statements)
