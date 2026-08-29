"""Read a committed Harbor portfolio catalog into logical pipeline definitions."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from ge_api.services.dataset_admission import validate_dataset_admission
from ge_core.dataset_pipeline import (
    CATALOG_ADAPTER_NAME,
    CATALOG_ADAPTER_VERSION,
    DatasetPipelineDefinition,
)

MAX_PIPELINE_TASKS = 25_000
READINESS_BLOCKERS = {
    "blocked": "catalog_readiness:blocked",
    "generated": "catalog_readiness:generated",
}


def readiness_blocker(readiness: str) -> str | None:
    return READINESS_BLOCKERS.get(readiness)


class CatalogCheckoutRefused(RuntimeError):
    def __init__(self, code: str, detail: str | None = None) -> None:
        self.code = code
        self.detail = detail
        super().__init__(code if detail is None else f"{code}: {detail}")


class _ClosedModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class _CatalogSource(_ClosedModel):
    id: str
    revision: str


class _CatalogAdmission(_ClosedModel):
    path: str
    digest: str


class _CatalogDataset(_ClosedModel):
    admission: _CatalogAdmission | None = None
    apps: list[str]
    family: str
    id: str
    images: list[str]
    manifest_path: str
    path: str
    readiness: Literal["blocked", "generated", "runnable", "benchmark-faithful"]
    source: _CatalogSource
    task_count: int
    task_index: str
    tasks_path: str


class _CatalogDocument(_ClosedModel):
    schema_version: Literal["1.0", "1.1"]
    datasets: list[_CatalogDataset]


@dataclass(frozen=True, slots=True)
class CatalogPipelineEntry:
    definition: DatasetPipelineDefinition
    blockers: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ParsedCatalogSnapshot:
    catalog_digest: str
    entries: tuple[CatalogPipelineEntry, ...]


def _digest(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def _mapping_digest(dataset: _CatalogDataset) -> str:
    return _digest(
        json.dumps(
            dataset.model_dump(mode="json", exclude_none=True),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    )


def _catalog_entry(dataset: _CatalogDataset) -> CatalogPipelineEntry:
    admission = dataset.admission
    try:
        definition = DatasetPipelineDefinition(
            catalog_dataset_id=dataset.id,
            dataset_root=PurePosixPath(dataset.path),
            tasks_path=PurePosixPath(dataset.tasks_path),
            manifest_path=PurePosixPath(dataset.manifest_path),
            task_index_path=PurePosixPath(dataset.task_index),
            source_id=dataset.source.id,
            source_revision=dataset.source.revision,
            family=dataset.family,
            readiness=dataset.readiness,
            task_count=dataset.task_count,
            adapter_name=CATALOG_ADAPTER_NAME,
            adapter_version=CATALOG_ADAPTER_VERSION,
            mapping_digest=_mapping_digest(dataset),
            admission_path=(
                None if admission is None else PurePosixPath(admission.path)
            ),
            admission_digest=None if admission is None else admission.digest,
            admission_decision=None if admission is None else "pass",
        )
    except ValidationError as exc:
        raise CatalogCheckoutRefused("catalog_invalid", f"{dataset.id}: {exc}") from exc
    blockers: list[str] = []
    if blocker := readiness_blocker(definition.readiness):
        blockers.append(blocker)
    elif admission is None:
        blockers.append("admission_receipt:missing")
    if definition.task_count > MAX_PIPELINE_TASKS:
        blockers.append(f"resource_limit:max_tasks:{MAX_PIPELINE_TASKS}")
    return CatalogPipelineEntry(definition, tuple(blockers))


def parse_catalog_snapshot(raw: bytes) -> ParsedCatalogSnapshot:
    try:
        document = _CatalogDocument.model_validate_json(raw)
    except ValidationError as exc:
        raise CatalogCheckoutRefused("catalog_invalid", str(exc)) from exc
    entries = tuple(_catalog_entry(dataset) for dataset in document.datasets)
    logical_keys = [entry.definition.logical_key for entry in entries]
    if len(logical_keys) != len(set(logical_keys)):
        raise CatalogCheckoutRefused("catalog_duplicate")
    return ParsedCatalogSnapshot(
        catalog_digest=_digest(raw),
        entries=entries,
    )


def load_catalog_snapshot(catalog_root: Path) -> ParsedCatalogSnapshot:
    try:
        raw = (catalog_root / "catalog.json").read_bytes()
    except OSError as exc:
        raise CatalogCheckoutRefused("catalog_unreadable") from exc
    snapshot = parse_catalog_snapshot(raw)
    entries: list[CatalogPipelineEntry] = []
    for entry in snapshot.entries:
        report = validate_dataset_admission(
            catalog_root,
            entry.definition,
            mode="sync",
        )
        definition = entry.definition
        if definition.admission_path is not None:
            definition = definition.model_copy(
                update={"admission_decision": report.decision}
            )
        blockers = tuple(
            dict.fromkeys(
                (*entry.blockers, *(finding.code for finding in report.findings))
            )
        )
        entries.append(CatalogPipelineEntry(definition, blockers))
    return ParsedCatalogSnapshot(snapshot.catalog_digest, tuple(entries))


__all__ = [
    "CatalogCheckoutRefused",
    "CatalogPipelineEntry",
    "ParsedCatalogSnapshot",
    "load_catalog_snapshot",
    "parse_catalog_snapshot",
    "readiness_blocker",
]
