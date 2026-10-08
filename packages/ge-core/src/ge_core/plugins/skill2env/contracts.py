"""Bounded contracts for skill intake, conversion, and portfolio import."""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from ge_core.models.common import DIGEST_PATTERN, Digest

# Inventory fingerprints retain upstream's bare hex form; they are not CAS keys.
SourceFingerprint = Annotated[
    str, StringConstraints(pattern=DIGEST_PATTERN.replace("^sha256:", "^(?:sha256:)?"))
]

UPSTREAM_REVISION = "3fe416cecfeb1ac1d62bd1b5e799f8f248c5ba91"
UPSTREAM_URL = "https://github.com/NVlabs/Skill2Env"
GENERATION_KIND = "skill2env_generate"
# Request defaults stay usable on control-plane hosts without importing Harbor.
# Boundary tests verify parity with the pinned NVIDIA generator defaults.
DEFAULT_MODEL = "gpt-5.6-sol"
DEFAULT_EFFORT: Literal["xhigh"] = "xhigh"
MAX_SOURCE_BYTES = 128 * 1024**2
MAX_SOURCE_SKILLS = 32
MAX_UPLOAD_BYTES = 32 * 1024**2
MAX_SOURCE_FILES = 10_000
MAX_VARIANTS = 8
PROGRESS_STATUSES = frozenset({"candidate", "skipped", "failed"})
MAX_CANDIDATE_FILES = 10_000
MAX_CANDIDATE_BYTES = 128 * 1024**2
# Reserve half the task budget for authored recipes, grading and metadata.
MAX_PROJECT_FILES = MAX_CANDIDATE_FILES // 2
MAX_PROJECT_BYTES = MAX_CANDIDATE_BYTES // 2
# Keep 2 GiB for Docker and the host, plus 256 MiB for each network helper.
CREATOR_MEMORY_RESERVE_MB = 2048 + 2 * 256
MIN_CREATOR_MEMORY_MB = 6
VALIDATION_CPUS = 2
VALIDATION_MEMORY_MB = 4096
DEFAULT_GENERATION_HOSTS = (
    "chatgpt.com",
    "auth.openai.com",
    "api.openai.com",
    "github.com",
    "raw.githubusercontent.com",
    "pypi.org",
    "files.pythonhosted.org",
    "registry.npmjs.org",
    "docs.python.org",
    "developer.nvidia.com",
)
# The phase runtime consumes this bound before mounting the native login file.
MAX_AUTH_BYTES = 1024**2
CREATION_SUMMARY = MappingProxyType(
    {
        "schema_valid": True,
        "creation_checks_passed": True,
        "runtime_validated": False,
        "quality_check_passed": False,
    }
)
PASSING_VALIDATION_SUMMARY = MappingProxyType(
    {
        "oracle_reward": 1,
        "nop_reward": 0,
        "oracle_exceptions": 0,
        "nop_exceptions": 0,
        "schema_valid": True,
        "quality_check_passed": False,
    }
)


def is_creation_evidence(evidence: dict) -> bool:
    """Recognize structural creation evidence without claiming trial rewards."""
    return all(
        evidence.get(key) == value for key, value in CREATION_SUMMARY.items()
    ) and not any(key in evidence for key in ("harbor", "oracle_reward", "nop_reward"))


def creator_memory_limit_mb(memory_mb: int, max_parallel_workers: int) -> int:
    """Bound each creator while reserving host and network-helper memory."""
    limit = (memory_mb - CREATOR_MEMORY_RESERVE_MB) // max_parallel_workers
    if limit < MIN_CREATOR_MEMORY_MB:
        raise ValueError("insufficient creator memory after host/network reserve")
    return limit


def iter_regular_tree(
    root: Path, *, max_files: int | None = None, max_bytes: int | None = None
) -> Iterator[Path]:
    """Yield regular candidate entries while enforcing shared count and byte limits."""
    if root.is_symlink() or not root.is_dir():
        raise ValueError("invalid candidate tree")
    max_files = MAX_CANDIDATE_FILES if max_files is None else max_files
    max_bytes = MAX_CANDIDATE_BYTES if max_bytes is None else max_bytes
    count, total = 0, 0
    pending = [root]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                count += 1
                if count > max_files:
                    raise ValueError("candidate exceeds file count limit")
                path = Path(entry.path)
                if entry.is_symlink() or not (entry.is_file() or entry.is_dir()):
                    raise ValueError("candidate contains a link or special file")
                if entry.is_file():
                    info = entry.stat()
                    if info.st_nlink != 1:
                        raise ValueError("candidate contains a hardlink")
                    total += info.st_size
                else:
                    pending.append(path)
                if total > max_bytes:
                    raise ValueError("candidate exceeds byte limit")
                yield path


