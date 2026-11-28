"""Strict, local-only preflight for canonical Harbor dataset manifests."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import time
import tomllib
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from operator import attrgetter
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal, Protocol, Self

import rfc8785
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

from ge_api.services.bundles import (
    BundleError,
    BundleMetadata,
    TaskComposeRefused,
    harbor_content_digest,
    harbor_content_digest_from_entries,
    parse_bundle,
)
from ge_api.services.image_spec import directory_digest
from ge_api.settings import DEFAULT_MAX_TASK_BYTES
from ge_core.layer_manifest import (
    MAX_LAYER_MANIFEST_BYTES,
    LayerEntry,
    decode_layer_manifest,
    digest_bytes,
    encode_layer_manifest,
    read_layer_manifest,
    tree_resources,
)
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage
from ge_core.publish_progress import end_pass, file_done, start_pass
from ge_core.storage_stream import CorruptObject, TooLarge
from ge_core.task_tree import (
    LazyFiles,
    ManifestPath,
    ManifestTree,
    StoredTreeCorrupt,
    TaskPath,
)
from ge_core.taxonomy_evidence import (
    TaxonomyEvidenceError,
    taxonomy_evidence_digest,
    taxonomy_evidence_from_bundle,
)

_URI_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_PRIVATE_KEY_RE = re.compile(r"BEGIN [A-Z0-9 ]*PRIVATE KEY")
_CHUNK = 1024 * 1024
_STAT_IDENTITY = attrgetter(
    "st_dev", "st_ino", "st_mode", "st_nlink", "st_size", "st_mtime_ns", "st_ctime_ns"
)
_ALLOWED_CREDENTIAL_FIELDS = {
    "env_var",
    "description",
    "required",
    "third_party_api",
}

#: The manifest's file name, which is part of the V1 format rather than a
#: default anyone may override. Declared here, beside the reader that resolves
#: it, and re-exported by `harbor_dataset_curate` for the writer half -- one
#: constant, because two spellings of it drift silently and the symptom is an
#: envelope nothing can find.
MANIFEST_NAME = "harbor-dataset-manifest.v1.json"

Digest = Annotated[str, StringConstraints(pattern=r"^sha256:[0-9a-f]{64}$")]
NonEmpty = Annotated[str, StringConstraints(min_length=1)]
Commit = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]


@dataclass(frozen=True, slots=True)
class ManifestLocation:
    root: Path | str
    manifest: PurePosixPath = PurePosixPath(MANIFEST_NAME)


#: Curated manifests run about 2 KiB per task. The per-task allowance keeps
#: large released datasets within a predictable read budget.
_CURATED_MANIFEST_BYTES_PER_TASK = 32 * 1024


@dataclass(frozen=True, slots=True)
class ImportLimits:
    max_manifest_bytes: int = 32 * 1024 * 1024
    max_source_validation_bytes: int = 512 * 1024 * 1024
    #: Aggregate across all declared license_evidence files, not per-file
    #: (ticket 134): README/LICENSE text is realistically kilobytes, not GiB.
    max_license_evidence_bytes: int = 8 * 1024 * 1024
    # Task count is not publication policy; callers may opt into a finite limit.
    # Normal imports remain bounded by byte, file, and time limits.
    max_tasks: int | None = None
    max_app_definitions: int = 256
    max_app_refs_per_task: int = 64
    max_path_bytes: int = 512
    max_path_depth: int = 32
    max_entries_per_task: int = 100_000
    max_entries_per_job: int = 10_000_000
    max_files_per_task: int = 100_000
    max_files_per_job: int = 10_000_000
    max_file_bytes: int = 4 * 1024**3
    max_task_bytes: int = DEFAULT_MAX_TASK_BYTES
    max_job_bytes: int = 512 * 1024**3
    max_json_depth: int = 32
    max_string_bytes: int = 1024 * 1024
    manifest_timeout_seconds: float = 60.0
    file_timeout_seconds: float = 30 * 60.0
    job_timeout_seconds: float = 24 * 60 * 60.0
    #: Files actually read+hashed per task when a declared tree manifest is
    #: trusted by stat identity alone (254-D); 0 disables the spot check.
    tree_content_spot_check_files: int = 8
    #: Longest sidecar row `_index_task_tree_manifests` will parse; a longer
    #: row is a finding, never a multi-gigabyte allocation.
    max_task_tree_manifest_line_bytes: int = 64 * 1024 * 1024
    #: Aggregate ceiling on the sidecar scan (254-D): past it admission fails
    #: fast instead of indexing millions of appended rows.
    max_task_tree_manifest_bytes: int = 4 * 1024**3

    @classmethod
    def from_settings(cls, settings: object) -> ImportLimits:
        """Defaults, with the operator's per-task byte limit when settings carry one."""
        return cls(
            max_task_bytes=getattr(
                settings, "dataset_max_task_bytes", DEFAULT_MAX_TASK_BYTES
            )
        )

    def for_curated_dataset(self, task_count: int) -> ImportLimits:
        """Reserve manifest capacity for the dataset whose bytes are being read."""
        return replace(
            self,
            max_manifest_bytes=max(
                self.max_manifest_bytes, task_count * _CURATED_MANIFEST_BYTES_PER_TASK
            ),
        )

    def __post_init__(self) -> None:
        if not 0 <= self.tree_content_spot_check_files <= 1024:
            raise ValueError("tree_content_spot_check_files must be within 0..1024")
        if self.max_task_tree_manifest_line_bytes < 1024:
            raise ValueError("max_task_tree_manifest_line_bytes must be at least 1024")
        if self.max_task_tree_manifest_bytes < self.max_task_tree_manifest_line_bytes:
            raise ValueError("max_task_tree_manifest_bytes must cover one full row")


@dataclass(frozen=True, slots=True)
class ImportDiagnostic:
    code: str
    record_kind: str
    record_identity: str
    detail: str


DatasetIdentity = tuple[str, str, str, str]


@dataclass(frozen=True, slots=True)
class ImportReport:
    status: Literal["accepted", "duplicate", "refused", "unsupported", "dry_run_valid"]
    manifest_digest: str
    format_version: str | None
    dataset_identity: DatasetIdentity | None
    task_total: int
    app_total: int
    diagnostics: tuple[ImportDiagnostic, ...]
    #: How many of `app_total` were registered privately rather than bound to
    #: a reviewed catalog component. Defaulted so M1, which never reaches the
    #: catalog, keeps reporting the same shape it always has -- a manifest it
    #: validates has zero private apps because it has made no such decision,
    #: not because none were found.
    private_app_total: int = 0


class _ClosedModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class SourceRevision(_ClosedModel):
    kind: Literal["git_commit", "release", "sha256", "opaque"]
    value: NonEmpty


class DatasetRecord(_ClosedModel):
    name: NonEmpty
    version: NonEmpty
    title: str | None = None
    description: str | None
    domain: str | None = None
    category: str | None = None
    source_revision: SourceRevision


class ConverterRecord(_ClosedModel):
    name: NonEmpty
    version: NonEmpty
    source_commit: Commit | None
    mapping_digest: Digest


class HarborRecord(_ClosedModel):
    version: NonEmpty
    source_commit: Commit | None


