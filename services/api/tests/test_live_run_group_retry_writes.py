"""Live retry state on real writes: each watched write, and each member, tile, campaign
and rerun write, wakes exactly the groups whose retry state it changes."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import OWNER, _benchmark, _digest, _group
from run_groups_api_support import _benchmark as _library
from sqlalchemy.dialects.postgresql.dml import Insert, OnConflictDoUpdate
from sqlalchemy.ext.asyncio import async_sessionmaker
from statement_columns import raising_unplaced, statement_columns
from test_live_changes import _heard, _sent
from test_live_run_group_retry import RETRY_PLACES, RETRY_READ

from ge_api.db.base import Base
from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    Job,
    JobCredential,
    JobEnv,
    JobGatewayRoute,
    JobProviderPhase,
    JobSandboxGpu,
    JobSandboxImage,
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
    UserCredential,
)
from ge_api.services.results import ingest_trial_result
from ge_api.services.run_group_retries import read_run_group_operator_retry_state
from ge_api.services.run_outputs import LOCAL_SHIP_PHASE
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialRole,
)
from ge_core.models.task import TaskVisibility
from ge_core.models.trial import CredentialSource
from ge_core.ports.identity import Principal, Role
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


@pytest.mark.parametrize("table", sorted(RETRY_READ))
async def test_each_watched_write_wakes_its_groups_retry_state_alone(
    isolated_engine, table: str
) -> None:
    """A committed write of each `RETRY_READ` fact, an insert and a delete each send the
    right group's `run_group_retry:`; a write of an unrelated column sends none."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    writes = _retry_writes(await _retry_group(factory))[table]
    assert {c for _, columns, _, _ in writes for c in columns} == set(RETRY_READ[table])
    assert {type(statement) for _, _, statement, _ in writes} == {
        sa.Insert,
        sa.Update,
        sa.Delete,
    }
    assert any(group is None for *_, group in writes), table
    wrong = []
    async with _heard(isolated_engine) as heard, factory() as writer:
        for label, _, statement, group in writes:
            await writer.execute(statement)
            await writer.commit()
            sent = await _sent(writer, heard)
            retry = {s for s in sent if s.startswith("run_group_retry:")}
            if retry != ({f"run_group_retry:{group}"} if group else set()):
                wrong.append(f"{label} sent {sorted(retry)}")
    assert not wrong, f"{table}: " + "; ".join(wrong)


async def _woken(engine, factory, statement: Any) -> set[str]:
    """The `run_group_retry:` subjects one committed *statement* sends."""
    async with _heard(engine) as heard, factory() as writer:
        await writer.execute(statement)
        await writer.commit()
        sent = await _sent(writer, heard)
    return {s for s in sent if s.startswith("run_group_retry:")}