def validate_regular_tree(
    root: Path, *, max_files: int | None = None, max_bytes: int | None = None
) -> None:
    """Check a candidate tree without accumulating all entries in memory."""
    for _path in iter_regular_tree(root, max_files=max_files, max_bytes=max_bytes):
        pass


class SkillSource(BaseModel):
    """One selected skill and its immutable, private source snapshot."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    source_kind: Literal["github", "upload", "skillhub"]
    source_url: str | None = None
    original_source_url: str | None = None
    source_revision: str | None = None
    skill_path: str
    name: str
    description: str = ""
    license: str = "unknown"
    manifest_digest: Digest
    bundle_digest: SourceFingerprint
    file_count: int = Field(ge=1, le=MAX_SOURCE_FILES)
    size_bytes: int = Field(ge=0, le=MAX_SOURCE_BYTES)


class ProjectInput(BaseModel):
    """A public project pinned to the Git objects the user wants evaluated."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    repository_url: str = Field(max_length=512)
    commit: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]
    comparison_commit: (
        Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")] | None
    ) = None

    @field_validator("repository_url")
    @classmethod
    def public_repository(cls, value: str) -> str:
        """Normalize a credential-free public GitHub repository URL."""
        match = re.fullmatch(
            r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/?", value
        )
        if match is None:
            raise ValueError("use a public HTTPS GitHub repository URL")
        owner, repo = match[1], match[2].removesuffix(".git")
        if owner in {".", ".."} or repo in {"", ".", ".."}:
            raise ValueError("GitHub URL must name an owner and repository")
        return f"https://github.com/{owner}/{repo}"


class GenerationOptions(BaseModel):
    """Upstream generation defaults, with bounded optional user choices."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    model: str = Field(default=DEFAULT_MODEL, min_length=1, max_length=200)
    reasoning_effort: Literal["low", "medium", "high", "xhigh", "max"] = DEFAULT_EFFORT
    max_tasks_per_skill: int | None = Field(default=None, ge=1, le=MAX_VARIANTS)
    project: ProjectInput | None = None
    assignment: str | None = Field(default=None, min_length=1, max_length=8000)

    @model_validator(mode="after")
    def project_assignment(self) -> Self:
        """Require a usable assignment when a project is supplied."""
        if self.project is not None and not (self.assignment or "").strip():
            raise ValueError("a supplied project requires an assignment")
        return self


class GenerationInput(BaseModel):
    """Secret-free request frozen when the job is admitted."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    job_id: UUID
    owner_id: str
    source: SkillSource
    options: GenerationOptions = Field(default_factory=GenerationOptions)
    revalidate_task_id: UUID | None = None
    revalidate_task_digest: Digest | None = None
    revalidate_archive_digest: Digest | None = None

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
    """A candidate's trusted creation or validation outcome and artifact references."""

    # Validation fills references incrementally; the importer checks retained
    # references and unique variants before assigning portfolio task IDs.
    model_config = ConfigDict(extra="forbid")
    variant: int = Field(ge=0, le=MAX_VARIANTS - 1)
    task_name: str
    status: Literal["retained", "skipped", "failed", "infra_failed"]
    reason_code: str | None = None
    reason: str | None = None
    task_id: UUID | None = None
    task_digest: Digest | None = None
    archive_digest: Digest | None = None
    evidence_digest: Digest | None = None


class GenerationResult(BaseModel):
    """Credential-free creation or validation manifest for the trusted importer."""

    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["1"] = "1"
    job_id: UUID
    owner_id: str
    source_bundle_digest: SourceFingerprint
    converter_revision: str = UPSTREAM_REVISION
    candidates: list[CandidateResult] = Field(max_length=MAX_VARIANTS)
