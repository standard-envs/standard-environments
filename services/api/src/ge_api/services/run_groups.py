"""Durable benchmark selection and idempotency for run groups (Ticket 154)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
    RunGroup,
    RunGroupEnv,
    RunGroupJob,
    RunGroupTarget,
    RunGroupTask,
    Task,
)
from ge_api.schemas import (
    RunGroupChildRead,
    RunGroupRead,
    RunGroupSubmitRequest,
    RunGroupSubsetSelection,
)
from ge_api.services.visibility import visible_to
from ge_core.ports.identity import Principal


class RunGroupRefused(RuntimeError):
    """A valid request that cannot preserve run-group identity."""


class RunGroupNotFound(RuntimeError):
    """A run group or publication the caller cannot see."""


@dataclass(frozen=True, slots=True)
class SelectedTask:
    ordinal: int
    task: Task


@dataclass(frozen=True, slots=True)
class PreparedRunGroup:
    group: RunGroup
    tasks: tuple[SelectedTask, ...]
    replayed: bool


def _digest(value: object) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(payload.encode()).hexdigest()


def _targets(body: RunGroupSubmitRequest) -> tuple[tuple[str, str | None], ...]:
    launch = body.run
    if launch.targets:
        return tuple(
            dict.fromkeys(
                (target.harness, f"openrouter/{target.provider_model_id}")
                for target in launch.targets
            )
        )
    if launch.models:
        return tuple(
            (agent, model) for agent in launch.agents for model in launch.models
        )
    return tuple((agent, None) for agent in launch.agents)


async def select_tasks(
    session: AsyncSession,
    principal: Principal,
    body: RunGroupSubmitRequest,
) -> tuple[CanonicalDatasetPublication, tuple[SelectedTask, ...]]:
    found = await session.execute(
        sa.select(CanonicalDatasetPublication, Dataset)
        .join(Dataset, Dataset.dataset_id == CanonicalDatasetPublication.dataset_id)
        .where(CanonicalDatasetPublication.dataset_id == body.dataset_id)
    )
    publication_row = found.one_or_none()
    if publication_row is None:
        raise RunGroupNotFound(f"no dataset {body.dataset_id}")
    publication, dataset = publication_row
    selected_ids = (
        set(body.selection.task_ids)
        if isinstance(body.selection, RunGroupSubsetSelection)
        else None
    )
    query = (
        sa.select(CanonicalDatasetTask.ordinal, Task)
        .join(
            Task,
            sa.and_(
                Task.task_id == CanonicalDatasetTask.task_id,
                Task.digest == CanonicalDatasetTask.task_digest,
            ),
        )
        .where(
            CanonicalDatasetTask.dataset_id == body.dataset_id,
            visible_to(principal),
        )
        .order_by(CanonicalDatasetTask.ordinal)
    )
    if selected_ids is not None:
        query = query.where(CanonicalDatasetTask.task_id.in_(selected_ids))
    rows = tuple(
        SelectedTask(ordinal, task) for ordinal, task in await session.execute(query)
    )
    expected = len(selected_ids) if selected_ids is not None else dataset.task_count
    if not rows or len(rows) != expected:
        raise RunGroupRefused("the exact task selection is not runnable")
    return publication, rows


def request_digest(
    body: RunGroupSubmitRequest,
    publication: CanonicalDatasetPublication,
    tasks: tuple[SelectedTask, ...],
) -> str:
    return _digest(
        {
            "dataset_id": str(body.dataset_id),
            "dataset_manifest_digest": publication.manifest_digest,
            "selection_mode": body.selection.mode,
            "tasks": [
                [
                    row.ordinal,
                    str(row.task.task_id),
                    row.task.digest,
                    row.task.archive_digest,
                ]
                for row in tasks
            ],
            "run": body.run.model_dump(mode="json"),
        }
    )


async def prepare_run_group(
    session: AsyncSession,
    principal: Principal,
    body: RunGroupSubmitRequest,
    *,
    environment: str,
    environment_kwargs: dict[str, object],
) -> PreparedRunGroup:
    publication, tasks = await select_tasks(session, principal, body)
    digest = request_digest(body, publication, tasks)
    scope = json.dumps(
        ["run-group", principal.user_id, body.idempotency_key], separators=(",", ":")
    )
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": scope},
    )
    existing = await session.scalar(
        sa.select(RunGroup).where(
            RunGroup.submitted_by == principal.user_id,
            RunGroup.idempotency_key == body.idempotency_key,
        )
    )
    if existing is not None:
        if existing.request_digest != digest:
            raise RunGroupRefused("idempotency key belongs to another run intent")
        return PreparedRunGroup(existing, tasks, True)

    targets = _targets(body)
    task_set_digest = _digest(
        [publication.manifest_digest]
        + [[row.ordinal, str(row.task.task_id), row.task.digest] for row in tasks]
    )
    group = RunGroup(
        dataset_id=body.dataset_id,
        dataset_manifest_digest=publication.manifest_digest,
        submitted_by=principal.user_id,
        idempotency_key=body.idempotency_key,
        request_digest=digest,
        task_set_digest=task_set_digest,
        n_attempts=body.run.n_attempts,
        selected_task_count=len(tasks),
        target_count=len(targets),
        planned_trial_count=len(tasks) * len(targets) * body.run.n_attempts,
        gateway=body.run.gateway,
        agent_credential_id=body.run.credential_id,
        judge_credential_id=body.run.judge_credential_id,
        environment=environment,
        sandbox_project_id=environment_kwargs.get("project_id"),
        sandbox_region=environment_kwargs.get("region"),
        sandbox_machine_type=environment_kwargs.get("machine_type"),
        sandbox_provisioning_model=environment_kwargs.get("provisioning_model"),
    )
    session.add(group)
    await session.flush()
    session.add_all(
        [
            RunGroupTask(
                group_id=group.group_id,
                ordinal=row.ordinal,
                task_id=row.task.task_id,
                task_digest=row.task.digest,
                archive_digest=row.task.archive_digest,
            )
            for row in tasks
        ]
        + [
            RunGroupTarget(
                group_id=group.group_id,
                ordinal=ordinal,
                harness=harness,
                model_name=model,
            )
            for ordinal, (harness, model) in enumerate(targets)
        ]
        + [
            RunGroupEnv(group_id=group.group_id, name=name, value=value)
            for name, value in body.run.env.as_mapping().items()
        ]
    )
    await session.flush()
    return PreparedRunGroup(group, tasks, False)


async def read_run_group(
    session: AsyncSession, group_id: UUID, principal: Principal
) -> RunGroupRead:
    group = await session.get(RunGroup, group_id)
    if group is None or not (
        principal.is_admin or group.submitted_by == principal.user_id
    ):
        raise RunGroupNotFound(f"no run group {group_id}")
    children = await session.execute(
        sa.select(RunGroupJob.task_id, RunGroupJob.job_id)
        .join(
            RunGroupTask,
            sa.and_(
                RunGroupTask.group_id == RunGroupJob.group_id,
                RunGroupTask.task_id == RunGroupJob.task_id,
            ),
        )
        .where(RunGroupJob.group_id == group_id)
        .order_by(RunGroupTask.ordinal)
    )
    return RunGroupRead(
        group_id=group.group_id,
        dataset_id=group.dataset_id,
        dataset_manifest_digest=group.dataset_manifest_digest,
        task_set_digest=group.task_set_digest,
        selected_task_count=group.selected_task_count,
        target_count=group.target_count,
        n_attempts=group.n_attempts,
        planned_trial_count=group.planned_trial_count,
        submitted_by=group.submitted_by,
        created_at=group.created_at,
        children=[
            RunGroupChildRead(task_id=task_id, job_id=job_id)
            for task_id, job_id in children
        ],
    )
