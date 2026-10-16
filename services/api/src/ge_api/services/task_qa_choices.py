"""Saved leaderboard filters over retained executions, including unscored failures."""

from typing import Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CustomBenchmark,
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupJob,
    RunGroupTaskRevision,
    Task,
    Trial,
)
from ge_api.leaderboard_budget import LeaderboardCapacityExceeded, ReadBudget
from ge_api.schemas import BenchmarkLeaderboardSettings, LeaderboardGroupsRead
from ge_api.services.custom_benchmarks import CustomBenchmarkNotFound, load_owned
from ge_api.services.leaderboard_groups import comparison_exclusion, read_groups
from ge_api.services.leaderboard_settings import read_settings
from ge_api.services.visibility import run_group_evidence_allowed
from ge_core.harbor.harness_releases import pinned_version
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus


async def evidence_choices(
    db: AsyncSession, principal: Principal, benchmark_id: UUID
) -> dict[str, Any]:
    """Return bounded execution choices without changing a saved comparison or chat."""
    try:
        benchmark = await load_owned(db, principal, benchmark_id)
    except CustomBenchmarkNotFound as exc:
        raise HTTPException(404, "Private benchmark not found") from exc
    try:
        settings = await read_groups(db, benchmark, principal)
        legacy = await read_settings(db, benchmark, principal)
        budget = ReadBudget()
        records = await _load_executions(db, principal, benchmark, budget)
        choices = _execution_choices(records)
        groups = await _group_choices(db, budget, settings, legacy, choices)
    except LeaderboardCapacityExceeded as exc:
        raise HTTPException(413, str(exc)) from exc
    return {"groups": groups, "executions": choices}


async def _group_choices(
    db: AsyncSession,
    budget: ReadBudget,
    settings: LeaderboardGroupsRead,
    legacy: BenchmarkLeaderboardSettings,
    choices: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Project saved and legacy comparison rules onto the execution inventory."""
    families = {t.task_id: (t.org, t.task_name) for t in settings.tasks}
    source_tasks = (
        next(
            (
                g.tasks
                for g in legacy.run_groups
                if g.group_id == legacy.source_group_id
            ),
            [],
        )
        if legacy.source_group_id
        else legacy.tasks
    )
    members = {
        str(t.task_id): t.task_digest
        for t in source_tasks
        if legacy.task_ids is None or t.task_id in legacy.task_ids
    }
    try:
        selected_tasks = (
            await budget.read(
                db,
                sa.select(Task.task_id, Task.org, Task.name).where(
                    Task.task_id.in_([UUID(t) for t in members])
                ),
            )
            if members
            else []
        )
    except LeaderboardCapacityExceeded as exc:
        raise HTTPException(413, str(exc)) from exc
    legacy_families = {(r[1], r[2]) for r in selected_tasks}
    groups = [
        {
            "id": "all",
            "name": "All benchmark runs",
            "unavailable": False,
            "choices": list(range(len(choices))),
        }
    ]
    for group in settings.groups:
        allowed = {families[tid]: str(tid) for tid in group.task_ids if tid in families}
        runs = (
            None if group.run_group_ids is None else set(map(str, group.run_group_ids))
        )
        indices = []
        if not group.unavailable:
            for index, choice in enumerate(choices):
                if group.legacy:
                    match = not legacy.source_unavailable and (
                        (choice["task_org"], choice["task_name"]) in legacy_families
                        if legacy.ignore_task_versions
                        else members.get(choice["task_id"]) == choice["task_digest"]
                    )
                else:
                    match = (
                        comparison_exclusion(
                            {
                                "task_org": choice["task_org"],
                                "family_name": choice["task_name"],
                                "executed_version": choice["task_version"],
                                "round_pool": choice["run_id"],
                                "config": {
                                    "harness": choice["harness"],
                                    "harness_version": choice["version"],
                                },
                            },
                            allowed,
                            group,
                            runs,
                        )
                        is None
                    )
                if match:
                    indices.append(index)
        groups.append(
            {
                "id": str(group.group_id),
                "name": group.name,
                "unavailable": group.unavailable,
                "choices": indices,
            }
        )
    return groups


async def _load_executions(
    db: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark,
    budget: ReadBudget,
) -> list[sa.Row[Any]]:
    """Load retained benchmark executions through the shared bounded reader."""
    links = sa.union(
        sa.select(RunGroupJob.group_id, RunGroupJob.job_id),
        sa.select(RunGroupAttemptExecution.group_id, RunGroupAttemptExecution.job_id),
    ).subquery()
    return await budget.read(
        db,
        sa.select(
            RunGroup.group_id,
            RunGroup.created_at,
            JobSubmission.job_id,
            JobSubmission.status,
            JobSubmission.harbor_job_config,
            Task.task_id,
            Task.org,
            Task.name,
            Task.version,
            sa.func.coalesce(RunGroupTaskRevision.revision_digest, Task.digest),
            Trial.trial_id,
            Trial.agent_name,
            Trial.model_name,
            Trial.agent_version,
            Trial.evaluation_config,
            Trial.task_digest,
        )
        .join(links, links.c.group_id == RunGroup.group_id)
        .join(JobSubmission, JobSubmission.job_id == links.c.job_id)
        .join(Task, Task.task_id == JobSubmission.task_id)
        .outerjoin(
            RunGroupTaskRevision,
            sa.and_(
                RunGroupTaskRevision.group_id == RunGroup.group_id,
                RunGroupTaskRevision.task_id == Task.task_id,
            ),
        )
        .outerjoin(Trial, Trial.job_id == JobSubmission.job_id)
        .where(
            RunGroup.custom_benchmark_id == benchmark.benchmark_id,
            RunGroup.submitted_by == benchmark.owner_id,
            run_group_evidence_allowed(principal),
        )
        .order_by(
            RunGroup.created_at.desc(),
            RunGroup.group_id,
            JobSubmission.job_id,
            Trial.trial_id,
        ),
    )


def _execution_choices(records: list[sa.Row[Any]]) -> list[dict[str, Any]]:
    """Normalize retained trials and failed launches using recorded harness pins."""
    choices = []
    for row in records:
        (
            gid,
            created,
            job,
            status,
            config,
            tid,
            org,
            name,
            version,
            digest,
            trial,
            harness,
            model,
            hv,
            frozen,
            trial_digest,
        ) = row[:16]
        if status not in {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}:
            continue
        agents = [
            {
                "harness": a["name"],
                "model_name": a.get("model_name"),
                "harness_version": pinned_version(a["name"], a.get("kwargs") or {}),
            }
            for a in (config or {}).get("agents", [])
        ]
        if trial:
            metadata = frozen or {}
            harness = metadata.get("harness") or harness
            model = metadata.get("model_name") or model
            matches = [
                a
                for a in agents
                if a["harness"] == harness and a["model_name"] == model
            ]
            pin = matches[0]["harness_version"] if len(matches) == 1 else None
            agents = [
                {
                    "harness": harness,
                    "model_name": model,
                    "harness_version": metadata.get("harness_version") or hv or pin,
                }
            ]
        for agent in agents:
            choices.append(
                {
                    "run_id": str(gid),
                    "created_at": created.isoformat(),
                    "job_id": str(job),
                    "task_id": str(tid),
                    "task_name": name,
                    "task_org": org,
                    "task_version": version,
                    "task_digest": trial_digest or digest,
                    "trial_id": str(trial) if trial else None,
                    "model": agent.get("model_name") or "Unspecified model",
                    "harness": agent.get("harness") or harness or "Unknown",
                    "version": agent.get("harness_version") or "Unknown",
                    "status": status.value,
                }
            )
    return choices