async def test_a_member_write_wakes_compared_and_cancelled_groups_too(
    isolated_engine, tmp_path: Path
) -> None:
    """A compared or cancelled group's Run again reads its benchmark's members, so a
    member write wakes every group on the benchmark and no other."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    s = await _retry_group(factory)
    async with factory() as seed:
        benchmark = await seed.get(CustomBenchmark, s.group.custom_benchmark_id)
        assert benchmark is not None
        compared = await _group(seed, benchmark, [s.t1])
        compared.comparison_id = uuid4()
        cancelled = await _group(seed, benchmark, [s.t1])
        cancelled.cancel_requested_at = sa.func.now()
        elsewhere = await _group(seed, s.groupless, [s.t3])
        await seed.commit()
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    storage = LocalFileStorage(tmp_path)

    async def can_run_again() -> list[bool]:
        """Run again for the compared and the cancelled group, as the owner reads it."""
        async with factory() as reader:
            return [
                (
                    await read_run_group_operator_retry_state(
                        reader, group.group_id, owner, storage
                    )
                ).can_run_again
                for group in (compared, cancelled)
            ]

    assert await can_run_again() == [True, True]
    woken = await _woken(
        isolated_engine,
        factory,
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id
        ),
    )
    assert woken == {
        f"run_group_retry:{g}"
        for g in (s.group.group_id, compared.group_id, cancelled.group_id)
    }
    assert f"run_group_retry:{elsewhere.group_id}" not in woken
    assert await can_run_again() == [False, False]


@pytest.mark.parametrize(
    "write", ["tile delete", "claimed tile delete", "campaign complete"]
)
async def test_a_campaign_write_wakes_a_cancelled_joiners_group_it_retries(
    isolated_engine, tmp_path: Path, write: str
) -> None:
    """A cancelled joiner's group retries a pinned tile, open or not, that it may not
    otherwise run: unpinning the tile wakes it; a campaign write wakes every group."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    s = await _retry_group(factory)
    joiner = "joiner"
    async with factory() as seed:
        seed.add(User(user_id=joiner, role=Role.CONTRIBUTOR, display_name="Joiner"))
        benchmark = await seed.get(CustomBenchmark, s.group.custom_benchmark_id)
        assert benchmark is not None
        # Published, so its campaign is readable; private `t3` is pinned, not a member.
        benchmark.visibility, benchmark.published_at = "public", sa.func.now()
        pinned = await seed.get(Task, s.t3.task_id)
        assert pinned is not None
        pinned.visibility = TaskVisibility.PRIVATE
        tile = _tile(s.campaign, s.t3, 1)
        if write == "claimed tile delete":
            tile.state, tile.contributor_user_id = "claimed", OWNER
        seed.add(tile)
        joined = await _group(seed, benchmark, [s.t3], submitted_by=joiner)
        joined.campaign_id = s.campaign.campaign_id
        joined.cancel_requested_at = sa.func.now()
        seed.add(RunGroupTarget(group_id=joined.group_id, ordinal=0, harness="codex"))
        seed.add(
            RunGroupSampleOrdinal(
                group_id=joined.group_id, sample_ordinal=0, n_attempts=1
            )
        )
        failed = _job_of(s.t3, RunStatus.FAILED)
        failed.submitted_by = joiner
        seed.add(failed)
        await seed.flush()
        slot = RunGroupAttemptSlot(
            slot_id=uuid4(),
            group_id=joined.group_id,
            task_id=s.t3.task_id,
            target_ordinal=0,
            sample_ordinal=0,
        )
        seed.add(slot)
        seed.add(
            RunGroupJob(
                group_id=joined.group_id, task_id=s.t3.task_id, job_id=failed.job_id
            )
        )
        await seed.flush()
        ids = dict(slot_id=slot.slot_id, group_id=joined.group_id, task_id=s.t3.task_id)
        seed.add(RunGroupAttemptInitialJob(**ids, job_id=failed.job_id))
        seed.add(
            RunGroupAttemptExecution(**ids, attempt_number=0, job_id=failed.job_id)
        )
        await seed.flush()
        seed.add(
            RunGroupAttemptCurrentExecution(
                slot_id=slot.slot_id, attempt_number=0, job_id=failed.job_id
            )
        )
        await seed.commit()
    reader_principal = Principal(user_id=joiner, role=Role.CONTRIBUTOR)
    storage = LocalFileStorage(tmp_path)

    async def counts() -> tuple[int, int]:
        """The joiner's retryable and unavailable counts for its cancelled group."""
        async with factory() as reader:
            state = await read_run_group_operator_retry_state(
                reader, joined.group_id, reader_principal, storage
            )
        return state.retryable_count, state.unavailable_count

    assert await counts() == (1, 0)
    c = s.campaign.campaign_id
    statement = (
        sa.delete(CampaignTask).where(
            CampaignTask.campaign_id == c, CampaignTask.task_id == s.t3.task_id
        )
        if write != "campaign complete"
        else sa.update(Campaign)
        .where(Campaign.campaign_id == c)
        .values(status="complete")
    )
    woken = await _woken(isolated_engine, factory, statement)
    # `s.group` holds no slot for `t3`, so only the campaign's own write wakes it.
    groups = [joined] if write != "campaign complete" else [s.group, joined]
    assert woken == {f"run_group_retry:{g.group_id}" for g in groups}
    assert await counts() == (0, 1)


