"""A void trial in a run group's succeeded job is rerun as a slot replacement, and the
new trial counts in the same group's rounds beside the job's graded trials."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import sqlalchemy as sa
from custom_benchmark_rounds_api_support import (
    FINISHED,
    _rounds,
    _trial,
)
from run_groups_api_support import USER, _benchmark, _digest, _request

from ge_api.db.tables import (
    Job,
    JobProviderPhase,
    JobSubmission,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptInitialJob,
    RunGroupAttemptSlot,
    RunGroupSampleOrdinal,
    RunGroupTarget,
    Task,
    Trial,
    TrialReward,
)
from ge_api.services.run_outputs import LOCAL_SHIP_PHASE
from ge_api.testing import as_user
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
    VERIFIER_NOT_SCORED,
)
from ge_core.models.market import CredentialSource
from ge_core.models.trial import RewardStatus
from ge_core.ports.runner import RunStatus

VOID_EXCEPTION = "TaskImageBuildError"


async def _slots(session, group, task, job: JobSubmission, count: int) -> list:
    """`count` slots of one target all covered by `job`, as submission seeds them."""
    if await session.get(RunGroupTarget, (group.group_id, 0)) is None:
        session.add(
            RunGroupTarget(
                group_id=group.group_id, ordinal=0, harness="codex", model_name="m"
            )
        )
    slots = []
    for ordinal in range(count):
        if await session.get(RunGroupSampleOrdinal, (group.group_id, ordinal)) is None:
            session.add(
                RunGroupSampleOrdinal(
                    group_id=group.group_id,
                    sample_ordinal=ordinal,
                    n_attempts=group.n_attempts,
                )
            )
        await session.flush()
        slot = RunGroupAttemptSlot(
            slot_id=uuid4(),
            group_id=group.group_id,
            task_id=task.task_id,
            target_ordinal=0,
            sample_ordinal=ordinal,
        )
        session.add(slot)
        await session.flush()
        ids = dict(slot_id=slot.slot_id, group_id=group.group_id, task_id=task.task_id)
        session.add(RunGroupAttemptInitialJob(**ids, job_id=job.job_id))
        session.add(
            RunGroupAttemptExecution(**ids, attempt_number=0, job_id=job.job_id)
        )
        await session.flush()
        session.add(
            RunGroupAttemptCurrentExecution(
                slot_id=slot.slot_id, attempt_number=0, job_id=job.job_id
            )
        )
        await session.flush()
        slots.append(slot)
    return slots


async def _shared_job(session, group, task, *, rewards=(0.1, 0.2, 0.4), voids=2):
    """One succeeded batch job over `len(rewards) + voids` slots: graded trials and
    trials that raised `TaskImageBuildError`, as ingest writes them (null reward)."""
    job, first = await _trial(
        session, group, task, reward=rewards[0], finished_at=FINISHED
    )
    trials = [first]
    for index, reward in enumerate(rewards[1:], start=1):
        _, trial = await _trial(
            session,
            group,
            task,
            reward=reward,
            member=False,
            finished_at=FINISHED + timedelta(minutes=index),
        )
        trial.job_id = job.job_id
        trials.append(trial)
    void = []
    for index in range(voids):
        _, trial = await _trial(
            session,
            group,
            task,
            reward=None,
            member=False,
            finished_at=FINISHED + timedelta(minutes=len(rewards) + index),
        )
        trial.job_id = job.job_id
        trial.exception_type = VOID_EXCEPTION
        void.append(trial)
    await session.flush()
    await session.execute(
        sa.update(Job)
        .where(Job.job_id == job.job_id)
        .values(n_total_trials=len(rewards) + voids, n_completed_trials=len(trials))
    )
    slots = await _slots(session, group, task, job, len(rewards) + voids)
    return job, trials, void, slots


async def _replace_slot(
    session, group, task, slot, *, reward, void=False, minutes=10
) -> tuple[JobSubmission, Trial]:
    """Replace a slot's current execution with one single-trial job, as the retry
    service writes it: no `retry_of_job_id`, no `run_group_jobs` row."""
    job, trial = await _trial(
        session,
        group,
        task,
        reward=None if void else reward,
        member=False,
        finished_at=FINISHED + timedelta(minutes=minutes),
    )
    if void:
        trial.exception_type = VOID_EXCEPTION
    current = await session.get(RunGroupAttemptCurrentExecution, slot.slot_id)
    session.add(
        RunGroupAttemptExecution(
            slot_id=slot.slot_id,
            group_id=group.group_id,
            task_id=task.task_id,
            attempt_number=current.attempt_number + 1,
            job_id=job.job_id,
            predecessor_attempt_number=current.attempt_number,
            predecessor_job_id=current.job_id,
        )
    )
    await session.flush()
    current.attempt_number += 1
    current.job_id = job.job_id
    await session.flush()
    return job, trial


async def _rounds_scores(client, benchmark) -> list[tuple[int, float]]:
    """The benchmark's (round number, score) pairs, in round order."""
    page = (await _rounds(client, benchmark)).json()
    return sorted((row["round_number"], row["score"]) for row in page["items"])


# --- run-group API: retry state, operator retry, per-job retry, card counts ---


