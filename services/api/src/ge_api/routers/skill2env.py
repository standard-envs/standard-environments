"""Private skill intake, conversion progress, and exact-version sharing requests."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from hashlib import sha256
from typing import Annotated, get_args
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import lazyload

from ge_api.db.tables import JobSubmission, Task, Trial
from ge_api.db.tables.skill2env import (
    Skill2EnvGeneration,
    Skill2EnvShareRequest,
    Skill2EnvSource,
    Skill2EnvTaskOrigin,
)
from ge_api.deps import (
    Contributor,
    CoreServices,
    CurrentUser,
    DbSession,
    ModelCatalogs,
    Storage,
    UploadSlot,
)
from ge_api.schemas import Page
from ge_api.services.jobs import request_job_cancellation
from ge_api.services.skill2env import (
    Skill2EnvRefused,
    admit_source_intake,
    store_sources,
    submit_generation,
    submit_revalidation,
)
from ge_api.skill2env_schemas import (
    SkillConfigurationRead,
    SkillGenerationRead,
    SkillHubItemRead,
    SkillSharingRequestRead,
    SkillSharingRequestsRead,
    SkillSharingWithdrawalRead,
    SkillSourcePreviewRead,
    SkillSourceRead,
    SkillTaskHistoryRead,
)
from ge_core.config import Settings, StorageBackend
from ge_core.plugins.skill2env.contracts import (
    DEFAULT_EFFORT,
    DEFAULT_MODEL,
    MAX_UPLOAD_BYTES,
    GenerationOptions,
    SkillSource,
)

router = APIRouter(prefix="/skill2env", tags=["skill2env"])
_MAX_OWNER_SHARING_REQUESTS = 256


class GitHubPreview(BaseModel):
    """A public skill folder to resolve into an immutable snapshot."""

    model_config = ConfigDict(extra="forbid")
    url: str = Field(min_length=1, max_length=2048)
    skill_path: str | None = Field(default=None, max_length=1000)


class SkillHubPreview(BaseModel):
    """One skill path discovered from NVIDIA SkillHub on GitHub."""

    path: str = Field(min_length=1, max_length=1000)


class GenerationSubmit(GenerationOptions):
    """An owned source and saved credential with retry-safe generation intent."""

    source_id: UUID
    credential_id: UUID
    idempotency_key: str = Field(min_length=1, max_length=128)


class SharingRequest(BaseModel):
    """Trial sharing is explicit; an empty selection shares no trial history."""

    model_config = ConfigDict(extra="forbid")
    selected_trial_ids: list[UUID] = Field(default_factory=list, max_length=1000)


def source_read(source: Skill2EnvSource) -> SkillSourceRead:
    """Return the owner's source preview without storage URLs or credential values."""
    return SkillSourceRead(source_id=source.source_id, **source.snapshot)


async def generation_read(
    session: AsyncSession,
    generation: Skill2EnvGeneration,
    *,
    source: Skill2EnvSource | None = None,
    job: JobSubmission | None = None,
) -> SkillGenerationRead:
    """Project one durable conversion together with its canonical job status."""
    if source is None:
        source = await session.get(Skill2EnvSource, generation.source_id)
    if job is None:
        job = await session.get(
            JobSubmission, generation.job_id, options=[lazyload("*")]
        )
    assert source is not None and job is not None
    return SkillGenerationRead.model_validate(
        {
            "generation_id": str(generation.generation_id),
            "job_id": str(job.job_id),
            "status": job.status.value,
            "stage": job.status.value
            if job.status.value in {"failed", "cancelled"}
            else generation.stage,
            "source": source_read(source),
            "options": generation.options,
            "candidates": generation.candidates,
            "created_at": generation.created_at,
            "updated_at": generation.updated_at,
            "error": generation.error
            or (
                "Conversion failed; inspect the private job logs"
                if job.status.value == "failed"
                else None
            ),
        }
    )


