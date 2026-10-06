"""Typed private Skill2Env portfolio and owner deletion response contracts."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from ge_core.plugins.skill2env.contracts import (
    CandidateResult,
    GenerationOptions,
    SkillSource,
)
from ge_core.ports.runner import RunStatus


class SkillSourceRead(SkillSource):
    """An immutable source snapshot identified within its owner's portfolio."""

    source_id: UUID


class SkillSourcePreviewRead(BaseModel):
    """Selectable owned skill snapshots returned by source intake."""

    items: list[SkillSourceRead]


class SkillHubItemRead(BaseModel):
    """One GitHub-discovered skill with source and license attribution."""

    path: str
    name: str
    description: str
    license: str
    source_url: str | None
    source_revision: str | None


class SkillGenerationRead(BaseModel):
    """Canonical lifecycle and exact candidate outcomes for one private conversion."""

    generation_id: UUID
    job_id: UUID
    status: RunStatus
    stage: str
    source: SkillSourceRead
    options: GenerationOptions
    candidates: list[CandidateResult]
    created_at: datetime
    updated_at: datetime
    error: str | None


class SkillSharingRequestRead(BaseModel):
    """Exact-version sharing intent and explicitly selected optional trial history."""

    request_id: UUID
    task_id: UUID
    digest: str
    status: Literal["pending", "withdrawn"]
    selected_trial_ids: list[UUID]


class SkillSharingRequestsRead(BaseModel):
    """An owner's persisted sharing requests for one immutable task version."""

    items: list[SkillSharingRequestRead]


class SkillSharingWithdrawalRead(BaseModel):
    """The durable final state of an owner's withdrawn sharing request."""

    request_id: UUID
    status: Literal["withdrawn"]


class SkillConfigurationRead(BaseModel):
    """Operator enablement and converter choices without private configuration."""

    enabled: bool
    reasoning_efforts: list[str]
    default_model: str
    default_effort: str
    max_upload_bytes: int


class SkillTaskVersionRead(BaseModel):
    """One immutable version within an owned generated task's history."""

    task_id: UUID
    digest: str
    version: int
    current: bool


class SkillTaskRunRead(BaseModel):
    """A retained owned run identified against its original immutable task version."""

    job_id: UUID
    task_id: UUID
    status: RunStatus
    earlier_task_version: bool
    created_at: datetime


class SkillTaskHistoryRead(BaseModel):
    """Owned immutable task versions and their retained execution history."""

    versions: list[SkillTaskVersionRead]
    runs: list[SkillTaskRunRead]


class OwnedRunDeletionPreviewRead(BaseModel):
    """Confirmation for the terminal runs selected by their owner."""

    preview_token: str
    job_ids: list[UUID]
    expires_at: datetime


class OwnedRunDeletionRead(BaseModel):
    """Durable audit identity and per-run outcome of the selected deletion."""

    purge_id: UUID
    deleted_job_ids: list[UUID]
    failed_job_ids: list[UUID]