async def _group_with_voids(
    client,
    session,
    *,
    key: str,
    voids: int = 2,
    agents: tuple[str, ...] = ("nop",),
    void_at: frozenset[int] | None = None,
    failed_at: frozenset[int] = frozenset(),
    shipped: bool = True,
):
    """A group whose one four-slot job succeeded (run tree `shipped`), a trial per slot
    naming its agent; `void_at` (else the last `voids`) raised, `failed_at` failed."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key=key)
    request["run"] = {
        **request["run"],  # type: ignore[dict-item]
        "agents": list(agents),
        "n_attempts": 4 // len(agents),
    }
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    job_id = UUID(created.json()["children"][0]["job_id"])
    job = await session.get(JobSubmission, job_id)
    assert job is not None
    job.status = RunStatus.SUCCEEDED
    job.terminal_status = RunStatus.SUCCEEDED
    job.finished_at = datetime(2026, 10, 25, 12, 0, tzinfo=UTC)
    job.estimated_usd = 4.0
    if shipped:  # the worker-local lane's run tree, as `ship_run_folder` records it
        job.output_dir = f"/srv/ge/runs/{job_id}/jobs/{job_id}"
        session.add(
            JobProviderPhase(
                job_id=job_id,
                phase=LOCAL_SHIP_PHASE,
                provider=job.environment,
                external_job_name=str(job_id),
                output_digest=_digest(f"run-tree-{job_id}"),
            )
        )
    session.add(
        Job(
            job_id=job_id,
            n_total_trials=4,
            n_completed_trials=4,
            started_at=datetime(2026, 10, 25, 11, 0, tzinfo=UTC),
            finished_at=datetime(2026, 10, 25, 12, 0, tzinfo=UTC),
            harbor_payload={},
        )
    )
    entries = job.harbor_job_config["agents"]
    void_at = frozenset(range(4 - voids, 4)) if void_at is None else void_at
    trials = []
    for index in range(4):
        trial = _api_trial(job_id, tasks[0], index, void=index in void_at)
        agent = entries[index // (4 // len(agents))]
        trial.agent_name = agent["name"]
        trial.harbor_payload = {
            **trial.harbor_payload,
            "config": {"agent": agent},
            **({ATTEMPT_OUTCOME_KEY: "failed"} if index in failed_at else {}),
        }
        session.add(trial)
        trials.append(trial)
    await session.flush()
    for index, trial in enumerate(trials):
        if trial.exception_type is None and index not in failed_at:
            session.add(
                TrialReward(
                    trial_id=trial.trial_id,
                    dimension="reward",
                    value=0.5,
                    status=RewardStatus.SCORED,
                )
            )
    await session.commit()
    return group_id, job, tasks[0], trials


def _api_trial(job_id: UUID, task: Task, index: int, *, void: bool) -> Trial:
    """One trial of the launched job, void when it raised before grading."""
    finished = datetime(2026, 10, 25, 11, 30 + index, tzinfo=UTC)
    return Trial(
        trial_id=uuid4(),
        job_id=job_id,
        trial_name=f"trial-{index}",
        started_at=finished - timedelta(minutes=5),
        finished_at=finished,
        task_id=task.task_id,
        task_name=task.name,
        task_digest=task.digest,
        agent_name="nop",
        model_name="m",
        model_provider="openai",
        submitted_by=USER,
        credential_source=CredentialSource.UNKNOWN,
        exception_type=VOID_EXCEPTION if void else None,
        harbor_payload={"_ge_evidence_authority": "batch_attested"},
    )


async def _state(client, group_id: UUID) -> dict:
    """The group's retry-state body."""
    response = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _rerun(client, group_id: UUID, key: str, **body):
    """POST the operator retry for void trials only."""
    return await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": key,
            "reason_codes": ["void_trial"],
            "max_replacements": 8,
            **body,
        },
        headers=as_user(USER),
    )


async def _executions_from(
    session, job: JobSubmission
) -> list[RunGroupAttemptExecution]:
    """The replacement executions a rerun of *job* wrote."""
    return list(
        await session.scalars(
            sa.select(RunGroupAttemptExecution).where(
                RunGroupAttemptExecution.predecessor_job_id == job.job_id
            )
        )
    )


async def _finished_agent(
    client, session, *, key: str, arm: str, lane: str = "docker", kept: bool = True
) -> tuple[UUID, JobSubmission, Trial]:
    """A group whose slot-3 trial's agent finished, then the trial voided or its grader
    did not score (*arm*), on *lane*, its run tree *kept* or not."""
    group_id, job, _, trials = await _group_with_voids(
        client,
        session,
        key=key,
        void_at=frozenset({3}) if arm == "void" else frozenset(),
        failed_at=frozenset({3}) if arm == "grader-crash" else frozenset(),
        shipped=kept and lane == "docker",
    )
    if lane == "gcpbatch":  # a remote lane keeps its run as one `cas:` tree
        job.environment = lane
        job.retained_output_ref = (
            f"cas:{_digest(f'run-tree-{job.job_id}')}:{job.job_id}" if kept else None
        )
    trial = trials[3]
    trial.harbor_payload = {
        **trial.harbor_payload,
        "agent_result": {
            "n_input_tokens": 9,
            "n_cache_tokens": 0,
            "n_output_tokens": 9,
        },
        "step_results": None,
        **(
            {
                ATTEMPT_FAILURE_KEY: {
                    "phase": "verifier",
                    "code": VERIFIER_NOT_SCORED,
                    "message": "[verifier] NOT SCORED",
                    "retryable": True,
                }
            }
            if arm == "grader-crash"
            else {}
        ),
    }
    await session.commit()
    return group_id, job, trial


_RECORD_DIGEST = "sha256:" + "0" * 64
_RECORD_DOCUMENT: dict[str, object] = {"recorded": True}
