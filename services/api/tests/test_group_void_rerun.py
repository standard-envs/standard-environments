"""A void trial in a run group's succeeded job is rerun as a slot replacement, and the
new trial counts in the same group's rounds beside the job's graded trials."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from run_groups_api_support import USER, _benchmark, _digest, _request
from sqlalchemy.dialects import postgresql
from test_custom_benchmark_rounds_api import (
    FINISHED,
    _group,
    _rounds,
    _trial,
)
from test_custom_benchmark_rounds_api import (
    _benchmark as _custom_benchmark,
)

from ge_api.db.tables import (
    Job,
    JobProviderPhase,
    JobSubmission,
    RunGroup,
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
from ge_api.services.evaluation_config import UNRECORDED_REASON_TEXT, UnrecordedReason
from ge_api.services.run_outputs import LOCAL_SHIP_PHASE
from ge_api.services.trial_policy import rerunnable_trial
from ge_api.testing import as_user
from ge_core.harbor.attempt_outcome import (
    AGENT_NO_MODEL_CALLS,
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
    JUDGE_CREDENTIAL_UNUSABLE,
    NO_ANSWER,
    REFUSAL,
    SCORE_REASON_KEY,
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


async def test_replacing_a_shared_job_slot_keeps_its_counted_trials(
    client, session, users
) -> None:
    """Two replaced slots of a five-slot job must not hide its three graded trials."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    group = await _group(session, benchmark, tasks, attempts=5)
    _, graded, _, slots = await _shared_job(session, group, tasks[0])
    await _replace_slot(session, group, tasks[0], slots[3], reward=0.5)

    scores = await _rounds_scores(client, benchmark)

    assert [score for _, score in scores] == [0.1, 0.2, 0.4, 0.5]
    assert all(trial.finished_at is not None for trial in graded)


async def test_void_trial_rerun_fills_next_rounds_of_same_group(
    client, session, users
) -> None:
    """The reruns of both void trials take rounds 4 and 5 beside rounds 1-3."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    group = await _group(session, benchmark, tasks, attempts=5)
    _, _, _, slots = await _shared_job(session, group, tasks[0])
    await _replace_slot(session, group, tasks[0], slots[3], reward=0.5, minutes=10)
    await _replace_slot(session, group, tasks[0], slots[4], reward=0.6, minutes=11)

    assert await _rounds_scores(client, benchmark) == [
        (1, 0.1),
        (2, 0.2),
        (3, 0.4),
        (4, 0.5),
        (5, 0.6),
    ]


async def test_fully_replaced_single_slot_job_is_still_superseded(
    client, session, users
) -> None:
    """A job no slot runs any more is superseded by its replacement, as before."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    group = await _group(session, benchmark, tasks, attempts=1)
    job, _ = await _trial(session, group, tasks[0], reward=1.0)
    (slot,) = await _slots(session, group, tasks[0], job, 1)
    await _replace_slot(session, group, tasks[0], slot, reward=0.5)

    assert await _rounds_scores(client, benchmark) == [(1, 0.5)]