class ProvenanceRecord(_ClosedModel):
    upstream: NonEmpty
    license_expression: NonEmpty
    license_source: str | None
    source_digest: Digest | None
    source_published_at: datetime | None = None
    notices: list[str]

    @field_validator("source_published_at", mode="before")
    @classmethod
    def parse_source_published_at(cls, value: object) -> object:
        """Round-trip the canonical JSON timestamp through strict validation."""
        if isinstance(value, str):
            try:
                value = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError("invalid source publication timestamp") from exc
        if isinstance(value, datetime):
            if value.tzinfo is None:
                raise ValueError("source publication timestamp must include a timezone")
            return value.astimezone(UTC)
        return value

    @model_validator(mode="after")
    def valid_locations(self) -> Self:
        if not (
            self.upstream.startswith("https://") or self.upstream.startswith("urn:")
        ):
            raise ValueError("invalid upstream")
        if self.license_expression == "UNKNOWN":
            if self.license_source is not None:
                raise ValueError("unknown license cannot name a source")
        elif self.license_source is None or not (
            self.license_source.startswith("https://")
            or self.license_source.startswith("urn:")
        ):
            raise ValueError("license source required")
        return self


class AppTool(_ClosedModel):
    name: NonEmpty
    description: str | None
    is_destructive: bool


class AppCredential(_ClosedModel):
    env_var: NonEmpty
    description: str | None
    required: bool
    third_party_api: bool


class AppDefinition(_ClosedModel):
    name: NonEmpty
    description: str | None
    source_repo_url: NonEmpty
    source_commit: Commit
    license_expression: NonEmpty
    transport: Literal["stdio", "sse", "streamable-http"]
    command: str | None
    args: list[str]
    url: str | None
    image_ref: str | None
    install_lines: list[str]
    tools: list[AppTool]
    credentials: list[AppCredential]
    is_stateful: bool
    seed_data_digest: Digest | None
    state_dump_command: str | None
    state_dump_path: str | None

    @model_validator(mode="after")
    def valid_runtime(self) -> Self:
        if not self.source_repo_url.startswith("https://"):
            raise ValueError("source repository must be https")
        if self.transport == "stdio":
            if not self.command or self.url is not None:
                raise ValueError("invalid stdio endpoint")
        elif (
            self.command is not None
            or self.url is None
            or not re.match(
                r"^http://(?:localhost|127\.0\.0\.1)(?::[0-9]+)?(?:/|$)", self.url
            )
        ):
            raise ValueError("invalid local HTTP endpoint")
        if self.is_stateful and (
            not self.state_dump_command or not self.state_dump_path
        ):
            raise ValueError("stateful app requires dump contract")
        return self


class TaskResources(_ClosedModel):
    file_count: Annotated[int, Field(ge=0)]
    logical_bytes: Annotated[int, Field(ge=0)]
    max_file_bytes: Annotated[int, Field(ge=0)]


class AppComponent(_ClosedModel):
    path: NonEmpty
    digest: Digest
    layer_manifest_digest: Digest
    resources: TaskResources
    kind: Literal["catalog_app"]

    @model_validator(mode="after")
    def distinct_identities(self) -> Self:
        if self.digest == self.layer_manifest_digest:
            raise ValueError("component tree and layer identities must differ")
        return self


class AppRecord(_ClosedModel):
    identity: NonEmpty
    slug: NonEmpty
    version: NonEmpty
    component: AppComponent
    definition: AppDefinition


class ObjectRecord(_ClosedModel):
    digest: Digest
    size_bytes: Annotated[int, Field(ge=0)]
    content_type: str | None
    kind: Literal["blob", "layered_manifest", "archive", "evidence", "diagnostic"]


class ConversionRecord(_ClosedModel):
    status: Literal["converted"]
    source_record_digest: Digest | None


class ValidationRecord(_ClosedModel):
    status: Literal["passed"]
    validator: NonEmpty
    validator_version: NonEmpty
    evidence_digest: Digest


class TopologyRecord(_ClosedModel):
    step_count: Annotated[int, Field(gt=0)]
    verifier_environment_mode: Literal["separate", "shared"]
    environment_type: Literal["docker", "non_docker"]
    criterion_count: Annotated[int, Field(ge=0)]
    dimensions: list[str]


class TaskRecord(_ClosedModel):
    ordinal: Annotated[int, Field(ge=0)]
    source_task_id: NonEmpty
    harbor_name: NonEmpty
    bundle_path: NonEmpty
    bundle_digest: Digest
    bundle_manifest_digest: Digest
    resources: TaskResources
    conversion: ConversionRecord
    validation: ValidationRecord
    topology: TopologyRecord
    app_identities: list[str]


FailureCategory = Literal[
    "missing_instruction_or_criteria",
    "invalid_criterion_weights",
    "unsupported_grader_or_environment",
    "missing_image_or_verifier",
    "multistep_ambiguity",
    "identity_collision_or_unstable_digest",
    "missing_artifact_collection",
    "credential_or_network_dependency",
    "unknown_license_or_provenance",
    "converter_crash",
    "harbor_validation_failure",
    "result_schema_mismatch",
    "unsupported_source_shape",
]


class ConversionFailure(_ClosedModel):
    source_task_id: NonEmpty
    category: FailureCategory
    diagnostic_digest: Digest


class HarborDatasetManifestV1(_ClosedModel):
    apps: list[AppRecord]
    conversion_failures: list[ConversionFailure]
    converter: ConverterRecord
    dataset: DatasetRecord
    format_version: Literal["ge.harbor-dataset-manifest/v1"]
    harbor: HarborRecord
    objects: list[ObjectRecord]
    provenance: ProvenanceRecord
    tasks: list[TaskRecord]


@dataclass(frozen=True, slots=True)
class ValidatedTaskSnapshot:
    record: TaskRecord
    snapshot: Path


@dataclass(frozen=True, slots=True)
class ValidatedSparseTask:
    """Semantic results from one authenticated task layer."""

    record: TaskRecord
    metadata: BundleMetadata
    taxonomy_digest: str | None


@dataclass(frozen=True, slots=True)
class ValidatedComponentSnapshot:
    record: AppRecord
    snapshot: Path


@dataclass(frozen=True, slots=True)
class ValidatedObjectSnapshot:
    record: ObjectRecord
    snapshot: Path


@dataclass(frozen=True, slots=True)
class ValidatedDatasetImport:
    """A verified manifest with full snapshots or sparse publication inputs."""

    manifest: HarborDatasetManifestV1
    manifest_bytes: bytes
    manifest_digest: str
    tasks: tuple[ValidatedTaskSnapshot | ValidatedSparseTask, ...]
    components: tuple[ValidatedComponentSnapshot, ...]
    objects: tuple[ValidatedObjectSnapshot, ...]
    sparse: bool = False


class DatasetPublisher(Protocol):
    async def publish(self, validated: ValidatedDatasetImport) -> ImportReport: ...


@dataclass(frozen=True, slots=True)
class DatasetReusePlan:
    """A registered run's verified base and the store and publisher it uses."""

    predecessor: HarborDatasetManifestV1 | None
    storage: ObjectStorage
    publisher: DatasetPublisher
    taxonomy_required: bool = False


class RejectingDatasetPublisher:
    async def publish(self, validated: ValidatedDatasetImport) -> ImportReport:
        del validated
        raise AssertionError("dataset publisher is unreachable during dry run")