async def test_only_a_tile_leaving_or_entering_open_wakes_the_groups_holding_it(
    isolated_engine,
) -> None:
    """The read asks only whether a tile is open: a claim and a return wake the groups
    with a slot for its task once, and none else; running or finishing wakes none."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    s = await _retry_group(factory)
    async with factory() as seed:
        benchmark = await seed.get(CustomBenchmark, s.group.custom_benchmark_id)
        assert benchmark is not None
        other = await _group(seed, benchmark, [s.t1])
        other.campaign_id = s.campaign.campaign_id
        await seed.commit()
    tile = sa.update(CampaignTask).where(
        CampaignTask.campaign_id == s.campaign.campaign_id,
        CampaignTask.task_id == s.t1.task_id,
    )
    claim = tile.values(state="claimed", contributor_user_id=OWNER)
    back = tile.values(state="open", contributor_user_id=None)
    # `other` is on the campaign with `t1` as a task but holds no slot for it.
    holding = [f"run_group_retry:{s.group.group_id}"]
    for statement, expected in (
        (claim, holding),
        (back, holding),
        (claim, holding),
        (tile.values(state="running"), []),
        (tile.values(state="finished", reward=1.0), []),
    ):
        async with _heard(isolated_engine) as heard, factory() as writer:
            await writer.execute(statement)
            await writer.commit()
            sent = await _sent(writer, heard)
        assert sorted(x for x in sent if x.startswith("run_group_retry:")) == expected


async def test_a_campaign_delete_wakes_the_group_its_key_unpins(
    isolated_engine,
) -> None:
    """Deleting a campaign nulls its groups' `campaign_id` through the key, which wakes
    each of them alone; without that watch the campaign's own triggers wake none."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    s = await _retry_group(factory)
    async with factory() as seed:
        benchmark = await seed.get(CustomBenchmark, s.group.custom_benchmark_id)
        assert benchmark is not None
        await _group(seed, benchmark, [s.t1])
        await seed.commit()
    woken = await _woken(
        isolated_engine,
        factory,
        sa.delete(Campaign).where(Campaign.campaign_id == s.campaign.campaign_id),
    )
    assert woken == {f"run_group_retry:{s.group.group_id}"}


async def test_a_trial_given_its_task_wakes_its_group_alone(isolated_engine) -> None:
    """Ingest's upsert can set a trial's `task_id` after its insert, and a Regrade joins
    its task by it, so a move from NULL to a task wakes the trial's group alone."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    s = await _retry_group(factory)
    kept = sa.update(Trial).where(Trial.trial_id == s.tr.trial_id)
    async with factory() as seed:
        await seed.execute(kept.values(task_id=None))
        await seed.commit()
    woken = await _woken(isolated_engine, factory, kept.values(task_id=s.t1.task_id))
    assert woken == {f"run_group_retry:{s.group.group_id}"}


async def test_a_rerun_launch_wakes_its_source_group(isolated_engine) -> None:
    """A rerun stores `rerun_of` after its insert; its tasks leave the source's newer
    versions, so that write wakes the source as well as the rerun."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    s = await _retry_group(factory)
    async with factory() as seed:
        benchmark = await seed.get(CustomBenchmark, s.group.custom_benchmark_id)
        assert benchmark is not None
        rerun = await _group(seed, benchmark, [s.t1])
        await seed.commit()
    woken = await _woken(
        isolated_engine,
        factory,
        sa.update(RunGroup)
        .where(RunGroup.group_id == rerun.group_id)
        .values(
            launch_request={
                "selection_mode": "all",
                "run": {},
                "rerun_of": str(s.group.group_id),
            }
        ),
    )
    assert woken == {f"run_group_retry:{g}" for g in (s.group.group_id, rerun.group_id)}