async def test_replacement_receipt_does_not_inherit_shared_job_cost(
    client, session, users
) -> None:
    """A replacement's retained usage is its own, not the shared job's five trials."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    group = await _group(session, benchmark, tasks, attempts=5)
    _, graded, void, slots = await _shared_job(session, group, tasks[0])
    _, rerun = await _replace_slot(session, group, tasks[0], slots[3], reward=0.5)
    _, rerun2 = await _replace_slot(
        session, group, tasks[0], slots[4], reward=0.6, minutes=11
    )
    for trial in (*graded, *void, rerun, rerun2):
        trial.harbor_payload = {
            **trial.harbor_payload,
            "_ge_retained_metrics": {
                "total_trajectories": 1,
                "observed_trajectories": 1,
                "known_prompt_tokens": 100,
                "prompt_tokens_covered_trajectories": 1,
                "estimated_cost_usd": 0.1,
                "estimated_trajectories": 1,
            },
        }
    await session.flush()

    page = (await _rounds(client, benchmark)).json()

    retained = {
        row["score"]: row["retained_metrics"]["total_trajectories"]
        for row in page["items"]
    }
    assert retained == {0.1: 1, 0.2: 1, 0.4: 1, 0.5: 1, 0.6: 1}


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


async def test_retry_state_counts_void_rerun_slots(client, session, users) -> None:
    """Two void trials of a succeeded job are two rerunnable slots, priced."""
    group_id, *_ = await _group_with_voids(client, session, key="void-state")

    state = await _state(client, group_id)

    assert state["void_rerun_count"] == 2
    assert state["retryable_count"] == 2
    assert state["unavailable_count"] == 0
    assert state["retryable_estimated_usd"] == "2.00000000"


async def test_operator_retry_replaces_void_deficit_only(
    client, session, users
) -> None:
    """Two single-trial replacements; the source stays; asking again does nothing."""
    group_id, job, _, _ = await _group_with_voids(client, session, key="void-rerun")

    response = await _rerun(client, group_id, "void-rerun-1")

    assert response.status_code == 202, response.text
    body = response.json()
    assert (body["affected_count"], body["created_count"]) == (2, 2)
    replacements = [
        await session.get(JobSubmission, UUID(job_id))
        for job_id in body["replacement_job_ids"]
    ]
    assert all(
        r is not None and r.harbor_job_config["n_attempts"] == 1 for r in replacements
    )
    await session.refresh(job)
    assert job.status is RunStatus.SUCCEEDED
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(RunGroupAttemptExecution)
            .where(RunGroupAttemptExecution.predecessor_job_id == job.job_id)
        )
        == 2
    )
    assert (await _state(client, group_id))["void_rerun_count"] == 0
    again = await _rerun(client, group_id, "void-rerun-2")
    assert again.status_code == 202, again.text
    assert (again.json()["affected_count"], again.json()["created_count"]) == (0, 0)


async def test_void_rerun_that_voids_again_is_rerunnable(
    client, session, users
) -> None:
    """A replacement is a one-slot job: if its only trial voids, it is rerun in turn."""
    group_id, job, task, _ = await _group_with_voids(
        client, session, key="void-again", voids=1
    )
    first = await _rerun(client, group_id, "void-again-1")
    assert first.status_code == 202, first.text
    replacement_id = UUID(first.json()["replacement_job_ids"][0])
    replacement = await session.get(JobSubmission, replacement_id)
    assert replacement is not None
    replacement.status = RunStatus.SUCCEEDED
    replacement.terminal_status = RunStatus.SUCCEEDED
    session.add(
        Job(
            job_id=replacement_id,
            n_total_trials=1,
            n_completed_trials=1,
            harbor_payload={},
        )
    )
    session.add(_api_trial(replacement_id, task, 9, void=True))
    await session.commit()

    assert (await _state(client, group_id))["void_rerun_count"] == 1
    second = await _rerun(client, group_id, "void-again-2")
    assert second.status_code == 202, second.text
    assert second.json()["created_count"] == 1
    successor = await session.scalar(
        sa.select(RunGroupAttemptExecution).where(
            RunGroupAttemptExecution.predecessor_job_id == replacement_id
        )
    )
    assert successor is not None and successor.attempt_number == 2


async def test_retry_agent_accepts_a_run_group_child(client, session, users) -> None:
    """The per-job retry of a run-group job is no longer refused: it reruns the same
    void trials through the group's replacement path and returns the first one."""
    group_id, job, _, _ = await _group_with_voids(client, session, key="void-per-job")

    response = await client.post(
        f"/jobs/{job.job_id}/retry-agent", headers=as_user(USER)
    )

    assert response.status_code == 202, response.text
    created = UUID(response.json()["job_id"])
    execution = await session.scalar(
        sa.select(RunGroupAttemptExecution).where(
            RunGroupAttemptExecution.job_id == created
        )
    )
    assert execution is not None and execution.predecessor_job_id == job.job_id
    assert (await _state(client, group_id))["void_rerun_count"] == 0


async def test_group_attempt_counts_net_of_reruns(client, session, users) -> None:
    """Reruns replace voids in the card; the four outcomes still add to the plan."""
    group_id, job, task, _ = await _group_with_voids(client, session, key="void-card")
    before = (await client.get(f"/run-groups/{group_id}", headers=as_user(USER))).json()
    assert before["attempts"]["void_count"] == 2
    assert before["attempts"]["scored_count"] == 2

    created = await _rerun(client, group_id, "void-card-1")
    for index, job_id in enumerate(created.json()["replacement_job_ids"]):
        replacement = await session.get(JobSubmission, UUID(job_id))
        assert replacement is not None
        replacement.status = RunStatus.SUCCEEDED
        replacement.terminal_status = RunStatus.SUCCEEDED
        session.add(
            Job(
                job_id=UUID(job_id),
                n_total_trials=1,
                n_completed_trials=1,
                harbor_payload={},
            )
        )
        trial = _api_trial(UUID(job_id), task, 20 + index, void=False)
        session.add(trial)
        await session.flush()
        session.add(
            TrialReward(
                trial_id=trial.trial_id,
                dimension="reward",
                value=0.9,
                status=RewardStatus.SCORED,
            )
        )
    await session.commit()

    after = (await client.get(f"/run-groups/{group_id}", headers=as_user(USER))).json()
    assert after["attempts"] == {
        "complete_count": 4,
        "scored_count": 4,
        "void_count": 0,
        "unscored_count": 0,
        "failed_count": 0,
        "no_answer_count": 0,
        "refusal_count": 0,
        "total_count": 4,
    }


