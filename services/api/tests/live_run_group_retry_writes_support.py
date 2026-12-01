"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from custom_benchmark_rounds_api_support import OWNER, _benchmark, _digest, _group
from test_live_changes import _heard, _sent

from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    Job,
    JobGatewayRoute,
    JobProviderPhase,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptInitialJob,
    RunGroupAttemptSlot,
    RunGroupJob,
    RunGroupSampleOrdinal,
    RunGroupTarget,
    Task,
    Trial,
    TrialReward,
    User,
)
from ge_api.services.run_outputs import LOCAL_SHIP_PHASE
from ge_core.models.trial import CredentialSource
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus


def _job_of(task: Task, status: RunStatus = RunStatus.PENDING) -> JobSubmission:
    """A run of *task* by its owner, as submission writes it."""
    return JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=OWNER,
        task_id=task.task_id,
        status=status,
        harbor_job_config={},
    )


def _trial_of(job: JobSubmission, task: Task, name: str) -> Trial:
    """One ingested trial of *job*, with no reward yet."""
    return Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        trial_name=name,
        task_id=task.task_id,
        task_name=task.name,
        agent_name="codex",
        harbor_payload={},
        credential_source=CredentialSource.BYO_API_KEY,
    )


def _completed_agent_payload() -> dict[str, Any]:
    """A recorded successful agent, before its grader produces a reward."""
    return {
        "agent_result": {
            "n_input_tokens": 17,
            "n_cache_tokens": 0,
            "n_output_tokens": 12,
            "cost_usd": None,
            "rollout_details": None,
            "metadata": None,
        },
        "agent_execution": {
            "started_at": "2026-08-22T03:33:15.501816Z",
            "finished_at": "2026-08-22T03:33:15.501885Z",
        },
        "exception_info": None,
    }


def _failed_grader_with_shipped_output(seed, job: JobSubmission) -> None:
    """Record a failed Docker grader and its shipped agent output."""
    job.status, job.failure_stage = RunStatus.FAILED, "grader"
    job.output_dir = f"/work/jobs/{job.job_id}"
    job.retained_output_ref = f"cas:{_digest('agent-output')}:{job.job_id}"
    job.finished_at = sa.func.now()
    seed.add(
        JobProviderPhase(
            job_id=job.job_id,
            phase=LOCAL_SHIP_PHASE,
            provider="docker",
            external_job_name=str(job.job_id),
            output_digest=_digest("run-tree"),
        )
    )


def _campaign_row(benchmark: CustomBenchmark, status: str = "open") -> dict[str, Any]:
    """An owner's campaign on *benchmark*, as a start writes it."""
    return dict(
        campaign_id=uuid4(),
        custom_benchmark_id=benchmark.benchmark_id,
        started_by=OWNER,
        status=status,
        setup={},
        harness="codex",
        harness_version="0.155.0",
        provider="openai",
        model="gpt-5.4-mini",
        task_total=2,
    )


def _tile(campaign: Campaign, task: Task, ordinal: int) -> CampaignTask:
    """*campaign*'s open tile for *task*, as a start writes it."""
    return CampaignTask(
        campaign_id=campaign.campaign_id,
        task_id=task.task_id,
        ordinal=ordinal,
        task_name=task.name,
        state="open",
    )


