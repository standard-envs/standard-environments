"""Resolve evaluated task and configuration context for jobs-targeted analyses."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSubmission, Task, Trial
from ge_api.services.benchmark_access import shared_job
from ge_api.services.runs import config_agent_entries
from ge_api.services.visibility import (
    campaign_job,
    job_evidence_allowed,
    job_owned,
    trial_readable_to,
    visible_to,
)
from ge_core.ports.identity import Principal

__all__ = ["JobsTargetContext", "jobs_target_context"]


@dataclass(frozen=True)
class JobsTargetContext:
    """Evaluated task and configuration shared by a jobs analysis's target runs."""

    task_id: UUID | None = None
    task_name: str | None = None
    target_agent: str | None = None
    target_model: str | None = None


def _sole_value[T](values: set[T | None]) -> T | None:
    """Return the single non-None item in *values*, or None when empty or mixed."""
    if len(values) != 1:
        return None
    return next(iter(values))


def _non_empty_str(value: Any) -> str | None:
    """Return *value* when it is a non-empty string, otherwise None."""
    return value if isinstance(value, str) and value else None


def _add_uniform[T](
    values: set[T | None],
    total: int,
    non_null: int,
    distinct: int,
    sole: T | None,
) -> None:
    """Add *sole* when every trial agrees, else mark the set as mixed or absent."""
    if total == 0:
        return
    if non_null == total and distinct == 1 and sole is not None:
        values.add(sole)
    else:
        values.add(None)


def _collect_config_agents(
    config: dict[str, Any] | None,
    agents: set[str | None],
    models: set[str | None],
) -> None:
    """Collect validated agent and model strings from a pre-ingest Harbor config."""
    configured = config_agent_entries(config if isinstance(config, dict) else None)
    if not configured:
        agents.add(None)
        models.add(None)
        return
    for entry in configured:
        agents.add(_non_empty_str(entry.get("name")))
        models.add(_non_empty_str(entry.get("model_name")))


def _qualified_model_expr(
    model_provider: sa.SQLColumnExpression[str | None],
    model_name: sa.SQLColumnExpression[str | None],
) -> sa.ColumnElement[str | None]:
    """Qualify *model_name* with *model_provider* unless already prefixed."""
    prefix = model_provider + "/"
    already_prefixed = (
        sa.func.substr(model_name, 1, sa.func.length(model_provider) + 1) == prefix
    )
    return sa.case(
        (sa.or_(model_name.is_(None), model_name == ""), None),
        (
            sa.and_(
                model_provider.is_not(None),
                model_provider != "",
                sa.not_(already_prefixed),
            ),
            prefix + model_name,
        ),
        else_=model_name,
    )


def _trial_summary_query(
    principal: Principal,
    job_ids: Sequence[UUID],
    trial_ids: Sequence[UUID],
) -> sa.Select[Any]:
    """Build a single-row SQL aggregate over targeted trials and their access checks."""
    task_id_text = sa.cast(Trial.task_id, sa.String)
    task_name_val = sa.case(
        (sa.or_(Trial.task_name == "", Trial.task_name == "unknown"), None),
        else_=Trial.task_name,
    )
    agent_val = sa.func.nullif(Trial.agent_name, "")
    qualified_model_val = _qualified_model_expr(Trial.model_provider, Trial.model_name)
    hidden_task = sa.and_(
        Trial.task_id.is_not(None),
        ~sa.exists()
        .where(Task.task_id == Trial.task_id, visible_to(principal))
        .correlate(Trial),
    )
    stmt = sa.select(
        sa.func.count().label("trial_count"),
        sa.func.count(sa.distinct(Trial.trial_id)).label("distinct_trials"),
        sa.func.count(sa.distinct(Trial.job_id)).label("distinct_jobs"),
        sa.func.coalesce(
            sa.func.sum(sa.case((trial_readable_to(principal), 0), else_=1)), 0
        ).label("unreadable_trials"),
        sa.func.coalesce(sa.func.sum(sa.case((hidden_task, 1), else_=0)), 0).label(
            "hidden_task_trials"
        ),
        sa.func.count(Trial.task_id).label("task_id_non_null"),
        sa.func.count(sa.distinct(Trial.task_id)).label("task_id_distinct"),
        sa.func.min(task_id_text).label("task_id_min"),
        sa.func.count(task_name_val).label("task_name_non_null"),
        sa.func.count(sa.distinct(task_name_val)).label("task_name_distinct"),
        sa.func.min(task_name_val).label("task_name_min"),
        sa.func.count(agent_val).label("agent_non_null"),
        sa.func.count(sa.distinct(agent_val)).label("agent_distinct"),
        sa.func.min(agent_val).label("agent_min"),
        sa.func.count(qualified_model_val).label("model_non_null"),
        sa.func.count(sa.distinct(qualified_model_val)).label("model_distinct"),
        sa.func.min(qualified_model_val).label("model_min"),
    )
    if trial_ids:
        return stmt.where(Trial.job_id.in_(job_ids), Trial.trial_id.in_(trial_ids))
    return stmt.where(Trial.job_id.in_(job_ids))


