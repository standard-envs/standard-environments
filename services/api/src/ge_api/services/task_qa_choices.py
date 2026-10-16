"""Saved leaderboard filters over retained executions, including unscored failures."""

import json
from itertools import groupby
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api import leaderboard_budget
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
from ge_api.leaderboard_budget import (
    LeaderboardCapacityExceeded,
    ReadBudget,
    capacity_error,
)
from ge_api.schemas import BenchmarkLeaderboardSettings, LeaderboardGroupsRead
from ge_api.services.custom_benchmarks import CustomBenchmarkNotFound, load_owned
from ge_api.services.leaderboard_groups import comparison_exclusion, read_groups
from ge_api.services.leaderboard_settings import read_settings
from ge_api.services.runs import config_agent_entries
from ge_api.services.visibility import (
    job_evidence_allowed,
    run_group_evidence_allowed,
    trial_visible_to,
)
from ge_api.task_qa_schemas import MAX_SELECTED_RUNS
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
        result = {
            "groups": groups,
            "executions": choices,
            "max_selected_runs": MAX_SELECTED_RUNS,
        }
        if len(json.dumps(result).encode()) > leaderboard_budget.MAX_RESPONSE_BYTES:
            raise capacity_error()
    except LeaderboardCapacityExceeded as exc:
        raise HTTPException(413, str(exc)) from exc
    return result


async def _group_choices(
    db: AsyncSession,
    budget: ReadBudget,
    settings: LeaderboardGroupsRead,
    legacy: BenchmarkLeaderboardSettings,
    choices: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Project saved and legacy comparison rules onto the execution inventory."""
    if (len(settings.groups) + 1) * max(
        len(choices), 1
    ) > leaderboard_budget.MAX_AGGREGATION_CELLS:
        raise capacity_error()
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
    visible_trials = (
        sa.select(Trial.trial_id)
        .where(trial_visible_to(principal))
        .cte("visible_trials")
    )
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
            visible_trials.c.trial_id.is_not(None).label("trial_visible"),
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
        .outerjoin(visible_trials, visible_trials.c.trial_id == Trial.trial_id)
        .where(
            RunGroup.custom_benchmark_id == benchmark.benchmark_id,
            RunGroup.submitted_by == benchmark.owner_id,
            run_group_evidence_allowed(principal),
            job_evidence_allowed(principal),
        )
        .order_by(
            RunGroup.created_at.desc(),
            RunGroup.group_id,
            JobSubmission.job_id,
            Trial.trial_id,
        ),
    )


def _configured_agents(config: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Retain valid configured identities while tolerating old incomplete entries."""
    agents = []
    for entry in config_agent_entries(config):
        name, model = entry.get("name"), entry.get("model_name")
        if not isinstance(name, str) or not name:
            continue
        agents.append(
            {
                "harness": name,
                "model_name": model if isinstance(model, str) else None,
                "harness_version": pinned_version(name, entry.get("kwargs")),
            }
        )
        if len(agents) > leaderboard_budget.MAX_READ_ROWS:
            raise capacity_error()
    return agents


def _execution_choices(records: list[sa.Row[Any]]) -> list[dict[str, Any]]:
    """Retain indexed trials and unmatched configured agents from terminal failures."""
    choices: list[dict[str, Any]] = []
    for _, batch in groupby(records, key=lambda row: (row[0], row[2])):
        retained = list(batch)
        hidden_trials = any(row[10] and not row[16] for row in retained)
        rows = [row for row in retained if not row[10] or row[16]]
        if not rows:
            continue
        first = rows[0]
        if first[3] not in {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}:
            continue
        configured = _configured_agents(first[4])
        if (
            len(rows) * max(len(configured), 1)
            > leaderboard_budget.MAX_AGGREGATION_CELLS
        ):
            raise capacity_error()
        observed = []
        for row in rows:
            if not row[10]:
                continue
            metadata = row[14] or {}
            harness = metadata.get("harness") or row[11]
            model = metadata.get("model_name") or row[12]
            matches = [
                a
                for a in configured
                if a["harness"] == harness and a["model_name"] == model
            ]
            pin = matches[0]["harness_version"] if len(matches) == 1 else None
            agent = {
                "harness": harness,
                "model_name": model,
                "harness_version": metadata.get("harness_version") or row[13] or pin,
            }
            observed.append(agent)
            choices.append(_execution_choice(row, agent, indexed=True))
        if not hidden_trials and (
            not observed or first[3] in {RunStatus.FAILED, RunStatus.CANCELLED}
        ):
            for agent in configured or ([{}] if not observed else []):
                if not any(
                    a["harness"] == agent["harness"]
                    and a["model_name"] == agent["model_name"]
                    and (
                        not agent["harness_version"]
                        or a["harness_version"] == agent["harness_version"]
                    )
                    for a in observed
                ):
                    choices.append(_execution_choice(first, agent, indexed=False))
        if len(choices) > leaderboard_budget.MAX_READ_ROWS:
            raise capacity_error()
    return choices


def _execution_choice(
    row: sa.Row[Any], agent: dict[str, Any], *, indexed: bool
) -> dict[str, Any]:
    """Attach run, job and task identity without borrowing a sibling trial's digest."""
    return {
        "run_id": str(row[0]),
        "created_at": row[1].isoformat(),
        "job_id": str(row[2]),
        "task_id": str(row[5]),
        "task_name": row[7],
        "task_org": row[6],
        "task_version": row[8],
        "task_digest": (row[15] if indexed else None) or row[9],
        "trial_id": str(row[10]) if indexed else None,
        "model": agent.get("model_name") or "Unspecified model",
        "harness": agent.get("harness") or "Unknown",
        "version": agent.get("harness_version") or "Unknown",
        "status": row[3].value,
    }