async def _retry_group(factory) -> SimpleNamespace:
    """Campaign group: slot A ran `j1` (current) then `j2`, slot B `j3`; `j1` kept `tr`;
    `j4`, `j5` serve no slot; a groupless benchmark holds `t3` and `t2`'s next, `t4`."""
    async with factory() as seed:
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        benchmark, (t1, t2) = await _benchmark(seed, count=2)
        groupless, (t3, t4) = await _benchmark(seed, count=2)
        # A tile moves only to its task's newer version (`follow_new_versions`).
        t4.name, t4.version = t2.name, t2.version + 1
        campaign = Campaign(**_campaign_row(benchmark))
        seed.add(campaign)
        await seed.flush()
        seed.add(_tile(campaign, t1, 0))
        group = await _group(seed, benchmark, [t1, t2])
        group.campaign_id = campaign.campaign_id
        seed.add(RunGroupTarget(group_id=group.group_id, ordinal=0, harness="codex"))
        seed.add(
            RunGroupSampleOrdinal(
                group_id=group.group_id, sample_ordinal=0, n_attempts=1
            )
        )
        j1, j2, j4 = _job_of(t1, RunStatus.RUNNING), _job_of(t1), _job_of(t1)
        j3, j5 = _job_of(t2), _job_of(t2)
        seed.add_all((j1, j2, j3, j4, j5))
        await seed.flush()
        slots = {}
        for name, task, job in (("a", t1, j1), ("b", t2, j3)):
            slot = RunGroupAttemptSlot(
                slot_id=uuid4(),
                group_id=group.group_id,
                task_id=task.task_id,
                target_ordinal=0,
                sample_ordinal=0,
            )
            seed.add(slot)
            seed.add(
                RunGroupJob(
                    group_id=group.group_id, task_id=task.task_id, job_id=job.job_id
                )
            )
            await seed.flush()
            ids = dict(
                slot_id=slot.slot_id, group_id=group.group_id, task_id=task.task_id
            )
            seed.add(RunGroupAttemptInitialJob(**ids, job_id=job.job_id))
            seed.add(
                RunGroupAttemptExecution(**ids, attempt_number=0, job_id=job.job_id)
            )
            slots[name] = slot
        await seed.flush()
        a = slots["a"]
        seed.add(
            RunGroupAttemptExecution(
                slot_id=a.slot_id,
                group_id=group.group_id,
                task_id=t1.task_id,
                attempt_number=1,
                job_id=j2.job_id,
                predecessor_attempt_number=0,
                predecessor_job_id=j1.job_id,
            )
        )
        seed.add(
            RunGroupAttemptCurrentExecution(
                slot_id=a.slot_id, attempt_number=0, job_id=j1.job_id
            )
        )
        # Ingest writes Harbor's row before its trials; `j3` has none yet.
        seed.add_all(Job(job_id=j.job_id, harbor_payload={}) for j in (j1, j2))
        await seed.flush()
        tr = _trial_of(j1, t1, "kept")
        seed.add(tr)
        await seed.commit()
    return SimpleNamespace(
        group=group,
        campaign=campaign,
        groupless=groupless,
        t1=t1,
        t2=t2,
        t3=t3,
        t4=t4,
        a=a,
        b=slots["b"],
        tr=tr,
        j1=j1,
        j2=j2,
        j3=j3,
        j4=j4,
        j5=j5,
    )


#: One write: its label, the watched columns it changes, the statement, and the group
#: whose retry state it must wake (None: it must wake none).
RetryWrite = tuple[str, frozenset[str], Any, UUID | None]