class _Refusal(Exception):
    """An import refusal; `reason`, when set, is what the operator needs to fix."""

    def __init__(
        self,
        code: str,
        *,
        status: str = "refused",
        kind: str = "manifest",
        reason: str | None = None,
    ):
        """`code` and `kind` are the diagnostic's; `status` the report's."""
        self.code = code
        self.status = status
        self.kind = kind
        self.reason = reason
        super().__init__(code)


@dataclass(slots=True)
class _JobCounters:
    entries: int = 0
    files: int = 0
    logical_bytes: int = 0


@dataclass(frozen=True, slots=True)
class _Snapshot[T: TaskPath]:
    """A disk snapshot or manifest view with its verified entries and resources."""

    path: T
    entries: tuple[LayerEntry, ...]
    resources: TaskResources


class LocalManifestReader:
    def open_root(self, root: Path | str) -> int:
        raw = os.fspath(root)
        if _URI_RE.match(raw):
            raise _Refusal("path_forbidden")
        flags = os.O_RDONLY | os.O_CLOEXEC | os.O_DIRECTORY | os.O_NOFOLLOW
        try:
            return os.open(raw, flags)
        except OSError as exc:
            raise _Refusal("path_forbidden") from exc

    def read_manifest(
        self, root_fd: int, manifest: PurePosixPath, limits: ImportLimits
    ) -> bytes:
        parts = _relative_parts(manifest.as_posix(), limits)
        close_parent = len(parts) > 1
        parent_fd = (
            self._open_directory(root_fd, parts[:-1]) if close_parent else root_fd
        )
        try:
            return self._read_regular(parent_fd, parts[-1], limits)
        finally:
            if close_parent:
                os.close(parent_fd)

    def read_object(
        self, root_fd: int, record: ObjectRecord, limits: ImportLimits
    ) -> None:
        hexdigest = record.digest.removeprefix("sha256:")
        parts = ("objects", "sha256", hexdigest[:2], hexdigest[2:4], hexdigest)
        parent_fd: int | None = None
        try:
            parent_fd = self._open_directory(root_fd, parts[:-1])
            actual_digest, size = self._hash_regular(
                parent_fd,
                parts[-1],
                limits.max_file_bytes,
                limits.file_timeout_seconds,
            )
        except _Refusal as exc:
            raise _Refusal("manifest_schema_invalid") from exc
        finally:
            if parent_fd is not None:
                os.close(parent_fd)
        if actual_digest != record.digest or size != record.size_bytes:
            raise _Refusal("manifest_schema_invalid")

    def snapshot_object(
        self,
        root_fd: int,
        record: ObjectRecord,
        object_root: Path,
        limits: ImportLimits,
        job: _JobCounters,
    ) -> Path:
        hexdigest = record.digest.removeprefix("sha256:")
        parts = ("objects", "sha256", hexdigest[:2], hexdigest[2:4], hexdigest)
        parent_fd = self._open_directory(root_fd, parts[:-1])
        target = object_root / hexdigest
        try:
            path_stat = os.stat(parts[-1], dir_fd=parent_fd, follow_symlinks=False)
            entry = self._copy_file(
                parent_fd,
                parts[-1],
                target,
                f"objects/{hexdigest}",
                path_stat,
                _JobCounters(),
                job,
                limits,
            )
        finally:
            os.close(parent_fd)
        if entry.digest != record.digest or entry.size != record.size_bytes:
            raise _Refusal("member_replaced")
        return target

    def snapshot_tree(
        self,
        root_fd: int,
        relative: str,
        snapshot_root: Path,
        limits: ImportLimits,
        job: _JobCounters,
    ) -> _Snapshot[Path]:
        parts = _relative_parts(relative, limits)
        close_parent = len(parts) > 1
        parent_fd = (
            self._open_directory(root_fd, parts[:-1]) if close_parent else root_fd
        )
        flags = os.O_RDONLY | os.O_CLOEXEC | os.O_DIRECTORY | os.O_NOFOLLOW
        source_fd: int | None = None
        try:
            before_path = os.stat(parts[-1], dir_fd=parent_fd, follow_symlinks=False)
            source_fd = os.open(parts[-1], flags, dir_fd=parent_fd)
            before = os.fstat(source_fd)
            if not stat.S_ISDIR(before.st_mode) or not _same_stat(before, before_path):
                raise _Refusal("path_forbidden")
        except (OSError, _Refusal) as exc:
            if source_fd is not None:
                os.close(source_fd)
            if close_parent:
                os.close(parent_fd)
            if isinstance(exc, _Refusal):
                raise
            raise _Refusal("path_forbidden") from exc
        assert source_fd is not None
        target = snapshot_root
        entries: list[LayerEntry] = []
        task = _JobCounters()
        try:
            for index, part in enumerate(parts):
                target /= part
                target.mkdir(mode=0o700, exist_ok=index < len(parts) - 1)
                target.chmod(0o700)
            self._copy_directory(source_fd, target, "", entries, task, job, limits)
            after = os.fstat(source_fd)
            after_path = os.stat(parts[-1], dir_fd=parent_fd, follow_symlinks=False)
            if not _same_stat(before, after) or not _same_stat(before, after_path):
                raise _Refusal("member_replaced")
        finally:
            os.close(source_fd)
            if close_parent:
                os.close(parent_fd)
        resources = TaskResources(
            file_count=task.files,
            logical_bytes=task.logical_bytes,
            max_file_bytes=max(
                (entry.size or 0 for entry in entries if not entry.directory),
                default=0,
            ),
        )
        return _Snapshot(target, tuple(entries), resources)

    def _open_directory(self, root_fd: int, parts: tuple[str, ...]) -> int:
        current = os.dup(root_fd)
        flags = os.O_RDONLY | os.O_CLOEXEC | os.O_DIRECTORY | os.O_NOFOLLOW
        try:
            for part in parts:
                next_fd = os.open(part, flags, dir_fd=current)
                os.close(current)
                current = next_fd
        except OSError as exc:
            os.close(current)
            raise _Refusal("path_forbidden") from exc
        return current

    def _read_regular(self, parent_fd: int, name: str, limits: ImportLimits) -> bytes:
        flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
        started = time.monotonic()
        try:
            before_path = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            fd = os.open(name, flags, dir_fd=parent_fd)
        except OSError as exc:
            raise _Refusal("path_forbidden") from exc
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or not _same_stat(before, before_path):
                raise _Refusal("path_forbidden")
            chunks: list[bytes] = []
            remaining = limits.max_manifest_bytes + 1
            while remaining:
                if time.monotonic() - started > limits.manifest_timeout_seconds:
                    raise _Refusal("resource_limit")
                chunk = os.read(fd, min(_CHUNK, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            data = b"".join(chunks)
            after = os.fstat(fd)
            after_path = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if not _same_stat(before, after) or not _same_stat(before, after_path):
                raise _Refusal("member_replaced")
            if len(data) > limits.max_manifest_bytes:
                raise _Refusal("resource_limit")
            return data
        finally:
            os.close(fd)

    def _hash_regular(
        self,
        parent_fd: int,
        name: str,
        max_bytes: int,
        timeout_seconds: float,
    ) -> tuple[str, int]:
        flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
        started = time.monotonic()
        try:
            before_path = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            fd = os.open(name, flags, dir_fd=parent_fd)
        except OSError as exc:
            raise _Refusal("path_forbidden") from exc
        hasher = hashlib.sha256()
        size = 0
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or not _same_stat(before, before_path):
                raise _Refusal("path_forbidden")
            while True:
                if time.monotonic() - started > timeout_seconds:
                    raise _Refusal("resource_limit")
                chunk = os.read(fd, min(_CHUNK, max_bytes + 1 - size))
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise _Refusal("resource_limit")
                hasher.update(chunk)
            after = os.fstat(fd)
            after_path = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if not _same_stat(before, after) or not _same_stat(before, after_path):
                raise _Refusal("member_replaced")
        finally:
            os.close(fd)
        return f"sha256:{hasher.hexdigest()}", size

    def _copy_directory(
        self,
        source_fd: int,
        target: Path,
        prefix: str,
        entries: list[LayerEntry],
        task: _JobCounters,
        job: _JobCounters,
        limits: ImportLimits,
    ) -> None:
        names: list[str] = []
        with os.scandir(source_fd) as scanner:
            for item in scanner:
                task.entries += 1
                job.entries += 1
                if (
                    task.entries > limits.max_entries_per_task
                    or job.entries > limits.max_entries_per_job
                ):
                    raise _Refusal("resource_limit")
                names.append(item.name)
        for name in sorted(names):
            relative = f"{prefix}/{name}" if prefix else name
            _relative_parts(relative, limits)
            try:
                path_stat = os.stat(name, dir_fd=source_fd, follow_symlinks=False)
            except OSError as exc:
                raise _Refusal("member_replaced") from exc
            if stat.S_ISDIR(path_stat.st_mode):
                child_fd = self._open_directory(source_fd, (name,))
                child_target = target / name
                child_target.mkdir(mode=0o700)
                child_target.chmod(0o700)
                entries.append(LayerEntry(path=relative, directory=True))
                try:
                    self._copy_directory(
                        child_fd,
                        child_target,
                        relative,
                        entries,
                        task,
                        job,
                        limits,
                    )
                    after = os.fstat(child_fd)
                    after_path = os.stat(name, dir_fd=source_fd, follow_symlinks=False)
                    if not _same_stat(path_stat, after) or not _same_stat(
                        path_stat, after_path
                    ):
                        raise _Refusal("member_replaced")
                finally:
                    os.close(child_fd)
            elif stat.S_ISREG(path_stat.st_mode):
                entries.append(
                    self._copy_file(
                        source_fd,
                        name,
                        target / name,
                        relative,
                        path_stat,
                        task,
                        job,
                        limits,
                    )
                )
            else:
                raise _Refusal("path_forbidden")

    def _copy_file(
        self,
        parent_fd: int,
        name: str,
        target: Path,
        relative: str,
        path_stat: os.stat_result,
        task: _JobCounters,
        job: _JobCounters,
        limits: ImportLimits,
    ) -> LayerEntry:
        task.files += 1
        job.files += 1
        if (
            task.files > limits.max_files_per_task
            or job.files > limits.max_files_per_job
        ):
            raise _Refusal("resource_limit")
        if path_stat.st_size > limits.max_file_bytes:
            raise _Refusal("resource_limit")
        flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
        try:
            source = os.open(name, flags, dir_fd=parent_fd)
        except OSError as exc:
            raise _Refusal("path_forbidden") from exc
        try:
            destination = os.open(
                target,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC,
                0o600,
            )
        except OSError as exc:
            os.close(source)
            raise _Refusal("path_forbidden") from exc
        started = time.monotonic()
        hasher = hashlib.sha256()
        copied = 0
        try:
            before = os.fstat(source)
            if not stat.S_ISREG(before.st_mode) or not _same_stat(before, path_stat):
                raise _Refusal("member_replaced")
            while True:
                if time.monotonic() - started > limits.file_timeout_seconds:
                    raise _Refusal("resource_limit")
                chunk = os.read(source, _CHUNK)
                if not chunk:
                    break
                copied += len(chunk)
                if copied > limits.max_file_bytes:
                    raise _Refusal("resource_limit")
                hasher.update(chunk)
                _write_all(destination, chunk)
            after = os.fstat(source)
            after_path = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if (
                copied != before.st_size
                or not _same_stat(before, after)
                or not _same_stat(before, after_path)
            ):
                raise _Refusal("member_replaced")
            task.logical_bytes += copied
            job.logical_bytes += copied
            if (
                task.logical_bytes > limits.max_task_bytes
                or job.logical_bytes > limits.max_job_bytes
            ):
                raise _Refusal("resource_limit")
            mode = 0o755 if stat.S_IMODE(before.st_mode) & 0o111 else 0o644
            os.fchmod(destination, mode)
            if os.fstat(destination).st_nlink != 1:
                raise _Refusal("member_replaced")
        finally:
            os.close(source)
            os.close(destination)
        file_done()
        return LayerEntry(
            path=relative,
            digest=f"sha256:{hasher.hexdigest()}",
            size=copied,
            mode=mode,
        )


def tree_file_total(manifest: HarborDatasetManifestV1) -> int:
    """Files in every task and component tree, as their `resources` count them."""
    return sum(task.resources.file_count for task in manifest.tasks) + sum(
        app.component.resources.file_count for app in manifest.apps
    )


def _create_snapshot_root(parent: Path | None) -> Path:
    root = Path(tempfile.mkdtemp(prefix="ge-harbor-import-", dir=parent))
    try:
        root.chmod(0o700)
    except BaseException:
        shutil.rmtree(root, ignore_errors=True)
        raise
    return root


def _record(created: list[Path], root: Path) -> Path:
    created.append(root)
    return root


async def _offload[T](operation: Callable[[], T]) -> T:
    task = asyncio.create_task(asyncio.to_thread(operation))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if not task.done():
            with contextlib.suppress(BaseException):
                await asyncio.shield(task)
        raise


class HarborDatasetImporter:
    def __init__(
        self,
        *,
        principal: Principal,
        reader: LocalManifestReader,
        publisher: DatasetPublisher,
        limits: ImportLimits,
        secret_canaries: tuple[str, ...] = (),
        snapshot_parent: Path | None = None,
        prepare_reuse: Callable[
            [HarborDatasetManifestV1, str], Awaitable[DatasetReusePlan]
        ]
        | None = None,
    ) -> None:
        """Configure validation and an optional resolver for registered reuse."""
        self._principal = principal
        self._reader = reader
        self._publisher = publisher
        self._limits = limits
        self._secret_canaries = tuple(value for value in secret_canaries if value)
        self._snapshot_parent = snapshot_parent
        self._prepare_reuse = prepare_reuse

    async def import_harbor_dataset(
        self,
        manifest_location: ManifestLocation,
        expected_digest: str,
        *,
        dry_run: bool = False,
    ) -> ImportReport:
        if not self._principal.is_admin:
            raise PermissionError("dataset import requires an admin principal")
        digest = ""
        format_version: str | None = None
        identity: DatasetIdentity | None = None
        task_total = 0
        app_total = 0
        root_fd: int | None = None
        snapshot_root: Path | None = None
        # Filled by the worker thread, so a cancel during mkdtemp still leaves a path.
        created: list[Path] = []
        budget = asyncio.timeout(self._limits.job_timeout_seconds)
        publishing = False
        try:
            async with budget:
                root_fd = await _offload(
                    lambda: self._reader.open_root(manifest_location.root)
                )
                raw = await _offload(
                    lambda: self._reader.read_manifest(
                        root_fd, manifest_location.manifest, self._limits
                    )
                )
                digest = f"sha256:{hashlib.sha256(raw).hexdigest()}"
                if digest != expected_digest:
                    raise _Refusal("manifest_digest_mismatch")
                document = _decode_canonical(raw, self._limits)
                _credential_guard(document, self._secret_canaries)
                raw_version = document.get("format_version")
                format_version = raw_version if isinstance(raw_version, str) else None
                if format_version != "ge.harbor-dataset-manifest/v1":
                    raise _Refusal("unsupported_manifest_version", status="unsupported")
                try:
                    manifest = HarborDatasetManifestV1.model_validate(document)
                except ValidationError as exc:
                    raise _Refusal("manifest_schema_invalid") from exc
                task_total = len(manifest.tasks)
                app_total = len(manifest.apps)
                identity = (
                    manifest.dataset.name,
                    manifest.dataset.version,
                    manifest.dataset.source_revision.kind,
                    manifest.dataset.source_revision.value,
                )
                _validate_manifest(manifest, self._limits)
                name = f"{manifest.dataset.name}@{manifest.dataset.version}"
                publisher = self._publisher
                if not dry_run and self._prepare_reuse is not None:
                    publishing = True
                    reuse = await self._prepare_reuse(manifest, digest)
                    publisher = reuse.publisher
                    if reuse.predecessor is not None:
                        snapshot_root = await _offload(
                            lambda: _record(
                                created, _create_snapshot_root(self._snapshot_parent)
                            )
                        )
                        return await self._publish_sparse(
                            root_fd, snapshot_root, manifest, raw, digest, reuse
                        )
                    publishing = False
                start_pass("import_object_check", name, files=len(manifest.objects))
                for record in manifest.objects:
                    await _offload(
                        partial(self._reader.read_object, root_fd, record, self._limits)
                    )
                    file_done()
                start_pass("import_snapshot", name, files=tree_file_total(manifest))
                snapshot_root = await _offload(
                    lambda: _record(
                        created, _create_snapshot_root(self._snapshot_parent)
                    )
                )
                job = _JobCounters()
                validated_tasks: list[ValidatedTaskSnapshot] = []
                validated_components: list[ValidatedComponentSnapshot] = []
                validated_objects: list[ValidatedObjectSnapshot] = []
                covered_digests: set[str] = set()
                objects = {item.digest: item for item in manifest.objects}
                for task in manifest.tasks:
                    snapshot = await _offload(
                        partial(
                            self._reader.snapshot_tree,
                            root_fd,
                            task.bundle_path,
                            snapshot_root,
                            self._limits,
                            job,
                        )
                    )
                    await _offload(
                        partial(_validate_task_snapshot, task, snapshot, objects)
                    )
                    validated_tasks.append(
                        ValidatedTaskSnapshot(record=task, snapshot=snapshot.path)
                    )
                    covered_digests.add(task.bundle_manifest_digest)
                    covered_digests.update(
                        entry.digest
                        for entry in snapshot.entries
                        if entry.digest is not None
                    )
                for app in manifest.apps:
                    snapshot = await _offload(
                        partial(
                            self._reader.snapshot_tree,
                            root_fd,
                            app.component.path,
                            snapshot_root,
                            self._limits,
                            job,
                        )
                    )
                    await _offload(
                        partial(_validate_component_snapshot, app, snapshot, objects)
                    )
                    validated_components.append(
                        ValidatedComponentSnapshot(record=app, snapshot=snapshot.path)
                    )
                    covered_digests.add(app.component.layer_manifest_digest)
                    covered_digests.update(
                        entry.digest
                        for entry in snapshot.entries
                        if entry.digest is not None
                    )
                end_pass()
                if dry_run:
                    return ImportReport(
                        "dry_run_valid",
                        digest,
                        format_version,
                        identity,
                        task_total,
                        app_total,
                        (),
                    )
                object_root = await _offload(
                    lambda: Path(tempfile.mkdtemp(prefix="objects-", dir=snapshot_root))
                )
                loose = sum(
                    item.digest not in covered_digests for item in manifest.objects
                )
                start_pass("import_object_copy", name, files=loose)
                for record in manifest.objects:
                    if record.digest not in covered_digests:
                        object_snapshot = await _offload(
                            partial(
                                self._reader.snapshot_object,
                                root_fd,
                                record,
                                object_root,
                                self._limits,
                                job,
                            )
                        )
                        validated_objects.append(
                            ValidatedObjectSnapshot(
                                record=record, snapshot=object_snapshot
                            )
                        )
                end_pass()
                publishing = True
                return await publisher.publish(
                    ValidatedDatasetImport(
                        manifest=manifest,
                        manifest_bytes=raw,
                        manifest_digest=digest,
                        tasks=tuple(validated_tasks),
                        components=tuple(validated_components),
                        objects=tuple(validated_objects),
                    )
                )
        except _Refusal as exc:
            status: Any = exc.status
            detail = f"dataset import refused: {exc.code}"
            diagnostic = ImportDiagnostic(
                exc.code,
                exc.kind,
                exc.kind,
                f"{detail}: {exc.reason}" if exc.reason else detail,
            )
            return ImportReport(
                status,
                digest,
                format_version,
                identity,
                task_total,
                app_total,
                (diagnostic,),
            )
        except (OSError, UnicodeError, ValueError, tomllib.TOMLDecodeError) as exc:
            # A storage or network OSError from inside publish is a retry, as `upload`
            # documents; only the job budget and a full disk stay limit refusals.
            if (
                publishing
                and isinstance(exc, OSError)
                and not budget.expired()
                and exc.errno not in (errno.ENOSPC, errno.EDQUOT)
            ):
                raise
            code = "manifest_schema_invalid"
            record_kind = "manifest"
            detail = f"dataset import refused: {code}"
            if isinstance(exc, TimeoutError):
                code = "resource_limit"
                detail = f"dataset import refused: {code}"
            elif isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT):
                # The snapshot copy ran out of room, which says nothing about the
                # manifest: report it as the storage limit it is, with the errno
                # name (never a path or value the manifest carried). Seen as a
                # bare manifest_schema_invalid on apex-agents-v1.1 (2026-09-10).
                code = "resource_limit"
                record_kind = "storage"
                detail = (
                    "dataset import refused: resource_limit "
                    f"(snapshot storage: {errno.errorcode.get(exc.errno, exc.errno)})"
                )
            diagnostic = ImportDiagnostic(
                code,
                record_kind,
                "manifest",
                detail,
            )
            return ImportReport(
                "refused",
                digest,
                format_version,
                identity,
                task_total,
                app_total,
                (diagnostic,),
            )
        finally:
            end_pass("stopped")  # a pass still running here did not finish
            try:
                if root_fd is not None:
                    await _offload(lambda: os.close(root_fd))
            finally:
                if snapshot_root is None and created:
                    snapshot_root = created[0]
                if snapshot_root is not None:
                    await _offload(lambda: shutil.rmtree(snapshot_root))

    async def _publish_sparse(
        self,
        root_fd: int,
        root: Path,
        manifest: HarborDatasetManifestV1,
        raw: bytes,
        digest: str,
        reuse: DatasetReusePlan,
    ) -> ImportReport:
        """Validate authenticated task layers and stage each new digest once."""
        assert reuse.predecessor is not None
        objects = {obj.digest: obj for obj in manifest.objects}
        base = {
            obj.digest: (obj.size_bytes, obj.kind) for obj in reuse.predecessor.objects
        }
        matching = {
            obj.digest
            for obj in manifest.objects
            if base.get(obj.digest) == (obj.size_bytes, obj.kind)
        }
        limits = self._limits
        staging_limits = replace(
            limits,
            max_task_bytes=limits.max_file_bytes,
            max_job_bytes=limits.max_file_bytes,
        )
        staged: dict[str, ValidatedObjectSnapshot] = {}
        # Evidence and diagnostics are bound directly by the authenticated header.
        carried = matching & {
            *(task.validation.evidence_digest for task in manifest.tasks),
            *(failure.diagnostic_digest for failure in manifest.conversion_failures),
        }

        async def stage(record: ObjectRecord) -> Path:
            """Open and authenticate one new-to-base object from the envelope."""
            item = staged.get(record.digest)
            if item is None:
                snapshot = await _offload(
                    partial(
                        self._reader.snapshot_object,
                        root_fd,
                        record,
                        root,
                        staging_limits,
                        _JobCounters(),
                    )
                )
                item = staged[record.digest] = ValidatedObjectSnapshot(record, snapshot)
            return item.snapshot

        covered: set[str] = set()
        tasks: list[ValidatedSparseTask] = []
        entries_in_job = 0
        name = f"{manifest.dataset.name}@{manifest.dataset.version}"
        start_pass("import_snapshot", name, files=len(manifest.objects))
        try:
            for task in manifest.tasks:
                layer = objects[task.bundle_manifest_digest]
                if layer.size_bytes > min(
                    MAX_LAYER_MANIFEST_BYTES, limits.max_file_bytes
                ):
                    raise _Refusal("resource_limit")
                if layer.digest in matching:
                    layer_raw = await read_layer_manifest(
                        reuse.storage, layer.digest, max_bytes=layer.size_bytes
                    )
                    if len(layer_raw) != layer.size_bytes:
                        raise CorruptObject(
                            "carried layer size differs from its inventory"
                        )
                    carried.add(layer.digest)
                else:
                    layer_path = await stage(layer)
                    layer_raw = await _offload(layer_path.read_bytes)
                entries, resources = await _offload(
                    partial(_decode_sparse_layer, task, layer_raw, limits)
                )
                entries_in_job += len(entries)
                if entries_in_job > limits.max_entries_per_job:
                    raise _Refusal("resource_limit")
                sources: dict[str, tuple[ObjectStorage | Path, LayerEntry]] = {}
                covered.add(layer.digest)
                for entry in entries:
                    if entry.directory:
                        continue
                    record = objects.get(entry.digest or "")
                    if (
                        record is None
                        or record.kind != "blob"
                        or record.size_bytes != entry.size
                    ):
                        raise _Refusal("task_digest_mismatch", kind="task")
                    covered.add(record.digest)
                    if record.digest in matching:
                        sources[entry.path] = (reuse.storage, entry)
                        carried.add(record.digest)
                    else:
                        sources[entry.path] = (await stage(record), entry)
                tree = ManifestTree(
                    entries,
                    LazyFiles(
                        sources,
                        max_read=limits.max_file_bytes,
                        budget=0,
                        verify_on_close=True,
                    ),
                )
                tasks.append(
                    await _offload(
                        partial(
                            _validate_sparse_view,
                            task,
                            _Snapshot(tree.root, entries, resources),
                            objects,
                            manifest.dataset,
                            reuse.taxonomy_required,
                        )
                    )
                )
            _check_sparse_loose_objects(manifest, covered, limits)
            for record in manifest.objects:
                if record.digest in carried:
                    file_done()
                else:
                    await stage(record)
        except (CorruptObject, FileNotFoundError, StoredTreeCorrupt, TooLarge) as exc:
            raise _Refusal("publication_conflict", kind="storage") from exc
        end_pass()
        return await reuse.publisher.publish(
            ValidatedDatasetImport(
                manifest,
                raw,
                digest,
                tuple(tasks),
                (),
                tuple(staged.values()),
                sparse=True,
            )
        )


def taxonomy_evidence_expectation(
    task: TaskRecord, root: TaskPath, dataset: DatasetRecord
) -> str:
    """Derive the evidence digest used by publication for a validated task."""
    topology = task.topology
    runtime_shape = [
        ("environment_type", topology.environment_type),
        ("verifier_environment_mode", topology.verifier_environment_mode),
        ("step_count", str(topology.step_count)),
    ]
    if topology.dimensions:
        runtime_shape.append(("dimensions", ",".join(topology.dimensions)))
    evidence = taxonomy_evidence_from_bundle(
        root,
        task_id=task.source_task_id,
        benchmark_id=dataset.name,
        title=task.harbor_name,
        summary=dataset.description or "",
        source_labels=(
            ("dataset_name", dataset.name),
            ("dataset_version", dataset.version),
        ),
        declared_tools=task.app_identities,
        runtime_shape=runtime_shape,
    )
    return taxonomy_evidence_digest(evidence)


def _validate_sparse_view(
    task: TaskRecord,
    snapshot: _Snapshot[ManifestPath],
    objects: Mapping[str, ObjectRecord],
    dataset: DatasetRecord,
    taxonomy_required: bool,
) -> ValidatedSparseTask:
    """Consume one view and retain only the semantic results for publication."""
    metadata = _validate_task_snapshot(task, snapshot, objects, dataset)
    taxonomy = None
    if taxonomy_required:
        try:
            taxonomy = taxonomy_evidence_expectation(task, snapshot.path, dataset)
        except TaxonomyEvidenceError as exc:
            raise _Refusal("taxonomy_report_invalid", kind="task") from exc
    return ValidatedSparseTask(task, metadata, taxonomy)


def _decode_sparse_layer(
    task: TaskRecord, raw: bytes, limits: ImportLimits
) -> tuple[tuple[LayerEntry, ...], TaskResources]:
    """Apply the full scanner's shape and resource checks to a verified layer."""
    entries = decode_layer_manifest(raw)
    directories = {entry.path for entry in entries if entry.directory}
    if len(entries) > limits.max_entries_per_task:
        raise _Refusal("resource_limit")
    for entry in entries:
        _relative_parts(entry.path, limits)
        parent = entry.path.rpartition("/")[0]
        if entry.link is not None or (parent and parent not in directories):
            raise _Refusal("path_forbidden", kind="task")
    resources = TaskResources(**tree_resources(entries))
    if resources != task.resources:
        raise _Refusal("resource_summary_mismatch", kind="task")
    return entries, resources


def _check_sparse_loose_objects(
    manifest: HarborDatasetManifestV1, covered: set[str], limits: ImportLimits
) -> None:
    """Charge loose objects to the same limits as the full importer."""
    loose = [record for record in manifest.objects if record.digest not in covered]
    if (
        any(
            record.size_bytes > min(limits.max_task_bytes, limits.max_file_bytes)
            for record in loose
        )
        or sum(task.resources.logical_bytes for task in manifest.tasks)
        + sum(record.size_bytes for record in loose)
        > limits.max_job_bytes
        or sum(task.resources.file_count for task in manifest.tasks) + len(loose)
        > limits.max_files_per_job
    ):
        raise _Refusal("resource_limit")


def _relative_parts(raw: str, limits: ImportLimits) -> tuple[str, ...]:
    if (
        not raw
        or raw.startswith("/")
        or raw.endswith("/")
        or "//" in raw
        or "\\" in raw
        or "\x00" in raw
    ):
        raise _Refusal("path_forbidden")
    parts = tuple(raw.split("/"))
    if any(part in {"", ".", ".."} for part in parts):
        raise _Refusal("path_forbidden")
    if (
        len(parts) > limits.max_path_depth
        or len(raw.encode("utf-8")) > limits.max_path_bytes
    ):
        raise _Refusal("resource_limit")
    return parts


def _decode_canonical(raw: bytes, limits: ImportLimits) -> dict[str, Any]:
    if (
        not raw.endswith(b"\n")
        or raw.endswith(b"\n\n")
        or raw.startswith(b"\xef\xbb\xbf")
    ):
        raise _Refusal("manifest_schema_invalid")

    def pairs(values: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in values:
            if key in result:
                raise _Refusal("manifest_schema_invalid")
            result[key] = value
        return result

    def number(_: str) -> Any:
        raise _Refusal("manifest_schema_invalid")

    try:
        decoded = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=pairs,
            parse_float=number,
            parse_constant=number,
        )
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError) as exc:
        raise _Refusal("manifest_schema_invalid") from exc
    if not isinstance(decoded, dict):
        raise _Refusal("manifest_schema_invalid")
    _enforce_json_limits(decoded, limits)
    try:
        canonical = rfc8785.dumps(decoded) + b"\n"
    except (TypeError, ValueError, OverflowError) as exc:
        raise _Refusal("manifest_schema_invalid") from exc
    if canonical != raw:
        raise _Refusal("manifest_schema_invalid")
    return decoded


