"""Durable benchmark selection and idempotency for run groups (Ticket 154)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
    JobSubmission,
    RunGroup,
    RunGroupEnv,
    RunGroupJob,
    RunGroupTarget,
    RunGroupTask,
    Task,
)
from ge_api.schemas import (
    RunGroupChildRead,
    RunGroupProgressRead,
    RunGroupRead,
    RunGroupSubmitRequest,
    RunGroupSubsetSelection,
    RunGroupTargetRead,
)
from ge_api.services.visibility import visible_to
from ge_core.harbor.provider_support import harness_is_credentialless
from ge_core.models.credential import CredentialRole
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus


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
    group_id: UUID
    tasks: tuple[SelectedTask, ...]
    publication: CanonicalDatasetPublication | None
    request_digest: str
    replayed: bool


@dataclass(frozen=True, slots=True)
class ExecutionSnapshot:
    """Resolved execution identity common to every child job."""

    targets: tuple[tuple[str, str | None], ...]
    credentials: tuple[tuple[CredentialRole, UUID], ...]
    env: tuple[tuple[str, str], ...]
    gateway: str | None
    n_attempts: int
    environment: str
    sandbox_project_id: str | None
    sandbox_region: str | None
    sandbox_machine_type: str | None
    sandbox_provisioning_model: str | None


def _digest(value: object) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(payload.encode()).hexdigest()


def request_intent_digest(body: RunGroupSubmitRequest) -> str:
    """Hash only caller intent so replay never depends on mutable catalog state."""
    intent = body.model_dump(mode="json")
    selection = intent["selection"]
    if selection["mode"] == "subset":
        selection["task_ids"] = sorted(selection["task_ids"])
    return _digest(intent)


def execution_snapshot(job: JobSubmission) -> ExecutionSnapshot:
    """Normalize the execution identity that was actually persisted on a job."""
    entries = job.harbor_job_config.get("agents") or []
    targets = tuple((entry["name"], entry.get("model_name")) for entry in entries)
    if not targets or any(not isinstance(name, str) for name, _ in targets):
        raise RunGroupRefused("child job has no normalized execution targets")
    missing_model = next(
        (
            harness
            for harness, model_name in targets
            if model_name is None and not harness_is_credentialless(harness)
        ),
        None,
    )
    if missing_model is not None:
        raise RunGroupRefused(
            f"model-driven harness {missing_model} resolved without a model"
        )
    attempts = job.harbor_job_config.get("n_attempts")
    if not isinstance(attempts, int) or attempts < 1:
        raise RunGroupRefused("child job has no normalized attempt policy")
    return ExecutionSnapshot(
        targets=targets,
        credentials=tuple(
            sorted(
                ((binding.role, binding.credential_id) for binding in job.credentials),
                key=lambda item: item[0].value,
            )
        ),
        env=tuple(sorted((row.name, row.value) for row in job.env)),
        gateway="litellm" if job.gateway_route is not None else None,
        n_attempts=attempts,
        environment=job.environment,
        sandbox_project_id=job.sandbox_project_id,
        sandbox_region=job.sandbox_region,
        sandbox_machine_type=job.sandbox_machine_type,
        sandbox_provisioning_model=job.sandbox_provisioning_model,
    )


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


async def prepare_run_group(
    session: AsyncSession,
    principal: Principal,
    body: RunGroupSubmitRequest,
) -> PreparedRunGroup:
    digest = request_intent_digest(body)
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
        return PreparedRunGroup(existing.group_id, (), None, digest, True)

    publication, tasks = await select_tasks(session, principal, body)
    return PreparedRunGroup(uuid4(), tasks, publication, digest, False)


async def finalize_run_group(
    session: AsyncSession,
    principal: Principal,
    body: RunGroupSubmitRequest,
    prepared: PreparedRunGroup,
    jobs: list[JobSubmission],
) -> RunGroup:
    """Persist one group only after every child agrees on resolved identity."""
    if prepared.replayed or prepared.publication is None:
        raise RunGroupRefused("an existing run group cannot be finalized again")
    if len(jobs) != len(prepared.tasks) or not jobs:
        raise RunGroupRefused("run-group fan-out did not create every child job")
    snapshots = tuple(execution_snapshot(job) for job in jobs)
    snapshot = snapshots[0]
    if any(candidate != snapshot for candidate in snapshots[1:]):
        raise RunGroupRefused("child jobs resolved to different execution plans")
    if tuple(job.task_id for job in jobs) != tuple(
        row.task.task_id for row in prepared.tasks
    ):
        raise RunGroupRefused("child jobs do not match the frozen task selection")

    task_set_digest = _digest(
        [prepared.publication.manifest_digest]
        + [
            [row.ordinal, str(row.task.task_id), row.task.digest]
            for row in prepared.tasks
        ]
    )
    bindings = dict(snapshot.credentials)
    group = RunGroup(
        group_id=prepared.group_id,
        dataset_id=body.dataset_id,
        dataset_manifest_digest=prepared.publication.manifest_digest,
        submitted_by=principal.user_id,
        idempotency_key=body.idempotency_key,
        request_digest=prepared.request_digest,
        task_set_digest=task_set_digest,
        n_attempts=snapshot.n_attempts,
        selected_task_count=len(prepared.tasks),
        target_count=len(snapshot.targets),
        planned_trial_count=(
            len(prepared.tasks) * len(snapshot.targets) * snapshot.n_attempts
        ),
        gateway=snapshot.gateway,
        agent_credential_id=bindings.get(CredentialRole.AGENT),
        judge_credential_id=bindings.get(CredentialRole.JUDGE),
        environment=snapshot.environment,
        sandbox_project_id=snapshot.sandbox_project_id,
        sandbox_region=snapshot.sandbox_region,
        sandbox_machine_type=snapshot.sandbox_machine_type,
        sandbox_provisioning_model=snapshot.sandbox_provisioning_model,
    )
    session.add(group)
    session.add_all(
        [
            RunGroupTask(
                group_id=group.group_id,
                ordinal=row.ordinal,
                task_id=row.task.task_id,
                task_digest=row.task.digest,
                archive_digest=row.task.archive_digest,
            )
            for row in prepared.tasks
        ]
        + [
            RunGroupTarget(
                group_id=group.group_id,
                ordinal=ordinal,
                harness=harness,
                model_name=model,
            )
            for ordinal, (harness, model) in enumerate(snapshot.targets)
        ]
        + [
            RunGroupEnv(group_id=group.group_id, name=name, value=value)
            for name, value in snapshot.env
        ]
    )
    await session.flush()
    session.add_all(
        [
            RunGroupJob(
                group_id=group.group_id,
                task_id=selected.task.task_id,
                job_id=job.job_id,
            )
            for selected, job in zip(prepared.tasks, jobs, strict=True)
        ]
    )
    await session.flush()
    return group


async def read_run_group(
    session: AsyncSession, group_id: UUID, principal: Principal
) -> RunGroupRead:
    group = await session.get(RunGroup, group_id)
    if group is None or not (
        principal.is_admin or group.submitted_by == principal.user_id
    ):
        raise RunGroupNotFound(f"no run group {group_id}")
    return (await _run_group_reads(session, (group,)))[0]


async def list_run_groups(
    session: AsyncSession,
    principal: Principal,
    *,
    dataset_id: UUID,
    limit: int,
    offset: int,
) -> tuple[list[RunGroupRead], int]:
    filters = [RunGroup.dataset_id == dataset_id]
    if not principal.is_admin:
        filters.append(RunGroup.submitted_by == principal.user_id)
    total = await session.scalar(
        sa.select(sa.func.count()).select_from(RunGroup).where(*filters)
    )
    groups = tuple(
        await session.scalars(
            sa.select(RunGroup)
            .where(*filters)
            .order_by(RunGroup.created_at.desc(), RunGroup.group_id.desc())
            .limit(limit)
            .offset(offset)
        )
    )
    return await _run_group_reads(session, groups), total or 0


async def _run_group_reads(
    session: AsyncSession, groups: tuple[RunGroup, ...]
) -> list[RunGroupRead]:
    if not groups:
        return []
    children = await session.execute(
        sa.select(
            RunGroupJob.group_id,
            RunGroupJob.task_id,
            RunGroupJob.job_id,
            JobSubmission.status,
        )
        .join(JobSubmission, JobSubmission.job_id == RunGroupJob.job_id)
        .join(
            RunGroupTask,
            sa.and_(
                RunGroupTask.group_id == RunGroupJob.group_id,
                RunGroupTask.task_id == RunGroupJob.task_id,
            ),
        )
        .where(RunGroupJob.group_id.in_(group.group_id for group in groups))
        .order_by(RunGroupJob.group_id, RunGroupTask.ordinal)
    )
    targets = await session.execute(
        sa.select(
            RunGroupTarget.group_id,
            RunGroupTarget.harness,
            RunGroupTarget.model_name,
        )
        .where(RunGroupTarget.group_id.in_(group.group_id for group in groups))
        .order_by(RunGroupTarget.group_id, RunGroupTarget.ordinal)
    )
    by_group: dict[UUID, list[RunGroupChildRead]] = {
        group.group_id: [] for group in groups
    }
    targets_by_group: dict[UUID, list[RunGroupTargetRead]] = {
        group.group_id: [] for group in groups
    }
    for group_id, task_id, job_id, status in children:
        by_group[group_id].append(
            RunGroupChildRead(task_id=task_id, job_id=job_id, status=status)
        )
    for group_id, harness, model_name in targets:
        targets_by_group[group_id].append(
            RunGroupTargetRead(harness=harness, model_name=model_name)
        )
    return [
        RunGroupRead(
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
            environment=group.environment,
            targets=targets_by_group[group.group_id],
            children=by_group[group.group_id],
            progress=_progress(by_group[group.group_id]),
        )
        for group in groups
    ]


def _progress(children: list[RunGroupChildRead]) -> RunGroupProgressRead:
    counts = {status: 0 for status in RunStatus}
    for child in children:
        counts[child.status] += 1
    terminal_count = sum(
        counts[status]
        for status in (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)
    )
    return RunGroupProgressRead(
        queued_count=counts[RunStatus.PENDING],
        running_count=counts[RunStatus.RUNNING],
        terminal_count=terminal_count,
        succeeded_count=counts[RunStatus.SUCCEEDED],
        failed_count=counts[RunStatus.FAILED],
        cancelled_count=counts[RunStatus.CANCELLED],
    )
