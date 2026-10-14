"""Batched observations using shared trial visibility and reward rules."""

from __future__ import annotations

from collections import defaultdict
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CompletedRound,
    JobSubmission,
    Task,
    Trial,
    TrialCriterionResult,
    TrialMetricProjection,
    TrialReward,
)
from ge_api.db.tables.authoring import DraftRevisionRun
from ge_api.db.tables.gateway_routes import JobGatewayRoute
from ge_api.schemas import (
    JudgeSelectorsRead,
    RunGroupAttemptExecutionRead,
    TrialCriterionResultRead,
    TrialDetail,
    TrialRewardRead,
)
from ge_api.services.jobs import judge_selectors_for_jobs
from ge_api.services.run_group_retries import list_run_group_attempt_execution_history
from ge_api.services.run_groups import RunGroupNotFound, read_run_group
from ge_api.services.runs import pick_reward, viewer_owns
from ge_api.services.trace_metrics import current_projection, objects, source_revision
from ge_api.services.trial_artifacts import trial_traces_visible_to
from ge_api.services.trial_projection import trial_read
from ge_api.services.visibility import trial_visible_to, visible_to
from ge_core.ports.identity import Principal


async def _resolve_target(
    session: AsyncSession, principal: Principal, kind: str, target_id: UUID
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[Trial]]:
    """Resolve visible run members and reject partially visible rounds."""
    group = None
    lineage: list[dict[str, Any]] = []
    member_ids: set[UUID] = set()
    if kind == "run_group":
        try:
            group = await read_run_group(session, target_id, principal)
            cursor = None
            while True:
                rows, _, cursor = await list_run_group_attempt_execution_history(
                    session, target_id, principal, limit=200, cursor=cursor
                )
                lineage.extend(
                    RunGroupAttemptExecutionRead.model_validate(
                        row, from_attributes=True
                    ).model_dump(mode="json")
                    for row in rows
                )
                if cursor is None:
                    break
        except RunGroupNotFound as exc:
            raise HTTPException(404, "Run unavailable") from exc
        condition = Trial.job_id.in_({UUID(row["job_id"]) for row in lineage})
    else:
        round_row = await session.get(CompletedRound, target_id)
        if round_row is None:
            raise HTTPException(404, "Round unavailable")
        member_ids = set(round_row.member_trial_ids)
        condition = Trial.trial_id.in_(member_ids)
    trials = list(
        await session.scalars(
            sa.select(Trial)
            .where(condition, trial_visible_to(principal))
            .order_by(Trial.started_at, Trial.trial_id)
        )
    )
    if kind == "round" and len(trials) != len(member_ids):
        raise HTTPException(404, "Round unavailable")
    return group.model_dump(mode="json") if group else None, lineage, trials


def _project_trial(
    trial: Trial,
    principal: Principal,
    job: JobSubmission | None,
    rewards: list[TrialRewardRead],
    criteria: list[TrialCriterionResultRead],
    judge: JudgeSelectorsRead | None,
    job_trial_count: int,
) -> dict[str, Any]:
    """Project chart fields with the same reward and payload visibility rules."""
    detail = TrialDetail.model_validate(trial_read(trial, principal))
    detail.rewards = rewards
    detail.criterion_results = criteria
    detail.reward_dimension, detail.reward = pick_reward(
        (r.dimension, r.value) for r in detail.rewards
    )
    detail.judge = judge
    # Unlike trial detail, this snapshot keeps only chart timing and step fields.
    if not detail.redacted and (job is None or job.purged_at is None):
        payload = trial.harbor_payload or {}
        detail.harbor_payload = {
            key: payload[key]
            for key in (
                "agent_execution",
                "agent_setup",
                "environment_setup",
                "verifier",
                "_ge_gateway_usage",
            )
            if key in payload
        }
        usage = detail.harbor_payload.get("_ge_gateway_usage")
        # A round subset cannot attribute a multi-trial job's copied totals.
        if (
            isinstance(usage, dict)
            and usage.get("scope") == "job"
            and job_trial_count != 1
        ):
            detail.harbor_payload.pop("_ge_gateway_usage")
        detail.harbor_payload["step_results"] = [
            {
                key: step[key]
                for key in (
                    "step_name",
                    "agent_execution",
                    "verifier",
                    "agent_result",
                    "verifier_result",
                    "exception_info",
                )
                if key in step
            }
            for step in objects(payload.get("step_results"))
        ]
    return detail.model_dump(mode="json")