@pytest.mark.parametrize("table", sorted(t for t, facts in RETRY_READ.items() if facts))
async def test_a_watched_column_set_to_its_own_value_wakes_nothing(
    isolated_engine, table: str
) -> None:
    """Setting a watched column to the value it holds fires the update trigger, whose
    `WHEN` finds the row unchanged and sends no retry state."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    s = await _retry_group(factory)
    async with factory() as seed:
        await seed.execute(
            sa.insert(JobProviderPhase).values(
                job_id=s.j1.job_id,
                phase=LOCAL_SHIP_PHASE,
                provider="docker",
                external_job_name=str(s.j1.job_id),
                output_digest=_digest("run-tree"),
            )
        )
        await seed.execute(
            sa.insert(TrialReward).values(
                trial_id=s.tr.trial_id, dimension="reward", value=1, status="scored"
            )
        )
        # A route row, so its watched `judge_model` has a row to rewrite unchanged.
        await seed.execute(
            sa.insert(JobGatewayRoute).values(
                job_id=s.j1.job_id,
                gateway_id="https://gateway.example",
                key_alias=str(s.j1.job_id),
                model="model",
                secret_ref=f"secret://gateway/{s.j1.job_id}",
            )
        )
        await seed.commit()
    # A tile moving between two states other than open is held by
    # `test_only_a_tile_leaving_or_entering_open_wakes_the_groups_holding_it`.
    columns = [column for column in RETRY_READ[table] if " " not in column]
    woke = []
    async with _heard(isolated_engine) as heard, factory() as writer:
        for column in columns:
            rows = await writer.execute(
                sa.text(f"UPDATE {table} SET {column} = {column} RETURNING 1")
            )
            assert rows.all(), (table, column)
            await writer.commit()
            sent = await _sent(writer, heard)
            if any(subject.startswith("run_group_retry:") for subject in sent):
                woke.append(column)
    assert not woke, f"{table}: {woke}"


async def test_the_retry_read_uses_no_column_without_a_place(
    isolated_engine, tmp_path: Path
) -> None:
    """A read column is watched, fixed, co-written, loaded or access; the raising pass
    also sees Python reads off loaded rows."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    s = await _retry_group(factory)
    async with factory() as seed:
        # Reopened, so a cancel-stopped run's stamps are compared with the reopen.
        group = await seed.get(RunGroup, s.group.group_id)
        assert group is not None
        group.reopened_at = sa.func.now()
        group.launch_request = {
            "run": {"agents": ["codex"], "sandbox": {"provider": "docker"}}
        }
        # Slot A failed grading and keeps its agent output: Retry and Regrade both.
        j1 = await seed.get(JobSubmission, s.j1.job_id)
        assert j1 is not None
        _failed_grader_with_shipped_output(seed, j1)
        trial = await seed.get(Trial, s.tr.trial_id)
        assert trial is not None
        trial.harbor_payload = _completed_agent_payload()
        # Slot B's run succeeded with a void trial, which a rerun fills.
        j3 = await seed.get(JobSubmission, s.j3.job_id)
        assert j3 is not None
        j3.status, j3.finished_at = RunStatus.SUCCEEDED, sa.func.now()
        j3.harbor_job_config = {"agents": [{"name": "codex"}]}
        seed.add(Job(job_id=j3.job_id, harbor_payload={}))
        # Each job's loaded rows exist, so the raising pass can catch a read of a value.
        credential = UserCredential(
            user_id=OWNER,
            provider=CredentialProvider.ANTHROPIC,
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
            label="agent_sub",
            secret_ref=f"test:{uuid4().hex}",
            fingerprint=uuid4().hex,
            hint="claude",
        )
        seed.add(credential)
        await seed.flush()
        for loaded in (j1, j3):
            loaded.env.append(JobEnv(name="REWARDKIT_JUDGE", value="codex"))
            loaded.credentials.append(
                JobCredential(
                    role=CredentialRole.AGENT, credential_id=credential.credential_id
                )
            )
            loaded.sandbox_images.append(
                JobSandboxImage(reference="env:1", registry_reference="registry/env@1")
            )
            loaded.sandbox_gpus.append(JobSandboxGpu(phase="agent", count=1))
        void = _trial_of(j3, s.t2, "void")
        void.exception_type = "AgentTimeoutError"
        seed.add(void)
        seed.add(
            RunGroupAttemptCurrentExecution(
                slot_id=s.b.slot_id, attempt_number=0, job_id=j3.job_id
            )
        )
        # The published benchmark moved `t1` to a newer version, open on the campaign.
        benchmark = await seed.get(CustomBenchmark, group.custom_benchmark_id)
        assert benchmark is not None
        benchmark.visibility, benchmark.published_at = "public", sa.func.now()
        newer = Task(
            org=s.t1.org,
            name=s.t1.name,
            version=s.t1.version + 1,
            digest=_digest(f"newer-{uuid4()}"),
            archive_digest=_digest(f"newer-archive-{uuid4()}"),
            contributor_id=OWNER,
            title="Task 0, newer",
        )
        seed.add(newer)
        await seed.flush()
        seed.add(
            CustomBenchmarkTask(
                benchmark_id=group.custom_benchmark_id,
                ordinal=2,
                task_id=newer.task_id,
                task_digest=newer.digest,
            )
        )
        seed.add(_tile(s.campaign, newer, 2))
        # A Library dataset's group, whose Run again reads the dataset's members.
        library = await _group(seed, benchmark, [s.t1])
        seed.add(User(user_id="dev-admin", role=Role.ADMIN, display_name="Admin"))
        await seed.flush()
        dataset_id, _ = await _library(seed, count=1)
        library.custom_benchmark_id, library.dataset_id = None, dataset_id
        await seed.commit()
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    storage = LocalFileStorage(tmp_path)
    named: dict[str, set[str]] = {}
    used: dict[str, set[str]] = {}
    async with factory() as reader:
        for group_id in (s.group.group_id, library.group_id):

            async def retry_state(group_id: UUID = group_id) -> object:
                """The owner's retry state of the group."""
                return await read_run_group_operator_retry_state(
                    reader, group_id, owner, storage
                )

            sent = await statement_columns(reader, retry_state)
            for into, found in ((named, sent.named), (used, sent.used)):
                for table, columns in found.items():
                    into.setdefault(table, set()).update(columns)
    # Again, with each loaded row raising on a column it has no place for.
    async with factory() as raising:
        with raising_unplaced(raising, RETRY_PLACES):
            for group_id in (library.group_id, s.group.group_id):
                state = await read_run_group_operator_retry_state(
                    raising, group_id, owner, storage
                )
    # Every branch that sends a statement ran: a void rerun, a Regrade, a newer version.
    assert (state.void_rerun_count, state.regradable_count) == (1, 1)
    assert state.newer_version_task_ids == [newer.task_id]
    assert sorted(set(named) - set(RETRY_PLACES)) == []
    # A row keeps its primary key for life.
    unplaced = sorted(
        f"{table}.{column}"
        for table, columns in used.items()
        for column in columns
        - RETRY_PLACES[table]
        - {c.name for c in Base.metadata.tables[table].primary_key.columns}
        if "row" not in RETRY_PLACES[table]
    )
    assert unplaced == []