def verify_stored_manifest(
    raw: bytes, expected_digest: str, limits: ImportLimits
) -> HarborDatasetManifestV1:
    """Verify a bounded canonical V1 manifest already recorded by a publication."""
    if len(raw) > limits.max_manifest_bytes or digest_bytes(raw) != expected_digest:
        raise ValueError("stored dataset manifest bytes do not match the receipt")
    try:
        document = _decode_canonical(raw, limits)
        _credential_guard(document, ())
        manifest = HarborDatasetManifestV1.model_validate(document)
        _validate_manifest(manifest, limits, enforce_task_byte_limit=False)
    except (_Refusal, ValidationError) as exc:
        raise ValueError("stored dataset manifest is invalid") from exc
    return manifest


def _enforce_json_limits(document: dict[str, Any], limits: ImportLimits) -> None:
    stack: list[tuple[Any, int]] = [(document, 1)]
    while stack:
        value, depth = stack.pop()
        if depth > limits.max_json_depth:
            raise _Refusal("resource_limit")
        if isinstance(value, str):
            if len(value.encode("utf-8")) > limits.max_string_bytes:
                raise _Refusal("resource_limit")
        elif isinstance(value, Mapping):
            for key, child in value.items():
                stack.append((key, depth + 1))
                stack.append((child, depth + 1))
        elif isinstance(value, list):
            stack.extend((child, depth + 1) for child in value)


