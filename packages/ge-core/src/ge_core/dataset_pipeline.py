"""Engine-agnostic contracts for repeatable dataset conversion pipelines.

The API and Temporal workflows exchange these logical identities.  Filesystem
roots belong to the beast worker's configuration and deliberately have no
field here: persisting ``/mnt/...`` would make a catalog snapshot describe one
host rather than one dataset.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import PurePosixPath
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    StringConstraints,
    field_validator,
    model_validator,
)

from ge_core.models.common import Digest

NonEmpty = Annotated[str, StringConstraints(min_length=1)]
CATALOG_ADAPTER_NAME = "catalog-adoption"
CATALOG_ADAPTER_VERSION = "1"


class _ClosedModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class SourceIdentity(_ClosedModel):
    kind: Literal["git_commit", "release", "sha256", "opaque"]
    value: NonEmpty


def _relative_catalog_path(value: PurePosixPath) -> PurePosixPath:
    raw = value.as_posix()
    if (
        value.is_absolute()
        or not value.parts
        or any(part == ".." for part in value.parts)
        or "\\" in raw
        or (len(raw) >= 2 and raw[0].isalpha() and raw[1] == ":")
    ):
        raise ValueError("catalog paths must be relative POSIX paths without '..'")
    return value


def _validate_layout(
    dataset_root: PurePosixPath,
    tasks_path: PurePosixPath,
    manifest_path: PurePosixPath,
) -> None:
    if not tasks_path.is_relative_to(dataset_root):
        raise ValueError("tasks_path must be below dataset_root")
    if manifest_path != tasks_path / "dataset.toml":
        raise ValueError("manifest_path must identify tasks_path/dataset.toml")


class DatasetSource(_ClosedModel):
    source_id: NonEmpty
    source_revision: NonEmpty
    dataset_root: PurePosixPath
    tasks_path: PurePosixPath
    manifest_path: PurePosixPath

    @field_validator("dataset_root", "tasks_path", "manifest_path")
    @classmethod
    def relative_paths_only(cls, value: PurePosixPath) -> PurePosixPath:
        return _relative_catalog_path(value)

    @model_validator(mode="after")
    def coherent_layout(self) -> DatasetSource:
        _validate_layout(self.dataset_root, self.tasks_path, self.manifest_path)
        return self


class DatasetPipelineDefinition(_ClosedModel):
    catalog_dataset_id: NonEmpty
    dataset_root: PurePosixPath
    tasks_path: PurePosixPath
    manifest_path: PurePosixPath
    task_index_path: PurePosixPath
    source_id: NonEmpty
    source_revision: NonEmpty
    family: NonEmpty
    readiness: Literal["blocked", "generated", "runnable", "benchmark-faithful"]
    task_count: int
    adapter_name: NonEmpty
    adapter_version: NonEmpty
    mapping_digest: Digest
    admission_path: PurePosixPath | None = None
    admission_digest: Digest | None = None
    admission_decision: Literal["pass", "blocked"] | None = None

    @field_validator("dataset_root", "tasks_path", "manifest_path", "task_index_path")
    @classmethod
    def relative_paths_only(cls, value: PurePosixPath) -> PurePosixPath:
        return _relative_catalog_path(value)

    @field_validator("admission_path")
    @classmethod
    def relative_admission_path_only(
        cls, value: PurePosixPath | None
    ) -> PurePosixPath | None:
        return None if value is None else _relative_catalog_path(value)

    @field_validator("task_count")
    @classmethod
    def nonnegative_task_count(cls, value: int) -> int:
        if value < 0:
            raise ValueError("task_count must be nonnegative")
        return value

    @model_validator(mode="after")
    def coherent_layout(self) -> DatasetPipelineDefinition:
        _validate_layout(self.dataset_root, self.tasks_path, self.manifest_path)
        if not self.task_index_path.is_relative_to(self.dataset_root):
            raise ValueError("task_index_path must be below dataset_root")
        admission_reference = (self.admission_path, self.admission_digest)
        if any(value is not None for value in admission_reference) and not all(
            value is not None for value in admission_reference
        ):
            raise ValueError(
                "admission identity fields must all be present or all be absent"
            )
        if self.admission_decision is not None and self.admission_path is None:
            raise ValueError(
                "admission identity fields must all be present or all be absent"
            )
        return self

    @property
    def logical_key(self) -> tuple[str, str]:
        return self.catalog_dataset_id, self.manifest_path.as_posix()


def conversion_identity(
    *,
    source: SourceIdentity,
    adapter_name: str,
    adapter_version: str,
    mapping_digest: str,
    task_identity: str,
    destination_identity: str,
) -> str:
    """Bind every input whose change requires a fresh task conversion."""
    document = {
        "adapter_name": adapter_name,
        "adapter_version": adapter_version,
        "destination_identity": destination_identity,
        "mapping_digest": mapping_digest,
        "source": source.model_dump(mode="json"),
        "task_identity": task_identity,
    }
    encoded = json.dumps(
        document, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode()
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


__all__ = [
    "CATALOG_ADAPTER_NAME",
    "CATALOG_ADAPTER_VERSION",
    "DatasetPipelineDefinition",
    "DatasetSource",
    "SourceIdentity",
    "conversion_identity",
]