def _project_jobs(
    jobs: dict[UUID, JobSubmission],
    trials: list[Trial],
    drafts: dict[UUID, UUID],
    routes: dict[UUID, JobGatewayRoute],
    principal: Principal,
) -> dict[str, Any]:
    """Project job timing and owner-visible frozen configuration."""
    trial_ids_by_job: dict[UUID, list[str]] = defaultdict(list)
    for trial in trials:
        if trial.job_id is not None:
            trial_ids_by_job[trial.job_id].append(str(trial.trial_id))
    job_reads = {}
    for job_id, job in jobs.items():
        route = routes.get(job_id)
        own = viewer_owns(job, principal)
        job_reads[str(job_id)] = {
            "status": str(job.status),
            "environment": job.environment,
            "trial_ids": trial_ids_by_job.get(job_id, []),
            "draft_revision_id": str(drafts[job_id]) if job_id in drafts else None,
            "started_at": job.started_at,
            "finished_at": job.finished_at,
            **{
                field: getattr(route, field, None) if own else None
                for field in (
                    "model_quantization",
                    "judge_model_quantization",
                    "model_sampling",
                    "judge_model_sampling",
                    "model_parallel_slots",
                )
            },
            "model_load_settings": route.model_load_settings if own and route else {},
        }
    return job_reads


async def _cached_projections(
    session: AsyncSession,
    principal: Principal,
    trials: list[Trial],
    jobs: dict[UUID, JobSubmission],
) -> dict[str, Any]:
    """Return current compact metrics only for visible, unpurged traces."""
    trial_ids = [trial.trial_id for trial in trials]
    readable = set(
        await session.scalars(
            sa.select(Trial.trial_id).where(
                Trial.trial_id.in_(trial_ids), trial_traces_visible_to(principal)
            )
        )
    )
    by_id = {t.trial_id: t for t in trials}
    projections = {}
    for cached in await session.scalars(
        sa.select(TrialMetricProjection).where(
            TrialMetricProjection.trial_id.in_(readable)
        )
    ):
        trial = by_id[cached.trial_id]
        job = jobs.get(trial.job_id) if trial.job_id else None
        if job and job.purged_at is None:
            projection = current_projection(cached, source_revision(trial, job))
            if projection is not None:
                projections[str(trial.trial_id)] = projection
    return projections


async def indexed_snapshot(
    session: AsyncSession, principal: Principal, kind: str, target_id: UUID
) -> dict[str, Any]:
    """Batch an authorized selection without eligibility or artifact I/O."""
    group, lineage, trials = await _resolve_target(session, principal, kind, target_id)
    job_ids = {t.job_id for t in trials if t.job_id} | {
        UUID(row["job_id"]) for row in lineage
    }
    jobs = {
        j.job_id: j
        for j in await session.scalars(
            sa.select(JobSubmission).where(JobSubmission.job_id.in_(job_ids))
        )
    }
    job_trial_counts = {
        job_id: count
        for job_id, count in await session.execute(
            sa.select(Trial.job_id, sa.func.count(Trial.trial_id))
            .where(Trial.job_id.in_(job_ids))
            .group_by(Trial.job_id)
        )
    }
    trial_ids = [t.trial_id for t in trials]
    rewards: dict[UUID, list[TrialRewardRead]] = defaultdict(list)
    criteria: dict[UUID, list[TrialCriterionResultRead]] = defaultdict(list)
    for row in await session.scalars(
        sa.select(TrialReward)
        .where(TrialReward.trial_id.in_(trial_ids))
        .order_by(TrialReward.dimension)
    ):
        rewards[row.trial_id].append(TrialRewardRead.model_validate(row))
    for criterion in await session.scalars(
        sa.select(TrialCriterionResult)
        .where(TrialCriterionResult.trial_id.in_(trial_ids))
        .order_by(TrialCriterionResult.dimension, TrialCriterionResult.criterion_id)
    ):
        criteria[criterion.trial_id].append(
            TrialCriterionResultRead.model_validate(criterion)
        )
    judges = await judge_selectors_for_jobs(session, list(job_ids))
    drafts = {
        job_id: revision_id
        for job_id, revision_id in await session.execute(
            sa.select(DraftRevisionRun.job_id, DraftRevisionRun.revision_id).where(
                DraftRevisionRun.job_id.in_(job_ids)
            )
        )
    }
    routes = {
        r.job_id: r
        for r in await session.scalars(
            sa.select(JobGatewayRoute).where(JobGatewayRoute.job_id.in_(job_ids))
        )
    }
    task_ids = {t.task_id for t in trials if t.task_id} | {
        UUID(row["task_id"]) for row in lineage
    }
    tasks = {
        str(t.task_id): {"org": t.org, "name": t.name, "digest": t.digest}
        for t in await session.scalars(
            sa.select(Task).where(Task.task_id.in_(task_ids), visible_to(principal))
        )
    }
    details = {
        str(trial.trial_id): _project_trial(
            trial,
            principal,
            jobs.get(trial.job_id) if trial.job_id else None,
            rewards[trial.trial_id],
            criteria[trial.trial_id],
            judges.get(trial.job_id) if trial.job_id else None,
            job_trial_counts.get(trial.job_id, 0),
        )
        for trial in trials
    }
    job_reads = _project_jobs(jobs, trials, drafts, routes, principal)
    projections = await _cached_projections(session, principal, trials, jobs)
    return {
        "projections": projections,
        "group": group,
        "lineage": lineage,
        "jobs": job_reads,
        "trials": details,
        "tasks": tasks,
    }