def _retry_writes(s: SimpleNamespace) -> dict[str, list[RetryWrite]]:
    """Per table, writes to `_retry_group`'s rows as production makes them: an insert,
    an unrelated column, each watched column changed, and a delete."""
    g, now = s.group.group_id, sa.func.now()
    j1, tr, other = s.j1.job_id, s.tr.trial_id, uuid4()

    def watched(statement: Any, *columns: str, group: UUID = g) -> RetryWrite:
        """A write of *columns* (none: an insert or delete) that must wake *group*."""
        label = ", ".join(columns) or type(statement).__name__.lower()
        return label, frozenset(columns), statement, group

    def unrelated(statement: Any, column: str) -> RetryWrite:
        """A write that must wake no retry state: of an unwatched *column*, or of a
        row no group reads."""
        return f"unrelated {column}", frozenset(), statement, None

    job = sa.update(JobSubmission).where(JobSubmission.job_id == j1)
    route = sa.update(JobGatewayRoute).where(JobGatewayRoute.job_id == j1)
    phase = sa.update(JobProviderPhase).where(JobProviderPhase.job_id == j1)
    agent = phase.where(JobProviderPhase.phase == "agent")
    trial = sa.update(Trial).where(Trial.trial_id == other)
    reward = sa.update(TrialReward).where(TrialReward.trial_id == tr)
    group = sa.update(RunGroup).where(RunGroup.group_id == g)
    replacement = (
        RunGroupAttemptExecution.slot_id == s.a.slot_id,
        RunGroupAttemptExecution.attempt_number == 1,
    )
    execution = sa.update(RunGroupAttemptExecution).where(*replacement)
    b_retry = (
        RunGroupAttemptExecution.slot_id == s.b.slot_id,
        RunGroupAttemptExecution.attempt_number == 1,
    )
    current = sa.update(RunGroupAttemptCurrentExecution)
    bench, c = s.group.custom_benchmark_id, s.campaign.campaign_id
    member = sa.update(CustomBenchmarkTask).where(
        CustomBenchmarkTask.benchmark_id == bench
    )
    tile = sa.update(CampaignTask).where(CampaignTask.campaign_id == c)
    joinless = _campaign_row(s.groupless, status="starting")
    return {
        "custom_benchmark_tasks": [
            watched(
                sa.insert(CustomBenchmarkTask).values(
                    benchmark_id=bench,
                    ordinal=2,
                    task_id=s.t3.task_id,
                    task_digest=s.t3.digest,
                )
            ),
            unrelated(
                sa.update(CustomBenchmarkTask)
                .where(
                    CustomBenchmarkTask.benchmark_id == s.groupless.benchmark_id,
                    CustomBenchmarkTask.task_id == s.t4.task_id,
                )
                .values(ordinal=5),
                "ordinal of a benchmark no group ran",
            ),
            watched(
                member.where(CustomBenchmarkTask.task_id == s.t1.task_id).values(
                    ordinal=5
                ),
                "ordinal",
            ),
            # A task fix moves a member's task and digest together (FK).
            watched(
                member.where(CustomBenchmarkTask.task_id == s.t2.task_id).values(
                    task_id=s.t4.task_id, task_digest=s.t4.digest
                ),
                "task_id",
                "task_digest",
            ),
            watched(
                sa.delete(CustomBenchmarkTask).where(
                    CustomBenchmarkTask.benchmark_id == bench,
                    CustomBenchmarkTask.task_id == s.t3.task_id,
                )
            ),
        ],
        "campaign_tasks": [
            watched(
                sa.insert(CampaignTask).values(
                    campaign_id=c,
                    task_id=s.t2.task_id,
                    ordinal=1,
                    task_name=s.t2.name,
                    state="open",
                )
            ),
            unrelated(
                tile.where(CampaignTask.task_id == s.t1.task_id).values(return_count=1),
                "return_count",
            ),
            # A claim names its contributor with the state (CHECK).
            watched(
                tile.where(CampaignTask.task_id == s.t1.task_id).values(
                    state="claimed", contributor_user_id=OWNER
                ),
                "state = 'open'",
            ),
            unrelated(
                tile.where(CampaignTask.task_id == s.t1.task_id).values(
                    state="running"
                ),
                "state claimed to running",
            ),
            unrelated(
                tile.where(CampaignTask.task_id == s.t1.task_id).values(
                    state="finished", reward=1.0
                ),
                "state running to finished",
            ),
            watched(
                tile.where(CampaignTask.task_id == s.t2.task_id).values(
                    task_id=s.t4.task_id
                ),
                "task_id",
            ),
            watched(
                sa.delete(CampaignTask).where(
                    CampaignTask.campaign_id == c,
                    CampaignTask.task_id == s.t4.task_id,
                )
            ),
        ],
        "campaigns": [
            unrelated(
                sa.insert(Campaign).values(**joinless), "campaign no group joined"
            ),
            unrelated(
                sa.update(Campaign)
                .where(Campaign.campaign_id == c)
                .values(running_count=1),
                "running_count",
            ),
            watched(
                sa.update(Campaign)
                .where(Campaign.campaign_id == c)
                .values(status="complete"),
                "status",
            ),
            unrelated(
                sa.delete(Campaign).where(
                    Campaign.campaign_id == joinless["campaign_id"]
                ),
                "delete of a campaign no group joined",
            ),
        ],
        "job_submissions": [
            # A trial-page regrade of the group's trial joins no group itself.
            watched(
                sa.insert(JobSubmission).values(
                    job_id=other,
                    kind="harbor_run",
                    submitted_by=OWNER,
                    status=RunStatus.PENDING,
                    harbor_job_config={},
                    retry_of_trial_id=tr,
                )
            ),
            unrelated(
                job.values(external_ref="batch/projects/p/jobs/j"), "external_ref"
            ),
            watched(job.values(status=RunStatus.FAILED), "status"),
            watched(job.values(finished_at=now), "finished_at"),
            watched(job.values(cancel_requested_at=now), "cancel_requested_at"),
            watched(job.values(terminal_status=RunStatus.SUCCEEDED), "terminal_status"),
            watched(job.values(failure_stage="grader"), "failure_stage"),
            watched(
                job.values(failure_reason="terminal_result_processing_failed"),
                "failure_reason",
            ),
            watched(job.values(failure_retryable=True), "failure_retryable"),
            watched(
                job.values(retained_output_ref="cas://agent-output"),
                "retained_output_ref",
            ),
            watched(job.values(purged_at=now), "purged_at"),
            watched(sa.delete(JobSubmission).where(JobSubmission.job_id == other)),
        ],
        "jobs": [
            watched(sa.insert(Job).values(job_id=s.j3.job_id, harbor_payload={})),
            watched(
                sa.update(Job)
                .where(Job.job_id == s.j3.job_id)
                .values(n_total_trials=2),
                "n_total_trials",
            ),
            unrelated(
                sa.update(Job)
                .where(Job.job_id == s.j3.job_id)
                .values(harbor_payload={"note": "unwatched"}),
                "harbor_payload",
            ),
            watched(sa.delete(Job).where(Job.job_id == s.j3.job_id)),
        ],
        "job_gateway_routes": [
            watched(
                sa.insert(JobGatewayRoute).values(
                    job_id=j1,
                    gateway_id="https://gateway.example",
                    key_alias=str(j1),
                    model="model",
                    secret_ref=f"secret://gateway/{j1}",
                )
            ),
            unrelated(route.values(model="other"), "model"),
            watched(route.values(judge_model="sh-0a1b2c3d-ownjudge"), "judge_model"),
            watched(sa.delete(JobGatewayRoute).where(JobGatewayRoute.job_id == j1)),
        ],
        "job_provider_phases": [
            watched(
                sa.insert(JobProviderPhase).values(
                    job_id=j1,
                    phase=LOCAL_SHIP_PHASE,
                    provider="docker",
                    external_job_name=str(j1),
                )
            ),
            unrelated(phase.values(state="SUCCEEDED"), "state"),
            # A remote lane reports its other phases; the read keeps the grader's tree.
            unrelated(
                sa.insert(JobProviderPhase).values(
                    job_id=j1, phase="agent", provider="gcpbatch", external_job_name="a"
                ),
                "insert of another phase",
            ),
            unrelated(
                agent.values(output_digest=_digest("agent-tree")),
                "output_digest of another phase",
            ),
            unrelated(
                sa.delete(JobProviderPhase).where(
                    JobProviderPhase.job_id == j1, JobProviderPhase.phase == "agent"
                ),
                "delete of another phase",
            ),
            watched(phase.values(output_digest=_digest("run-tree")), "output_digest"),
            watched(sa.delete(JobProviderPhase).where(JobProviderPhase.job_id == j1)),
        ],
        "trials": [
            watched(
                sa.insert(Trial).values(
                    trial_id=other,
                    job_id=j1,
                    trial_name="another",
                    task_id=s.t1.task_id,
                    task_name=s.t1.name,
                    agent_name="codex",
                    harbor_payload={},
                    credential_source=CredentialSource.BYO_API_KEY,
                )
            ),
            unrelated(trial.values(n_output_tokens=7), "n_output_tokens"),
            watched(trial.values(job_id=s.j2.job_id), "job_id"),
            watched(trial.values(finished_at=now), "finished_at"),
            watched(
                trial.values(exception_type="TaskImageBuildError"), "exception_type"
            ),
            watched(
                trial.values(harbor_payload={"attempt_outcome": "failed"}),
                "harbor_payload",
            ),
            watched(trial.values(task_id=s.t2.task_id), "task_id"),
            watched(sa.delete(Trial).where(Trial.trial_id == other)),
        ],
        "trial_rewards": [
            watched(
                sa.insert(TrialReward).values(
                    trial_id=tr, dimension="reward", value=1, status="scored"
                )
            ),
            unrelated(reward.values(value=0.5), "value"),
            watched(reward.values(dimension="accuracy"), "dimension"),
            watched(
                reward.values(
                    status="errored", value=None, error="judge died", kind="judge"
                ),
                "status",
            ),
            watched(sa.delete(TrialReward).where(TrialReward.trial_id == tr)),
        ],
        "run_groups": [
            watched(
                sa.insert(RunGroup).values(
                    group_id=other,
                    custom_benchmark_id=s.group.custom_benchmark_id,
                    dataset_manifest_digest=_digest("manifest"),
                    submitted_by=OWNER,
                    idempotency_key=uuid4().hex,
                    request_digest=_digest(f"request-{other}"),
                    task_set_digest=_digest("set"),
                    n_attempts=1,
                    selected_task_count=1,
                    target_count=1,
                    retry_max_retries=0,
                    retry_spend_ceiling_usd=Decimal(0),
                    planned_trial_count=1,
                    environment="docker",
                ),
                group=other,
            ),
            unrelated(group.values(paused_at=now), "paused_at"),
            watched(group.values(cancel_requested_at=now), "cancel_requested_at"),
            watched(group.values(reopened_at=now), "reopened_at"),
            watched(
                group.values(launch_request={"selection_mode": "all", "run": {}}),
                "launch_request",
            ),
            # As its campaign's delete leaves it (`ondelete="SET NULL"`).
            watched(group.values(campaign_id=None), "campaign_id"),
            watched(sa.delete(RunGroup).where(RunGroup.group_id == other), group=other),
        ],
        "run_group_attempt_executions": [
            watched(
                sa.insert(RunGroupAttemptExecution).values(
                    slot_id=s.b.slot_id,
                    group_id=g,
                    task_id=s.t2.task_id,
                    attempt_number=1,
                    job_id=s.j5.job_id,
                    predecessor_attempt_number=0,
                    predecessor_job_id=s.j3.job_id,
                )
            ),
            unrelated(execution.values(next_attempt_at=now), "next_attempt_at"),
            watched(execution.values(job_id=s.j4.job_id), "job_id"),
            watched(
                execution.values(
                    automatic_retry_decision="retry_count_exhausted",
                    automatic_retry_evaluated_at=now,
                ),
                "automatic_retry_decision",
            ),
            watched(execution.values(replaces_trial_id=tr), "replaces_trial_id"),
            watched(sa.delete(RunGroupAttemptExecution).where(*b_retry)),
        ],
        "run_group_attempt_current_executions": [
            watched(
                sa.insert(RunGroupAttemptCurrentExecution).values(
                    slot_id=s.b.slot_id, attempt_number=0, job_id=s.j3.job_id
                )
            ),
            unrelated(
                current.where(
                    RunGroupAttemptCurrentExecution.slot_id == s.a.slot_id
                ).values(updated_at=now),
                "updated_at",
            ),
            # A slot's current execution moves its attempt and job together (FK).
            watched(
                current.where(
                    RunGroupAttemptCurrentExecution.slot_id == s.a.slot_id
                ).values(attempt_number=1, job_id=s.j2.job_id),
                "attempt_number",
                "job_id",
            ),
            watched(
                sa.delete(RunGroupAttemptCurrentExecution).where(
                    RunGroupAttemptCurrentExecution.slot_id == s.b.slot_id
                )
            ),
        ],
    }


async def _woken(engine, factory, statement: Any) -> set[str]:
    """The `run_group_retry:` subjects one committed *statement* sends."""
    async with _heard(engine) as heard, factory() as writer:
        await writer.execute(statement)
        await writer.commit()
        sent = await _sent(writer, heard)
    return {s for s in sent if s.startswith("run_group_retry:")}
