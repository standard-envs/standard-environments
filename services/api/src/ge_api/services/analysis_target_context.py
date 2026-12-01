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


def _qualified_trial_model(
    model_provider: str | None, model_name: str | None
) -> str | None:
    """Qualify a bare trial model with its provider to match Harbor config strings."""
    if not model_name:
        return None
    if model_provider and "/" not in model_name:
        return f"{model_provider}/{model_name}"
    return model_name


def _collect_config_agents(
    config: dict[str, Any] | None,
    agents: set[str | None],
    models: set[str | None],
) -> None:
    """Collect agent names and model strings from a pre-ingest Harbor config."""
    configured = config_agent_entries(config if isinstance(config, dict) else None)
    if not configured:
        agents.add(None)
        models.add(None)
        return
    for entry in configured:
        agents.add(entry.get("name") or None)
        models.add(entry.get("model_name") or None)


async def jobs_target_context(
    session: AsyncSession,
    principal: Principal,
    job_ids: Sequence[UUID],
    trial_ids: Sequence[UUID] = (),
) -> JobsTargetContext:
    """Resolve the shared task and evaluated config when *principal* may read every
    targeted job, trial and task; returns nulls otherwise."""
    if not job_ids:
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
            ).where(JobSubmission.job_id.in_(job_ids), readable_job)
        )
    ).all()
    jobs_by_id = {row[0]: row for row in job_rows}
    if len(jobs_by_id) < len(set(job_ids)):
        return JobsTargetContext()

    stmt = sa.select(
        Trial.trial_id,
        Trial.job_id,
        Trial.task_id,
        Trial.task_name,
        Trial.agent_name,
        Trial.model_name,
        Trial.model_provider,
        trial_readable_to(principal).label("trial_readable"),
    )
    if trial_ids:
        stmt = stmt.where(Trial.job_id.in_(job_ids), Trial.trial_id.in_(trial_ids))
    else:
        stmt = stmt.where(Trial.job_id.in_(job_ids))
    trial_rows = (await session.execute(stmt)).all()

    task_ids: set[UUID | None] = set()
    task_names: set[str | None] = set()
    agents: set[str | None] = set()
    models: set[str | None] = set()
    seen_jobs: set[UUID] = set()
    seen_trials: set[UUID] = set()
    referenced_task_ids: set[UUID] = {
        task_id for _, task_id, _ in job_rows if task_id is not None
    }

    for (
        trial_id,
        job_id,
        task_id,
        task_name,
        agent_name,
        model_name,
        model_provider,
        trial_readable,
    ) in trial_rows:
        if not trial_readable:
            return JobsTargetContext()
        seen_trials.add(trial_id)
        seen_jobs.add(job_id)
        task_ids.add(task_id)
        if task_id is not None:
            referenced_task_ids.add(task_id)
        task_names.add(task_name or None)
        agents.add(agent_name or None)
        models.add(_qualified_trial_model(model_provider, model_name))

    if trial_ids and len(seen_trials) < len(set(trial_ids)):
        return JobsTargetContext()

    visible_tasks: dict[UUID, str | None] = {}
    if referenced_task_ids:
        visible_rows = (
            await session.execute(
                sa.select(Task.task_id, Task.org, Task.name).where(
                    Task.task_id.in_(referenced_task_ids),
                    visible_to(principal),
                )
            )
        ).all()
        visible_tasks = {
            task_id: f"{org}/{name}" if org and name else None
            for task_id, org, name in visible_rows
        }
        if len(visible_tasks) < len(referenced_task_ids):
            return JobsTargetContext()

    missing_jobs = (
        [job_id for job_id in job_ids if job_id not in seen_jobs]
        if not trial_ids
        else []
    )
    for job_id in missing_jobs:
        _, task_id, config = jobs_by_id[job_id]
        task_ids.add(task_id)
        task_names.add(visible_tasks.get(task_id) if task_id is not None else None)
        _collect_config_agents(config, agents, models)

    return JobsTargetContext(
        task_id=_sole_value(task_ids),
        task_name=_sole_value(task_names),
        target_agent=_sole_value(agents),
        target_model=_sole_value(models),
    )