def _credential_guard(document: dict[str, Any], canaries: tuple[str, ...]) -> None:
    stack: list[Any] = [document]
    while stack:
        value = stack.pop()
        if isinstance(value, str):
            if _PRIVATE_KEY_RE.search(value) or any(
                canary in value for canary in canaries
            ):
                raise _Refusal("credential_value_forbidden")
        elif isinstance(value, Mapping):
            stack.extend(value.keys())
            stack.extend(value.values())
        elif isinstance(value, list):
            stack.extend(value)
    apps = document.get("apps")
    if not isinstance(apps, list):
        return
    for app in apps:
        if not isinstance(app, Mapping):
            continue
        definition = app.get("definition")
        if not isinstance(definition, Mapping):
            continue
        credentials = definition.get("credentials")
        if not isinstance(credentials, list):
            continue
        for credential in credentials:
            if isinstance(credential, Mapping) and (
                set(credential) - _ALLOWED_CREDENTIAL_FIELDS
            ):
                raise _Refusal("credential_value_forbidden")


def _validate_manifest(
    manifest: HarborDatasetManifestV1,
    limits: ImportLimits,
    *,
    enforce_task_byte_limit: bool = True,
) -> None:
    """Check V1 relations and apply the task-size policy to incoming content."""
    task_byte_limit = limits.max_task_bytes if enforce_task_byte_limit else None
    if (limits.max_tasks is not None and len(manifest.tasks) > limits.max_tasks) or len(
        manifest.apps
    ) > limits.max_app_definitions:
        raise _Refusal("resource_limit")
    if "/" not in manifest.dataset.name or manifest.dataset.name.startswith("/"):
        raise _Refusal("manifest_schema_invalid")
    if manifest.provenance.notices != sorted(set(manifest.provenance.notices)):
        raise _Refusal("manifest_schema_invalid")
    object_digests = [item.digest for item in manifest.objects]
    if object_digests != sorted(set(object_digests)):
        raise _Refusal("manifest_schema_invalid")
    objects = {item.digest: item for item in manifest.objects}
    app_ids = [app.identity for app in manifest.apps]
    if app_ids != sorted(set(app_ids)):
        raise _Refusal("manifest_schema_invalid")
    app_set = set(app_ids)
    source_ids: set[str] = set()
    names: set[str] = set()
    paths: set[str] = set()
    declared_files = 0
    declared_bytes = 0
    for index, task in enumerate(manifest.tasks):
        _relative_parts(task.bundle_path, limits)
        if (
            task.ordinal != index
            or task.source_task_id in source_ids
            or task.harbor_name in names
            or task.bundle_path in paths
            or "/" not in task.harbor_name
            or task.bundle_path.rsplit("/", 1)[-1]
            != task.harbor_name.rsplit("/", 1)[-1]
            or task.app_identities != sorted(set(task.app_identities))
            or not set(task.app_identities) <= app_set
            or task.topology.dimensions != sorted(set(task.topology.dimensions))
        ):
            raise _Refusal("manifest_schema_invalid")
        if len(task.app_identities) > limits.max_app_refs_per_task:
            raise _Refusal("resource_limit")
        layer = objects.get(task.bundle_manifest_digest)
        evidence = objects.get(task.validation.evidence_digest)
        if (
            layer is None
            or layer.kind != "layered_manifest"
            or evidence is None
            or evidence.kind != "evidence"
        ):
            raise _Refusal("manifest_schema_invalid")
        resources = task.resources
        if (
            resources.file_count > limits.max_files_per_task
            or (
                task_byte_limit is not None
                and resources.logical_bytes > task_byte_limit
            )
            or resources.max_file_bytes > limits.max_file_bytes
            or resources.max_file_bytes > resources.logical_bytes
        ):
            raise _Refusal("resource_limit")
        declared_files += resources.file_count
        declared_bytes += resources.logical_bytes
        source_ids.add(task.source_task_id)
        names.add(task.harbor_name)
        paths.add(task.bundle_path)
    if (
        declared_files > limits.max_files_per_job
        or declared_bytes > limits.max_job_bytes
    ):
        raise _Refusal("resource_limit")
    failure_ids = [failure.source_task_id for failure in manifest.conversion_failures]
    if failure_ids != sorted(set(failure_ids)) or source_ids.intersection(failure_ids):
        raise _Refusal("manifest_schema_invalid")
    if any(
        objects.get(failure.diagnostic_digest) is None
        or objects[failure.diagnostic_digest].kind != "diagnostic"
        for failure in manifest.conversion_failures
    ):
        raise _Refusal("manifest_schema_invalid")
    for app in manifest.apps:
        _relative_parts(app.component.path, limits)
        if app.component.path in paths:
            raise _Refusal("manifest_schema_invalid")
        paths.add(app.component.path)
        layer = objects.get(app.component.layer_manifest_digest)
        resources = app.component.resources
        if (
            not app.component.path.startswith("components/")
            or layer is None
            or layer.kind != "layered_manifest"
        ):
            raise _Refusal("manifest_schema_invalid")
        if (
            resources.file_count > limits.max_files_per_task
            or (
                task_byte_limit is not None
                and resources.logical_bytes > task_byte_limit
            )
            or resources.max_file_bytes > limits.max_file_bytes
            or resources.max_file_bytes > resources.logical_bytes
        ):
            raise _Refusal("resource_limit")
        declared_files += resources.file_count
        declared_bytes += resources.logical_bytes
        if not app.definition.install_lines:
            raise _Refusal("unsupported_app_definition", kind="app")
        tool_names = [tool.name for tool in app.definition.tools]
        credential_names = [item.env_var for item in app.definition.credentials]
        if tool_names != sorted(set(tool_names)) or credential_names != sorted(
            set(credential_names)
        ):
            raise _Refusal("manifest_schema_invalid")
    if (
        declared_files > limits.max_files_per_job
        or declared_bytes > limits.max_job_bytes
    ):
        raise _Refusal("resource_limit")
    ordered_paths = sorted(paths)
    if any(
        child.startswith(f"{parent}/")
        for parent, child in zip(ordered_paths, ordered_paths[1:], strict=False)
    ):
        raise _Refusal("manifest_schema_invalid")