async def owned_generation(
    session, generation_id: UUID, owner_id: str
) -> Skill2EnvGeneration:
    """Foreign and missing conversion IDs produce the same response."""
    row = await session.scalar(
        sa.select(Skill2EnvGeneration).where(
            Skill2EnvGeneration.generation_id == generation_id,
            Skill2EnvGeneration.owner_id == owner_id,
        )
    )
    if row is None:
        raise HTTPException(404, "conversion not found")
    return row


@router.get("/skillhub", response_model=Page[SkillHubItemRead])
async def catalog(
    principal: CurrentUser,
    q: Annotated[str, Query(max_length=200)] = "",
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    """Search the refreshed GitHub SkillHub index without downloading skill contents."""
    from ge_core.plugins.skill2env.sources import search_skillhub

    try:
        items, total = await search_skillhub(q, limit, offset)
    except ValueError as exc:
        raise HTTPException(503, str(exc)) from None
    return {"items": items, "total": total, "limit": limit, "offset": offset}


async def _require_source_intake(
    settings: Settings, session: AsyncSession, owner_id: str
) -> None:
    """Admit configured execution and owner capacity before source snapshot I/O."""
    local = (
        settings.environment_name == "local"
        and settings.skill2env.backend == "docker"
        and settings.storage.backend is StorageBackend.LOCAL
    )
    hosted = (
        settings.skill2env.backend == "gcpbatch" and not settings.skill2env_missing()
    )
    if not (settings.skill2env.enabled and (local or hosted)):
        raise HTTPException(
            409,
            "Skill2Env source intake requires configured GCP execution with GCS "
            "or enabled local Docker with local storage",
        )
    try:
        await admit_source_intake(session, owner_id)
    except Skill2EnvRefused as exc:
        raise HTTPException(429, str(exc)) from exc


async def _snapshot_sources(
    session: AsyncSession,
    owner_id: str,
    preview: Callable[..., Awaitable[list[SkillSource]]],
    *args: object,
) -> list[Skill2EnvSource]:
    """Durably charge exact source snapshots before their first immutable write."""
    rows: list[Skill2EnvSource] = []

    async def record(sources: list[SkillSource]) -> None:
        """Keep immutable ownership across cancellation and later request rollback."""
        factory = async_sessionmaker(
            bind=session.bind,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        async with factory() as record_session:
            rows.extend(await store_sources(record_session, owner_id, sources))
            await record_session.commit()

    await preview(*args, before_store=record)
    return rows


@router.post("/sources/github", response_model=SkillSourcePreviewRead)
async def github_source(
    body: GitHubPreview,
    principal: Contributor,
    session: DbSession,
    storage: Storage,
    services: CoreServices,
) -> dict:
    """Resolve a public GitHub skill folder without executing supplied content."""
    await _require_source_intake(services.settings, session, principal.user_id)
    from ge_core.plugins.skill2env.sources import SkillSourceUnavailable, preview_github

    try:
        rows = await _snapshot_sources(
            session,
            principal.user_id,
            preview_github,
            storage,
            body.url,
            body.skill_path,
        )
    except SkillSourceUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"items": [source_read(row) for row in rows]}


@router.post(
    "/sources/upload",
    response_model=SkillSourcePreviewRead,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/zip": {"schema": {"type": "string", "format": "binary"}}
            },
        }
    },
)
async def uploaded_source(
    request: Request,
    principal: Contributor,
    session: DbSession,
    storage: Storage,
    services: CoreServices,
    _slot: UploadSlot,
) -> dict:
    """Accept a bounded raw ZIP and preview the selectable skills inside it."""
    await _require_source_intake(services.settings, session, principal.user_id)
    from pathlib import Path
    from tempfile import TemporaryDirectory

    from ge_core.plugins.skill2env.sources import preview_upload

    intake_root = services.settings.bundle_root / "skill2env-intake"
    intake_root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="upload-", dir=intake_root) as temporary:
        archive = Path(temporary) / "source.zip"
        size = 0
        with archive.open("wb") as target:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(413, "ZIP upload exceeds 32 MiB")
                target.write(chunk)
        try:
            rows = await _snapshot_sources(
                session, principal.user_id, preview_upload, storage, archive
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    return {"items": [source_read(row) for row in rows]}


@router.post("/sources/skillhub", response_model=SkillSourcePreviewRead)
async def skillhub_source(
    body: SkillHubPreview,
    principal: Contributor,
    session: DbSession,
    storage: Storage,
    services: CoreServices,
) -> dict:
    """Snapshot a selected pinned SkillHub skill for this owner."""
    await _require_source_intake(services.settings, session, principal.user_id)
    from ge_core.plugins.skill2env.sources import (
        SkillSourceUnavailable,
        preview_skillhub,
    )

    try:
        rows = await _snapshot_sources(
            session, principal.user_id, preview_skillhub, storage, body.path
        )
    except SkillSourceUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"items": [source_read(row) for row in rows]}