async def test_group_child_and_lineage_list_void_trials_with_exception_type(
    client, session, users
) -> None:
    """The task row and the lineage card both name each void trial and its exception."""
    group_id, job, task, trials = await _group_with_voids(
        client, session, key="void-listing"
    )
    voids = {str(t.trial_id) for t in trials if t.exception_type}

    detail = (await client.get(f"/run-groups/{group_id}", headers=as_user(USER))).json()
    (child,) = detail["children"]
    assert child["outcomes"] == {"scored": 2, "void": 2, "unscored": 0, "failed": 0}
    assert {v["trial_id"] for v in child["void_trials"]} == voids
    assert {v["exception_type"] for v in child["void_trials"]} == {VOID_EXCEPTION}

    lineage = (
        await client.get(f"/run-groups/{group_id}/lineage", headers=as_user(USER))
    ).json()
    assert len(lineage["items"]) == 4
    for item in lineage["items"]:
        assert item["job_outcomes"]["void"] == 2
        assert item["job_slot_count"] == 4
    # A shared job's trial list rides on its first row only, not once per slot.
    listed = [item for item in lineage["items"] if item["void_trials"]]
    assert len(listed) == 1
    assert {v["trial_id"] for v in listed[0]["void_trials"]} == voids


@pytest.mark.parametrize("environment", ["docker", "gcpbatch"])
async def test_void_rerun_replacement_keeps_source_lane(
    client, session, users, environment
) -> None:
    """The replacement runs on the lane the source ran on, whatever the lane."""
    group_id, job, _, _ = await _group_with_voids(
        client, session, key=f"void-lane-{environment}"
    )
    job.environment = environment
    await session.commit()

    response = await _rerun(client, group_id, f"void-lane-{environment}-1")

    assert response.status_code == 202, response.text
    for job_id in response.json()["replacement_job_ids"]:
        replacement = await session.get(JobSubmission, UUID(job_id))
        assert replacement is not None and replacement.environment == environment


@pytest.mark.parametrize("via", ["group", "job"])
async def test_void_rerun_over_the_account_ceiling_is_refused_and_leaves_nothing(
    client, api_app, session, users, via
) -> None:
    """The group route and the per-job retry both put a rerun to the account ceiling;
    a refusal leaves no replacement job or execution behind."""
    from dataclasses import replace

    from ge_core.adapters.noop_meter import NoopCostMeter
    from ge_core.config import MeterSettings

    group_id, job, _, _ = await _group_with_voids(
        client, session, key=f"void-ceiling-{via}"
    )
    jobs_before = await session.scalar(
        sa.select(sa.func.count()).select_from(JobSubmission)
    )
    api_app.state.services = replace(
        api_app.state.services,
        meter=NoopCostMeter(MeterSettings(default_max_job_usd=0.01)),
    )

    response = (
        await _rerun(client, group_id, "void-ceiling-1")
        if via == "group"
        else await client.post(f"/jobs/{job.job_id}/retry-agent", headers=as_user(USER))
    )

    assert response.status_code == 402, response.text
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
        == jobs_before
    )
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(RunGroupAttemptExecution)
            .where(RunGroupAttemptExecution.predecessor_job_id == job.job_id)
        )
        == 0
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


async def test_each_void_rerun_names_the_trial_it_replaces(
    client, session, users
) -> None:
    """Every replacement records which void trial it stands for, one per trial."""
    group_id, job, _, trials = await _group_with_voids(client, session, key="void-name")

    response = await _rerun(client, group_id, "void-name-1")

    assert response.status_code == 202, response.text
    named = {e.replaces_trial_id for e in await _executions_from(session, job)}
    assert named == {t.trial_id for t in trials if t.exception_type}