def _validate_task_snapshot(
    task: TaskRecord,
    snapshot: _Snapshot[Path] | _Snapshot[ManifestPath],
    objects: Mapping[str, ObjectRecord],
    dataset: DatasetRecord | None = None,
) -> BundleMetadata:
    """Validate the task's metadata, portable layer, Harbor digest and topology."""
    try:
        if dataset is None:
            metadata = parse_bundle(snapshot.path)
        else:
            metadata = parse_bundle(
                snapshot.path, dataset=dataset.model_dump(), dataset_id=dataset.name
            )
    except TaskComposeRefused as exc:
        reason = f"{task.harbor_name}: {exc}"
        raise _Refusal("task_compose_refused", kind="task", reason=reason) from exc
    except BundleError as exc:
        raise _Refusal("task_digest_mismatch", kind="task") from exc
    # snapshot.entries already named every file's digest during the copy;
    # re-opening those same files to hash them again would be a second read.
    actual_bundle = (
        harbor_content_digest(snapshot.path)
        if isinstance(snapshot.path, ManifestPath)
        else harbor_content_digest_from_entries(snapshot.path, snapshot.entries)
    )
    layer_bytes = encode_layer_manifest(snapshot.entries)
    actual_layer = digest_bytes(layer_bytes)
    layer_object = objects.get(task.bundle_manifest_digest)
    if (
        metadata.qualified_name != task.harbor_name
        or actual_bundle != task.bundle_digest
        or actual_layer != task.bundle_manifest_digest
        or layer_object is None
        or layer_object.size_bytes != len(layer_bytes)
    ):
        raise _Refusal("task_digest_mismatch", kind="task")
    if isinstance(snapshot.path, Path):
        for entry in snapshot.entries:
            if entry.directory:
                continue
            obj = objects.get(entry.digest or "")
            if obj is None or obj.kind != "blob" or obj.size_bytes != entry.size:
                raise _Refusal("task_digest_mismatch", kind="task")
        if snapshot.resources != task.resources:
            raise _Refusal("resource_summary_mismatch", kind="task")
    if _topology(snapshot.path) != task.topology:
        raise _Refusal("task_digest_mismatch", kind="task")
    return metadata