async def jobs_target_context(
    session: AsyncSession,
    principal: Principal,
    job_ids: Sequence[UUID],
    trial_ids: Sequence[UUID] = (),
) -> JobsTargetContext:
    """Resolve the shared task and evaluated config when *principal* may read every
    targeted job, trial and task; returns nulls otherwise."""
    unique_job_ids = list(dict.fromkeys(job_ids))
    unique_trial_ids = list(dict.fromkeys(trial_ids))
    if not unique_job_ids:
        return JobsTargetContext()

    readable_job = sa.and_(
        job_evidence_allowed(principal),
        sa.or_(
            job_owned(principal),
            shared_job(principal, JobSubmission.job_id),
            campaign_job(JobSubmission.job_id),
        ),
    )
    job_rows = (
        await session.execute(
            sa.select(
                JobSubmission.job_id,
                JobSubmission.task_id,
                JobSubmission.harbor_job_config,
            ).where(JobSubmission.job_id.in_(unique_job_ids), readable_job)
        )
    ).all()
    jobs_by_id = {row[0]: row for row in job_rows}
    if len(jobs_by_id) < len(unique_job_ids):
        return JobsTargetContext()

    summary = (
        (
            await session.execute(
                _trial_summary_query(principal, unique_job_ids, unique_trial_ids)
            )
        )
        .mappings()
        .one()
    )
    trial_count = summary["trial_count"]
    distinct_trials = summary["distinct_trials"]
    distinct_jobs = summary["distinct_jobs"]
    unreadable_trials = summary["unreadable_trials"]
    hidden_task_trials = summary["hidden_task_trials"]
    task_id_non_null = summary["task_id_non_null"]
    task_id_distinct = summary["task_id_distinct"]
    task_id_min = summary["task_id_min"]
    task_name_non_null = summary["task_name_non_null"]
    task_name_distinct = summary["task_name_distinct"]
    task_name_min = summary["task_name_min"]
    agent_non_null = summary["agent_non_null"]
    agent_distinct = summary["agent_distinct"]
    agent_min = summary["agent_min"]
    model_non_null = summary["model_non_null"]
    model_distinct = summary["model_distinct"]
    model_min = summary["model_min"]

    if unreadable_trials > 0 or hidden_task_trials > 0:
        return JobsTargetContext()
    if unique_trial_ids and distinct_trials < len(unique_trial_ids):
        return JobsTargetContext()

    job_task_ids = {task_id for _, task_id, _ in job_rows if task_id is not None}
    visible_tasks: dict[UUID, str | None] = {}
    if job_task_ids:
        visible_rows = (
            await session.execute(
                sa.select(Task.task_id, Task.org, Task.name).where(
                    Task.task_id.in_(job_task_ids),
                    visible_to(principal),
                )
            )
        ).all()
        visible_tasks = {
            task_id: f"{org}/{name}" if org and name else None
            for task_id, org, name in visible_rows
        }
        if len(visible_tasks) < len(job_task_ids):
            return JobsTargetContext()

    task_ids: set[UUID | None] = set()
    task_names: set[str | None] = set()
    agents: set[str | None] = set()
    models: set[str | None] = set()

    sole_task_id = UUID(str(task_id_min)) if task_id_min is not None else None
    _add_uniform(
        task_ids, trial_count, task_id_non_null, task_id_distinct, sole_task_id
    )
    _add_uniform(
        task_names, trial_count, task_name_non_null, task_name_distinct, task_name_min
    )
    _add_uniform(agents, trial_count, agent_non_null, agent_distinct, agent_min)
    _add_uniform(models, trial_count, model_non_null, model_distinct, model_min)

    missing_jobs: list[UUID] = []
    if not unique_trial_ids and distinct_jobs < len(jobs_by_id):
        if trial_count == 0:
            missing_jobs = unique_job_ids
        else:
            seen_job_rows = (
                await session.execute(
                    sa.select(Trial.job_id)
                    .where(Trial.job_id.in_(unique_job_ids))
                    .distinct()
                )
            ).all()
            seen_jobs = {row[0] for row in seen_job_rows}
            missing_jobs = [
                job_id for job_id in unique_job_ids if job_id not in seen_jobs
            ]

    for job_id in missing_jobs:
        _, task_id, config = jobs_by_id[job_id]
        task_ids.add(task_id)
        task_names.add(visible_tasks.get(task_id) if task_id is not None else None)
        _collect_config_agents(config, agents, models)

    resolved_task_id = _sole_value(task_ids)
    resolved_task_name = _sole_value(task_names)
    if resolved_task_name is None and resolved_task_id is not None:
        if resolved_task_id in visible_tasks:
            resolved_task_name = visible_tasks[resolved_task_id]
        else:
            row = (
                await session.execute(
                    sa.select(Task.org, Task.name).where(
                        Task.task_id == resolved_task_id,
                        visible_to(principal),
                    )
                )
            ).one_or_none()
            if row is not None and row[0] and row[1]:
                resolved_task_name = f"{row[0]}/{row[1]}"

    return JobsTargetContext(
        task_id=resolved_task_id,
        task_name=resolved_task_name,
        target_agent=_sole_value(agents),
        target_model=_sole_value(models),
    )