@pytest.mark.parametrize("canonical_model", [None, "cheaperinference/canonical"])
async def test_void_rerun_runs_the_void_trials_own_target(
    client, session, users, canonical_model
) -> None:
    """On a two-target job a void `nop` trial is rerun as `nop`, also after ingest
    rewrote every trial's `model_name` to the route's canonical one."""
    group_id, job, _, trials = await _group_with_voids(
        client,
        session,
        key=f"void-target-{canonical_model is None}",
        agents=("nop", "oracle"),
        void_at=frozenset({0}),
    )
    if canonical_model is not None:
        for trial in trials:
            agent = {**trial.harbor_payload["config"]["agent"]}
            agent["model_name"] = canonical_model
            trial.harbor_payload = {**trial.harbor_payload, "config": {"agent": agent}}
        await session.commit()

    response = await _rerun(client, group_id, "void-target-1")

    assert response.status_code == 202, response.text
    (execution,) = await _executions_from(session, job)
    slot = await session.get(RunGroupAttemptSlot, execution.slot_id)
    replacement = await session.get(JobSubmission, execution.job_id)
    assert slot is not None and slot.target_ordinal == 0
    assert replacement is not None
    assert [a["name"] for a in replacement.harbor_job_config["agents"]] == ["nop"]
    assert execution.replaces_trial_id == trials[0].trial_id


@pytest.mark.parametrize(
    ("output", "regraded"),
    [
        # Harbor's multi-step shape (ge-x599): each step's result, none at the top.
        (
            {
                "agent_result": None,
                "step_results": [{"agent_result": {"n_input_tokens": 9}}],
            },
            True,
        ),
        # Harbor's single-step shape: `step_results` is null, the result at the top.
        ({"agent_result": {"n_input_tokens": 9}, "step_results": None}, True),
        # A step without a result cannot be regraded (`agent_outputs_recorded`): rerun.
        (
            {
                "agent_result": None,
                "step_results": [
                    {"agent_result": {"n_input_tokens": 9}},
                    {"agent_result": None},
                ],
            },
            False,
        ),
        # Harbor's `agent_skipped`: setup.sh said no agent work, no result is missing.
        (
            {
                "agent_result": None,
                "step_results": [
                    {"agent_result": {"n_input_tokens": 9}, "agent_skipped": False},
                    {"agent_result": None, "agent_skipped": True},
                ],
            },
            True,
        ),
    ],
    ids=["multi-step", "single-step", "partial-steps", "skipped-step"],
)
async def test_void_trial_with_agent_output_is_regraded_not_rerun(
    client, session, users, output, regraded
) -> None:
    """A void trial whose every agent run produced a result is listed for regrade and
    owes no rerun; one missing any result is rerun, like one that never came up."""
    group_id, _, _, trials = await _group_with_voids(
        client, session, key=f"void-graded-{len(str(output))}"
    )
    ran, never_ran = (t for t in trials if t.exception_type)
    ran.harbor_payload = {**ran.harbor_payload, **output}
    await session.commit()

    state = await _state(client, group_id)
    detail = (await client.get(f"/run-groups/{group_id}", headers=as_user(USER))).json()

    assert state["void_rerun_count"] == (1 if regraded else 2)
    listed = {v["trial_id"]: v["regrade"] for v in detail["children"][0]["void_trials"]}
    assert listed == {str(ran.trial_id): regraded, str(never_ran.trial_id): False}


def test_the_rerun_rule_reads_each_trials_rewards_once() -> None:
    """Review of issue 1870: the rerun rule checks a trial's errored rewards once, as
    before it, not a second time inside `regradable_trial`."""
    sql = str(rerunnable_trial().compile(dialect=postgresql.dialect()))
    assert sql.count(f"FROM {TrialReward.__tablename__}") == 1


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


@pytest.mark.parametrize("arm", ["void", "grader-crash"])
@pytest.mark.parametrize("kept", [True, False], ids=["kept", "not-kept"])
@pytest.mark.parametrize("lane", ["docker", "gcpbatch"])
async def test_a_trial_whose_run_kept_no_tree_is_rerun_not_regraded(
    client, session, users, lane, kept, arm
) -> None:
    """Review of issue 1870: a regrade reads the run's retained tree, so with none kept
    the trial is rerun instead, void or grader crash alike, on every lane."""
    group_id, _, trial = await _finished_agent(
        client,
        session,
        key=f"run-tree-{lane}-{kept}-{arm}",
        arm=arm,
        lane=lane,
        kept=kept,
    )

    state = await _state(client, group_id)
    detail = (await client.get(f"/run-groups/{group_id}", headers=as_user(USER))).json()

    assert state["void_rerun_count"] == (0 if kept else 1)
    (child,) = detail["children"]
    listed = [(v["trial_id"], v["outcome"], v["regrade"]) for v in child["void_trials"]]
    outcome = "failed" if arm == "grader-crash" else "void"
    assert listed == [(str(trial.trial_id), outcome, kept)]