def _validate_component_snapshot(
    app: AppRecord,
    snapshot: _Snapshot[Path],
    objects: Mapping[str, ObjectRecord],
) -> None:
    layer_bytes = encode_layer_manifest(snapshot.entries)
    layer_digest = digest_bytes(layer_bytes)
    layer_object = objects.get(app.component.layer_manifest_digest)
    if (
        directory_digest(snapshot.path) != app.component.digest
        or layer_digest != app.component.layer_manifest_digest
        or layer_object is None
        or layer_object.size_bytes != len(layer_bytes)
    ):
        raise _Refusal("component_digest_mismatch", kind="app")
    for entry in snapshot.entries:
        if entry.directory:
            continue
        obj = objects.get(entry.digest or "")
        if obj is None or obj.kind != "blob" or obj.size_bytes != entry.size:
            raise _Refusal("component_digest_mismatch", kind="app")
    if snapshot.resources != app.component.resources:
        raise _Refusal("resource_summary_mismatch", kind="app")


def verifier_environment_mode(
    task_document: Mapping[str, Any],
) -> Literal["separate", "shared"]:
    verifier_value = task_document.get("verifier")
    verifier: Mapping[str, Any] = (
        verifier_value if isinstance(verifier_value, dict) else {}
    )
    raw_mode = verifier.get("environment_mode")
    if raw_mode == "separate":
        return "separate"
    if raw_mode == "shared":
        return "shared"
    return "separate" if isinstance(verifier.get("environment"), dict) else "shared"