@router.post("/generations", status_code=201, response_model=SkillGenerationRead)
async def generate(
    body: GenerationSubmit,
    principal: Contributor,
    session: DbSession,
    services: CoreServices,
    catalogs: ModelCatalogs,
) -> SkillGenerationRead:
    """Admit one credential-scoped conversion through the existing job system."""
    # This API precedes worker dispatch/import in the plugin lifecycle layer.
    # Keep Skill2Env disabled until that layer serves its registered job kind.
    try:
        row = await submit_generation(
            session,
            settings=services.settings,
            catalogs=catalogs,
            secrets=services.secrets,
            owner_id=principal.user_id,
            source_id=body.source_id,
            credential_id=body.credential_id,
            options=GenerationOptions(
                **body.model_dump(
                    include={
                        "model",
                        "reasoning_effort",
                        "max_tasks_per_skill",
                        "project",
                        "assignment",
                    }
                )
            ),
            idempotency_key=body.idempotency_key,
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except Skill2EnvRefused as exc:
        raise HTTPException(409, str(exc)) from exc
    return await generation_read(session, row)


@router.get("/generations", response_model=Page[SkillGenerationRead])
async def list_generations(
    principal: CurrentUser,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    """List only this owner's conversions, including partially accepted results."""
    where = Skill2EnvGeneration.owner_id == principal.user_id
    rows = await session.execute(
        sa.select(Skill2EnvGeneration, Skill2EnvSource, JobSubmission)
        .join(
            Skill2EnvSource, Skill2EnvSource.source_id == Skill2EnvGeneration.source_id
        )
        .join(JobSubmission, JobSubmission.job_id == Skill2EnvGeneration.job_id)
        .options(lazyload("*"))
        .where(where)
        .order_by(Skill2EnvGeneration.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    total = await session.scalar(
        sa.select(sa.func.count()).select_from(Skill2EnvGeneration).where(where)
    )
    return {
        "items": [
            await generation_read(session, row, source=source, job=job)
            for row, source, job in rows
        ],
        "total": total or 0,
        "limit": limit,
        "offset": offset,
    }


@router.get("/generations/{generation_id}", response_model=SkillGenerationRead)
async def read_generation(
    generation_id: UUID, principal: CurrentUser, session: DbSession
) -> SkillGenerationRead:
    """Read owner-only durable progress and candidate outcomes."""
    return await generation_read(
        session, await owned_generation(session, generation_id, principal.user_id)
    )


@router.post("/generations/{generation_id}/cancel", response_model=SkillGenerationRead)
async def cancel_generation(
    generation_id: UUID, principal: Contributor, session: DbSession
) -> SkillGenerationRead:
    """Record cancellation intent; the worker owns sandbox cleanup."""
    row = await owned_generation(session, generation_id, principal.user_id)
    job = await session.scalar(
        sa.select(JobSubmission)
        .where(JobSubmission.job_id == row.job_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    assert job is not None
    await session.refresh(row)
    await request_job_cancellation(session, job)
    return await generation_read(session, row)


@router.post(
    "/tasks/{task_id}/sharing-requests",
    status_code=201,
    response_model=SkillSharingRequestRead,
)
async def request_sharing(
    task_id: UUID, body: SharingRequest, principal: Contributor, session: DbSession
) -> dict:
    """Record exact-version sharing intent without granting publication or
    trial access."""
    task = await session.scalar(
        sa.select(Task)
        .join(Skill2EnvTaskOrigin, Skill2EnvTaskOrigin.task_id == Task.task_id)
        .where(Task.task_id == task_id, Task.contributor_id == principal.user_id)
    )
    if task is None:
        raise HTTPException(404, "generated task not found")
    key = int.from_bytes(
        sha256(f"skill2env-sharing:{principal.user_id}".encode()).digest()[:8],
        signed=True,
    )
    if not await session.scalar(sa.select(sa.func.pg_try_advisory_xact_lock(key))):
        raise HTTPException(429, "Another sharing request is in progress; retry later")
    retained = (
        await session.execute(
            sa.select(sa.func.count())
            .select_from(Skill2EnvShareRequest)
            .where(Skill2EnvShareRequest.owner_id == principal.user_id)
        )
    ).scalar_one()
    if retained >= _MAX_OWNER_SHARING_REQUESTS:
        raise HTTPException(
            429,
            f"Sharing request quota reached ({_MAX_OWNER_SHARING_REQUESTS} "
            "retained requests); "
            "an operator must review retained requests before retrying",
        )
    selected = list(dict.fromkeys(body.selected_trial_ids))
    if selected:
        await session.execute(
            sa.select(JobSubmission.job_id)
            .join(Trial, Trial.job_id == JobSubmission.job_id)
            .where(
                Trial.trial_id.in_(selected),
                Trial.task_id == task_id,
                JobSubmission.submitted_by == principal.user_id,
            )
            .order_by(JobSubmission.job_id)
            .with_for_update(read=True, of=JobSubmission)
        )
        trials = set(
            await session.scalars(
                sa.select(Trial.trial_id)
                .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
                .where(
                    Trial.trial_id.in_(selected),
                    Trial.task_id == task_id,
                    JobSubmission.submitted_by == principal.user_id,
                    JobSubmission.purged_at.is_(None),
                )
            )
        )
        if trials != set(selected):
            raise HTTPException(
                422, "select only your own trials for this exact task version"
            )
    row = Skill2EnvShareRequest(
        owner_id=principal.user_id,
        task_id=task_id,
        digest=task.digest,
        selected_trial_ids=selected,
        status="pending",
    )
    session.add(row)
    await session.flush()
    return {
        "request_id": str(row.request_id),
        "task_id": str(task_id),
        "digest": task.digest,
        "selected_trial_ids": selected,
        "status": row.status,
    }


@router.post(
    "/sharing-requests/{request_id}/withdraw", response_model=SkillSharingWithdrawalRead
)
async def withdraw_sharing(
    request_id: UUID, principal: Contributor, session: DbSession
) -> dict:
    """Withdraw an owner's request while retaining the immutable intent record."""
    row = await session.scalar(
        sa.select(Skill2EnvShareRequest)
        .where(
            Skill2EnvShareRequest.request_id == request_id,
            Skill2EnvShareRequest.owner_id == principal.user_id,
        )
        .with_for_update()
    )
    if row is None:
        raise HTTPException(404, "sharing request not found")
    if row.status == "pending":
        row.status, row.withdrawn_at = "withdrawn", datetime.now(UTC)
    return {"request_id": str(row.request_id), "status": row.status}


@router.get("/config", response_model=SkillConfigurationRead)
async def configuration(principal: CurrentUser, services: CoreServices) -> dict:
    """Expose enablement and accepted efforts without private configuration."""
    return {
        "enabled": services.settings.skill2env.enabled
        and not services.settings.skill2env_missing(),
        "default_model": DEFAULT_MODEL,
        "default_effort": DEFAULT_EFFORT,
        "max_upload_bytes": MAX_UPLOAD_BYTES,
        "reasoning_efforts": get_args(
            GenerationOptions.model_fields["reasoning_effort"].annotation
        ),
    }


@router.post(
    "/tasks/{task_id}/revalidate", status_code=201, response_model=SkillGenerationRead
)
async def revalidate_task(
    task_id: UUID, principal: Contributor, session: DbSession, services: CoreServices
) -> SkillGenerationRead:
    """Queue isolated, credential-free validation of an exact edited owned version."""
    if not services.settings.skill2env.enabled or services.settings.skill2env_missing():
        raise HTTPException(409, "Skill2Env validation is not enabled or ready")
    task = await session.scalar(
        sa.select(Task)
        .join(Skill2EnvTaskOrigin, Skill2EnvTaskOrigin.task_id == Task.task_id)
        .where(Task.task_id == task_id, Task.contributor_id == principal.user_id)
    )
    if task is None:
        raise HTTPException(404, "generated task not found")
    try:
        generation = await submit_revalidation(session, task, services.settings)
    except Skill2EnvRefused as exc:
        raise HTTPException(409, str(exc)) from exc
    return await generation_read(session, generation)


@router.get("/tasks/{task_id}/history", response_model=SkillTaskHistoryRead)
async def task_history(
    task_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    versions_limit: Annotated[int, Query(ge=1, le=100)] = 50,
    versions_offset: Annotated[int, Query(ge=0)] = 0,
    runs_limit: Annotated[int, Query(ge=1, le=100)] = 50,
    runs_offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    """Return immutable owned versions and preserved runs across private edits."""
    task = await session.scalar(
        sa.select(Task).where(
            Task.task_id == task_id, Task.contributor_id == principal.user_id
        )
    )
    if task is None or await session.get(Skill2EnvTaskOrigin, task_id) is None:
        raise HTTPException(404, "generated task not found")
    family = (
        Task.org == task.org,
        Task.name == task.name,
        Task.contributor_id == principal.user_id,
    )
    versions = list(
        await session.scalars(
            sa.select(Task)
            .where(*family)
            .order_by(Task.version.desc(), Task.task_id)
            .limit(versions_limit)
            .offset(versions_offset)
        )
    )
    current_id = (
        await session.scalar(
            sa.select(Task.task_id)
            .where(*family, Task.superseded_by_task_id.is_(None))
            .order_by(Task.version.desc(), Task.task_id)
            .limit(1)
        )
        or task_id
    )
    jobs = list(
        await session.scalars(
            sa.select(JobSubmission)
            .where(
                JobSubmission.task_id.in_(sa.select(Task.task_id).where(*family)),
                JobSubmission.submitted_by == principal.user_id,
                JobSubmission.kind == "harbor_run",
                JobSubmission.purged_at.is_(None),
            )
            .order_by(JobSubmission.submitted_at.desc(), JobSubmission.job_id.desc())
            .limit(runs_limit)
            .offset(runs_offset)
        )
    )
    return {
        "versions": [
            {
                "task_id": str(row.task_id),
                "digest": row.digest,
                "version": row.version,
                "current": row.superseded_by_task_id is None,
            }
            for row in versions
        ],
        "runs": [
            {
                "job_id": str(row.job_id),
                "task_id": str(row.task_id),
                "status": row.status.value,
                "earlier_task_version": row.task_id != current_id,
                "created_at": row.submitted_at,
            }
            for row in jobs
        ],
    }


@router.get(
    "/tasks/{task_id}/sharing-requests", response_model=SkillSharingRequestsRead
)
async def sharing_requests(
    task_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    """Recover this owner's pending and withdrawn requests for the exact version."""
    task = await session.scalar(
        sa.select(Task.task_id)
        .join(Skill2EnvTaskOrigin, Skill2EnvTaskOrigin.task_id == Task.task_id)
        .where(Task.task_id == task_id, Task.contributor_id == principal.user_id)
    )
    if task is None:
        raise HTTPException(404, "generated task not found")
    rows = await session.scalars(
        sa.select(Skill2EnvShareRequest)
        .where(
            Skill2EnvShareRequest.task_id == task_id,
            Skill2EnvShareRequest.owner_id == principal.user_id,
        )
        .order_by(
            Skill2EnvShareRequest.created_at.desc(),
            Skill2EnvShareRequest.request_id.desc(),
        )
        .limit(limit)
        .offset(offset)
    )
    return {
        "items": [
            {
                "request_id": str(row.request_id),
                "task_id": str(row.task_id),
                "digest": row.digest,
                "status": row.status,
                "selected_trial_ids": row.selected_trial_ids,
            }
            for row in rows
        ]
    }