@pytest.mark.parametrize("via", ["group", "per-job"])
@pytest.mark.parametrize("arm", ["void", "grader-crash"])
async def test_a_retry_press_writes_no_replacement_for_a_regradable_trial(
    client, session, users, arm, via
) -> None:
    """Code review, PR 1879: Retry failed and the per-job retry leave a trial whose
    agent finished unreplaced, so its answer waits for Retry grading."""
    group_id, job, trial = await _finished_agent(
        client, session, key=f"retry-press-{arm}-{via}", arm=arm
    )
    jobs_before = await session.scalar(
        sa.select(sa.func.count()).select_from(JobSubmission)
    )

    response = (
        await _rerun(client, group_id, f"retry-press-{arm}-{via}-1")
        if via == "group"
        else await client.post(f"/jobs/{job.job_id}/retry-agent", headers=as_user(USER))
    )

    if via == "group":  # the group press accepts and creates nothing
        assert response.status_code == 202, response.text
        assert response.json()["created_count"] == 0, response.text
    else:  # the per-job press finds no agent failure to retry
        assert response.status_code == 409, response.text
    assert await _executions_from(session, job) == []
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
        == jobs_before
    )
    replaced = sa.select(RunGroupAttemptExecution).where(
        RunGroupAttemptExecution.replaces_trial_id == trial.trial_id
    )
    assert await session.scalar(replaced) is None


@pytest.mark.parametrize(
    ("phase", "code", "agent_result", "regraded"),
    [
        # The grader did not score after the agent finished: its answer is regraded.
        (
            "verifier",
            VERIFIER_NOT_SCORED,
            {"n_input_tokens": 9, "n_cache_tokens": 0, "n_output_tokens": 9},
            True,
        ),
        # No agent result to grade: the agent runs again, as before.
        ("verifier", VERIFIER_NOT_SCORED, None, False),
        # The agent's own failure reruns although Harbor recorded its (empty) result.
        (
            "agent",
            AGENT_NO_MODEL_CALLS,
            {"n_input_tokens": 0, "n_cache_tokens": 0, "n_output_tokens": 0},
            False,
        ),
        # Issue 1870 names only `verifier_not_scored`: other grading failures rerun.
        (
            "verifier",
            JUDGE_CREDENTIAL_UNUSABLE,
            {"n_input_tokens": 9, "n_cache_tokens": 0, "n_output_tokens": 9},
            False,
        ),
    ],
    ids=["grader-crash", "grader-crash-no-output", "agent-failure", "judge-credential"],
)
async def test_grader_crash_after_the_agent_finished_is_regraded_not_rerun(
    client, session, users, phase, code, agent_result, regraded
) -> None:
    """A trial whose grader did not score after its agent finished is listed for
    regrade and owes no rerun; until then it counts as failed, never a scored 0."""
    group_id, _, _, trials = await _group_with_voids(
        client,
        session,
        key=f"grader-crash-{code}-{regraded}",
        void_at=frozenset(),
        failed_at=frozenset({3}),
    )
    crashed = trials[3]
    crashed.harbor_payload = {
        **crashed.harbor_payload,
        "agent_result": agent_result,
        "step_results": None,
        ATTEMPT_FAILURE_KEY: {
            "phase": phase,
            "code": code,
            "message": "[verifier] NOT SCORED",
            "retryable": True,
        },
    }
    await session.commit()

    state = await _state(client, group_id)
    detail = (await client.get(f"/run-groups/{group_id}", headers=as_user(USER))).json()

    assert state["void_rerun_count"] == (0 if regraded else 1)
    (child,) = detail["children"]
    listed = [(v["trial_id"], v["outcome"], v["regrade"]) for v in child["void_trials"]]
    assert listed == [(str(crashed.trial_id), "failed", regraded)]
    attempts = detail["attempts"]
    assert (attempts["scored_count"], attempts["failed_count"]) == (3, 1)


async def test_card_counts_and_listed_trials_follow_the_named_trial(
    client, session, users
) -> None:
    """A rerun of an older failed trial clears the failed count, and the newer void
    trial stays both counted and listed."""
    group_id, job, task, _ = await _group_with_voids(
        client, session, key="void-agree", void_at=frozenset(), failed_at=frozenset({2})
    )
    assert (await _rerun(client, group_id, "void-agree-1")).status_code == 202
    late = _api_trial(job.job_id, task, 9, void=True)
    late.harbor_payload = {**late.harbor_payload, "config": {"agent": {"name": "nop"}}}
    session.add(late)
    await session.commit()

    detail = (await client.get(f"/run-groups/{group_id}", headers=as_user(USER))).json()

    (child,) = detail["children"]
    assert (child["outcomes"]["failed"], child["outcomes"]["void"]) == (0, 1)
    assert [v["trial_id"] for v in child["void_trials"]] == [str(late.trial_id)]