def _topology(root: TaskPath) -> TopologyRecord:
    raw = tomllib.loads((root / "task.toml").read_text(encoding="utf-8"))
    environment_value = raw.get("environment")
    metadata_value = raw.get("metadata")
    environment: dict[str, Any] = (
        environment_value if isinstance(environment_value, dict) else {}
    )
    metadata: dict[str, Any] = (
        metadata_value if isinstance(metadata_value, dict) else {}
    )
    mode = verifier_environment_mode(raw)
    steps = root / "steps"
    step_count = (
        sum(1 for item in steps.iterdir() if item.is_dir()) or 1
        if steps.is_dir()
        else 1
    )
    criterion_count = metadata.get(
        "criteria_count", metadata.get("apex_criteria_count", 0)
    )
    if not isinstance(criterion_count, int) or isinstance(criterion_count, bool):
        criterion_count = 0
    raw_dimensions = metadata.get("dimensions", [])
    dimensions = (
        [item for item in raw_dimensions if isinstance(item, str)]
        if isinstance(raw_dimensions, list)
        else []
    )
    if isinstance(raw_dimensions, list) and len(dimensions) != len(raw_dimensions):
        dimensions = []
    docker = (root / "environment/Dockerfile").is_file() or isinstance(
        environment.get("docker_image"), str
    )
    return TopologyRecord(
        step_count=step_count,
        verifier_environment_mode=mode,
        environment_type="docker" if docker else "non_docker",
        criterion_count=criterion_count,
        dimensions=dimensions,
    )


def _same_stat(left: os.stat_result, right: os.stat_result) -> bool:
    return _STAT_IDENTITY(left) == _STAT_IDENTITY(right)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError(errno.EIO, "short snapshot write")
        view = view[written:]