# Review: no repository rule limits module length; these tests use the retry group
# and shipped-output fixtures shared with the adjacent read guard.
async def test_the_retry_read_withholds_a_trial_without_agent_result(
    isolated_engine, tmp_path: Path
) -> None:
    """Missing agent output is not offered for regrading."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    s = await _retry_group(factory)
    async with factory.begin() as seed:
        job = await seed.get(JobSubmission, s.j1.job_id)
        trial = await seed.get(Trial, s.tr.trial_id)
        assert job is not None and trial is not None
        _failed_grader_with_shipped_output(seed, job)
        trial.harbor_payload = _completed_agent_payload()
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    storage = LocalFileStorage(tmp_path)
    async with factory() as reader:
        state = await read_run_group_operator_retry_state(
            reader, s.group.group_id, owner, storage
        )
    assert state.regradable_count == 1
    async with factory.begin() as seed:
        trial = await seed.get(Trial, s.tr.trial_id)
        assert trial is not None
        payload = dict(trial.harbor_payload)
        del payload["agent_result"]
        trial.harbor_payload = payload
    async with factory() as reader:
        state = await read_run_group_operator_retry_state(
            reader, s.group.group_id, owner, storage
        )
    assert state.regradable_count == 0


async def test_ingest_changes_the_trial_name_with_its_watched_payload(
    isolated_engine, tmp_path: Path
) -> None:
    """A renamed ingested trial wakes retry state and the read checks its new path."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    s = await _retry_group(factory)
    result = {
        "id": str(s.tr.trial_id),
        "trial_name": "kept",
        "task_name": s.t1.name,
        **_completed_agent_payload(),
    }
    async with factory.begin() as seed:
        job = await seed.get(JobSubmission, s.j1.job_id)
        trial = await seed.get(Trial, s.tr.trial_id)
        assert job is not None and trial is not None
        _failed_grader_with_shipped_output(seed, job)
        trial.harbor_payload = dict(result)
        await seed.flush()
        await ingest_trial_result(
            seed,
            result,
            job_id=job.job_id,
            submitted_by=OWNER,
            _task_id_override=s.t1.task_id,
        )
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    storage = LocalFileStorage(tmp_path)
    async with factory() as reader:
        before = await reader.get(Trial, s.tr.trial_id)
        assert before is not None
        old_payload = dict(before.harbor_payload)
        state = await read_run_group_operator_retry_state(
            reader, s.group.group_id, owner, storage
        )
    assert state.regradable_count == 1

    updates: list[set[str]] = []

    def capture_upsert(_conn, _cursor, _statement, _parameters, context, _many):
        """Capture the updated columns of the executed trial upsert."""
        compiled = context.compiled
        if compiled is None:
            return
        statement = compiled.statement
        if (
            not isinstance(statement, Insert)
            or statement.table.name != Trial.__tablename__
        ):
            return
        for child in statement.get_children():
            if isinstance(child, OnConflictDoUpdate):
                updates.append(
                    {
                        key.key if hasattr(key, "key") else key
                        for key, _ in child.update_values_to_set
                    }
                )

    sa.event.listen(
        isolated_engine.sync_engine, "before_cursor_execute", capture_upsert
    )
    try:
        async with _heard(isolated_engine) as heard, factory() as writer:
            await ingest_trial_result(
                writer,
                {**result, "trial_name": "../unsafe"},
                job_id=s.j1.job_id,
                submitted_by=OWNER,
                _task_id_override=s.t1.task_id,
            )
            await writer.commit()
            sent = await _sent(writer, heard)
    finally:
        sa.event.remove(
            isolated_engine.sync_engine, "before_cursor_execute", capture_upsert
        )
    assert f"run_group_retry:{s.group.group_id}" in sent
    assert len(updates) == 1
    assert {"trial_name", "harbor_payload"} <= updates[0]
    async with factory() as reader:
        after = await reader.get(Trial, s.tr.trial_id)
        assert after is not None
        assert after.trial_name == "../unsafe"
        assert old_payload["trial_name"] == "kept"
        assert after.harbor_payload["trial_name"] == "../unsafe"
        state = await read_run_group_operator_retry_state(
            reader, s.group.group_id, owner, storage
        )
    assert state.regradable_count == 0