async def test_repeated_per_job_retry_replays_the_first_replacement(
    client, session, users
) -> None:
    """A second Retry on a job whose void trials were all rerun returns the first
    replacement, not a 409; the shared job is still current elsewhere."""
    _, job, _, _ = await _group_with_voids(client, session, key="void-repeat")
    url = f"/jobs/{job.job_id}/retry-agent"

    first = await client.post(url, headers=as_user(USER))
    second = await client.post(url, headers=as_user(USER))

    assert first.status_code == 202, first.text
    assert second.status_code == 202, second.text
    assert second.json()["job_id"] == first.json()["job_id"]


def test_downgrade_rewrites_void_trial_wherever_the_enum_is_stored(
    database_url,
) -> None:
    """The parent revision cannot read `void_trial`, so the downgrade rewrites it in
    every `system_error_kind` column, not only operator reasons."""
    from alembic import command
    from test_migrations import _alembic_config

    from ge_api.testing import temporary_migrated_database

    with temporary_migrated_database(database_url, purpose="void-trial-down") as url:
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with engine.begin() as conn:
                conn.execute(sa.text("CREATE TABLE void_probe (r system_error_kind)"))
                conn.execute(sa.text("INSERT INTO void_probe VALUES ('void_trial')"))
            command.downgrade(_alembic_config(url), "c4f1a8e93b27")
            with engine.connect() as conn:
                stored = conn.scalar(sa.text("SELECT r::text FROM void_probe"))
        finally:
            engine.dispose()

    assert stored == "platform_failure"


async def test_a_scored_refusal_counts_and_is_named(client, session, users) -> None:
    """A scored refusal is its own run-group attempt count, not a no-answer."""
    group_id, _, _, trials = await _group_with_voids(
        client, session, key="refusal-scored"
    )
    scored = next(t for t in trials if t.exception_type is None)
    scored.harbor_payload = {**scored.harbor_payload, SCORE_REASON_KEY: REFUSAL}
    await session.commit()

    detail = (await client.get(f"/run-groups/{group_id}", headers=as_user(USER))).json()

    assert detail["attempts"]["refusal_count"] == 1
    assert detail["attempts"]["no_answer_count"] == 0
    assert detail["attempts"]["scored_count"] == 2


@pytest.mark.parametrize(
    ("reason", "later_failed_no_answer"),
    [(None, False), (NO_ANSWER, False), (REFUSAL, False), (None, True)],
    ids=["scored", "no-answer", "refusal", "later-failed-no-answer"],
)
async def test_regraded_void_trial_leaves_the_owed_list_and_counts_as_scored(
    client, session, users, reason, later_failed_no_answer
) -> None:
    """Once a trial-page regrade completes, the void trial it superseded is neither
    listed as owed nor counted void; only the counted regrade's reason counts."""
    group_id, _, task, trials = await _group_with_voids(
        client, session, key=f"void-regraded-{reason}-{later_failed_no_answer}"
    )
    ran, never_ran = (t for t in trials if t.exception_type)
    ran.harbor_payload = {
        **ran.harbor_payload,
        "step_results": [{"agent_result": {"n_input_tokens": 9}}],
    }
    regrade = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=USER,
        task_id=task.task_id,
        status=RunStatus.SUCCEEDED,
        harbor_job_config={},
        estimated_usd=None,
        retry_of_trial_id=ran.trial_id,
    )
    session.add(regrade)
    await session.flush()
    session.add(
        Job(
            job_id=regrade.job_id,
            n_total_trials=1,
            n_completed_trials=1,
            harbor_payload={},
        )
    )
    graded = _api_trial(regrade.job_id, task, 8, void=False)
    if reason:
        graded.harbor_payload = {**graded.harbor_payload, SCORE_REASON_KEY: reason}
    session.add(graded)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=graded.trial_id,
            dimension="reward",
            value=0.7,
            status=RewardStatus.SCORED,
        )
    )
    if later_failed_no_answer:
        # A later regrade that failed replaces nothing, whatever its trial recorded.
        failed = JobSubmission(
            job_id=uuid4(),
            kind="harbor_run",
            submitted_by=USER,
            task_id=task.task_id,
            status=RunStatus.FAILED,
            harbor_job_config={},
            estimated_usd=None,
            retry_of_trial_id=ran.trial_id,
            submitted_at=datetime.now(UTC) + timedelta(hours=1),
        )
        session.add(failed)
        await session.flush()
        session.add(
            Job(
                job_id=failed.job_id,
                n_total_trials=1,
                n_completed_trials=1,
                harbor_payload={},
            )
        )
        unusable = _api_trial(failed.job_id, task, 9, void=False)
        unusable.harbor_payload = {
            **unusable.harbor_payload,
            SCORE_REASON_KEY: NO_ANSWER,
        }
        session.add(unusable)
    await session.commit()

    detail = (await client.get(f"/run-groups/{group_id}", headers=as_user(USER))).json()

    (child,) = detail["children"]
    assert child["outcomes"] == {"scored": 3, "void": 1, "unscored": 0, "failed": 0}
    assert [v["trial_id"] for v in child["void_trials"]] == [str(never_ran.trial_id)]
    assert (await _state(client, group_id))["void_rerun_count"] == 1
    assert detail["attempts"]["no_answer_count"] == int(reason == NO_ANSWER)
    assert detail["attempts"]["refusal_count"] == int(reason == REFUSAL)


