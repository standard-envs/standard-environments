"""Immutable contracts for skill intake, conversion, and portfolio import."""

from __future__ import annotations

from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

UPSTREAM_REVISION = "3fe416cecfeb1ac1d62bd1b5e799f8f248c5ba91"
UPSTREAM_URL = "https://github.com/NVlabs/Skill2Env"
GENERATION_KIND = "skill2env_generate"
DEFAULT_MODEL = "gpt-5.6-sol"
DEFAULT_EFFORT: Literal["xhigh"] = "xhigh"
MAX_SOURCE_BYTES = 128 * 1024**2
MAX_UPLOAD_BYTES = 32 * 1024**2
MAX_SOURCE_FILES = 10_000


class SkillSource(BaseModel):
    """One selected skill and its immutable, private source snapshot."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    source_kind: Literal["github", "upload", "skillhub"]
    source_url: str | None = None
    source_revision: str | None = None
    skill_path: str
    name: str
    description: str = ""
    license: str = "unknown"
    manifest_digest: str
    bundle_digest: str
    file_count: int = Field(ge=1, le=MAX_SOURCE_FILES)
    size_bytes: int = Field(ge=0, le=MAX_SOURCE_BYTES)


class GenerationOptions(BaseModel):
    """Upstream generation defaults, with bounded optional user choices."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    model: str = Field(default=DEFAULT_MODEL, min_length=1, max_length=200)
    reasoning_effort: Literal["low", "medium", "high", "xhigh", "max"] = DEFAULT_EFFORT
    max_tasks_per_skill: int | None = Field(default=None, ge=1, le=8)


class GenerationInput(BaseModel):
    """Secret-free request frozen when the job is admitted."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    job_id: UUID
    owner_id: str
    source: SkillSource
    options: GenerationOptions = Field(default_factory=GenerationOptions)
    revalidate_task_id: UUID | None = None
    revalidate_task_digest: str | None = None
    revalidate_archive_digest: str | None = None

    @model_validator(mode="after")
    def exact_revalidation(self) -> Self:
        """Require task identity and both immutable references together."""
        values = (
            self.revalidate_task_id,
            self.revalidate_task_digest,
            self.revalidate_archive_digest,
        )
        if any(value is not None for value in values) and any(
            value is None for value in values
        ):
            raise ValueError("revalidation requires a task ID, digest, and archive")
        return self


class CandidateResult(BaseModel):
    """A candidate's trusted validation outcome and immutable artifact references."""

    model_config = ConfigDict(extra="forbid")
    variant: int = Field(ge=0, le=7)
    task_name: str
    status: Literal["retained", "skipped", "failed", "infra_failed"]
    reason_code: str | None = None
    reason: str | None = None
    task_id: UUID | None = None
    task_digest: str | None = None
    archive_digest: str | None = None
    evidence_digest: str | None = None


class GenerationResult(BaseModel):
    """Credential-free validation manifest consumed by the trusted importer."""

    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["1"] = "1"
    job_id: UUID
    owner_id: str
    source_bundle_digest: str
    converter_revision: str = UPSTREAM_REVISION
    candidates: list[CandidateResult] = Field(max_length=8)