def test_an_ambiguous_target_match_pairs_no_slot() -> None:
    """When a trial's model was rewritten and two entries share its agent and kwargs
    but not their model, no target is guessed; one same-model entry still matches."""
    from ge_api.services.run_group_retries import _agent_indices

    entries = [
        {"name": "codex", "model_name": "openai/a", "kwargs": {}},
        {"name": "codex", "model_name": "openai/b", "kwargs": {}},
    ]
    rewritten = {"name": "codex", "model_name": "canonical/b", "kwargs": {}}

    assert _agent_indices(rewritten, entries) == []
    assert _agent_indices({**rewritten, "model_name": "openai/b"}, entries) == [1]


async def test_a_group_lock_reads_a_cancel_committed_after_the_group_was_loaded(
    client, session, users
) -> None:
    """The per-job retry loads the group before locking it; the lock must see a cancel
    committed in between, or a retry launches after the group was cancelled."""
    from ge_api.services.run_group_retries import _locked_run_group

    group_id, _, _, _ = await _group_with_voids(
        client, session, key="void-stale-cancel"
    )
    group = await session.get(RunGroup, UUID(str(group_id)))
    assert group is not None and group.cancel_requested_at is None
    await session.execute(
        sa.update(RunGroup)
        .where(RunGroup.group_id == group.group_id)
        .values(cancel_requested_at=sa.func.now())
        .execution_options(synchronize_session=False)
    )

    locked = await _locked_run_group(session, group.group_id)

    assert locked is group
    assert locked.cancel_requested_at is not None


_RECORD_DIGEST = "sha256:" + "0" * 64
_RECORD_DOCUMENT: dict[str, object] = {"recorded": True}


@pytest.mark.parametrize("case", ["fixed", "lost", "void", "unfinished"])
async def test_a_group_counts_a_regraded_trials_reason_from_its_replacement(
    client, session, users, case
) -> None:
    """A completed regrade of a scored or void trial is the grade the leaderboard
    counts, so the group names its reason unless it never finished (PR 1848 reviews)."""
    group_id, _job, task, trials = await _group_with_voids(
        client, session, key=f"unrecorded-regraded-{case}"
    )
    replacement_unrecorded = case != "fixed"
    original, sibling = (trials[3] if case == "void" else trials[0]), trials[1]
    sibling.evaluation_config_digest = _RECORD_DIGEST
    sibling.evaluation_config = _RECORD_DOCUMENT
    regrade = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=USER,
        task_id=task.task_id,
        status=RunStatus.SUCCEEDED,
        harbor_job_config={},
        estimated_usd=None,
        retry_of_trial_id=original.trial_id,
    )
    session.add(regrade)
    await session.flush()
    session.add(
        Job(
            job_id=regrade.job_id,
            n_total_trials=1,
            n_completed_trials=1,
            harbor_payload={},
        )
    )
    replacement = _api_trial(regrade.job_id, task, 8, void=False)
    if case == "unfinished":
        replacement.finished_at = None
    if replacement_unrecorded:
        # "lost": the original had a record; "void": the scored trials all have one.
        recorded = trials[0] if case == "void" else original
        recorded.evaluation_config_digest = _RECORD_DIGEST
        recorded.evaluation_config = _RECORD_DOCUMENT
        replacement.evaluation_config_unrecorded = "judge_model_unnamed"
    else:
        original.evaluation_config_unrecorded = "cli_version_missing"
        replacement.evaluation_config_digest = _RECORD_DIGEST
        replacement.evaluation_config = _RECORD_DOCUMENT
    session.add(replacement)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=replacement.trial_id,
            dimension="reward",
            value=0.7,
            status=RewardStatus.SCORED,
        )
    )
    await session.commit()

    body = (await client.get(f"/run-groups/{group_id}", headers=as_user(USER))).json()

    assert body["leaderboard_unrecorded"] == (
        [
            {
                "reason": "judge_model_unnamed",
                "text": "The judge's model was left to its CLI and never named.",
                "count": 1,
            }
        ]
        if replacement_unrecorded and case != "unfinished"
        else []
    )


async def test_the_observability_snapshot_names_why_a_scored_trial_has_no_record(
    client, session, users
) -> None:
    """The snapshot's trials carry the trial page's reason: a scored trial with no
    record names it; a void trial and a recorded one name none (Actions review)."""
    group_id, _job, _task, trials = await _group_with_voids(
        client, session, key="unrecorded-observability"
    )
    trials[0].evaluation_config_unrecorded = "cli_version_missing"
    trials[1].evaluation_config_digest = _RECORD_DIGEST
    trials[1].evaluation_config = _RECORD_DOCUMENT
    trials[3].evaluation_config_unrecorded = "cli_version_missing"  # void
    await session.commit()

    result = await client.get(
        f"/observability/run_group/{group_id}", headers=as_user(USER)
    )

    assert result.status_code == 200, result.text
    named = {
        trial_id: read["leaderboard_unrecorded"]
        for trial_id, read in result.json()["trials"].items()
    }
    assert named[str(trials[0].trial_id)] == {
        "reason": "cli_version_missing",
        "text": UNRECORDED_REASON_TEXT[UnrecordedReason.CLI_VERSION_MISSING],
    }
    assert named[str(trials[1].trial_id)] is None
    assert named[str(trials[3].trial_id)] is None


async def test_an_unfinished_scored_trial_names_no_reason_on_any_read(
    client, session, users
) -> None:
    """A scored trial with no `finished_at` is one `counted_trial` leaves off every
    board, so neither its page, its group, its run nor the snapshot names a reason."""
    group_id, job, _task, trials = await _group_with_voids(
        client, session, key="unrecorded-unfinished"
    )
    trials[0].evaluation_config_unrecorded = "cli_version_missing"
    trials[1].evaluation_config_unrecorded = "judge_model_unnamed"
    trials[1].finished_at = None
    await session.commit()
    named = {
        "reason": "cli_version_missing",
        "text": UNRECORDED_REASON_TEXT[UnrecordedReason.CLI_VERSION_MISSING],
    }

    trial = await client.get(f"/trials/{trials[1].trial_id}", headers=as_user(USER))
    group = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))
    runs = await client.get("/runs", headers=as_user(USER))
    snapshot = await client.get(
        f"/observability/run_group/{group_id}", headers=as_user(USER)
    )

    assert trial.json()["leaderboard_unrecorded"] is None
    assert group.json()["leaderboard_unrecorded"] == [{**named, "count": 1}]
    [row] = [i for i in runs.json()["items"] if i["job_id"] == str(job.job_id)]
    assert row["evaluation_configuration_unrecorded"] == [{**named, "count": 1}]
    by_trial = snapshot.json()["trials"]
    assert by_trial[str(trials[0].trial_id)]["leaderboard_unrecorded"] == named
    assert by_trial[str(trials[1].trial_id)]["leaderboard_unrecorded"] is None


async def test_a_group_counts_its_scored_trials_no_leaderboard_can_record(
    client, session, users
) -> None:
    """The group names why each scored trial has no record; void ones don't count."""
    group_id, _job, _task, trials = await _group_with_voids(
        client, session, key="unrecorded"
    )
    trials[0].evaluation_config_unrecorded = "judge_model_unnamed"
    trials[3].evaluation_config_unrecorded = "judge_model_unnamed"  # void
    await session.commit()

    body = (await client.get(f"/run-groups/{group_id}", headers=as_user(USER))).json()

    assert body["leaderboard_unrecorded"] == [
        {
            "reason": None,
            "text": "No reason was stored.",
            "count": 1,
        },
        {
            "reason": "judge_model_unnamed",
            "text": "The judge's model was left to its CLI and never named.",
            "count": 1,
        },
    ]
