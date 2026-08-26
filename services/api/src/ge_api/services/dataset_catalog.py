"""Read a committed Harbor portfolio catalog into logical pipeline definitions."""

from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from ge_core.dataset_pipeline import DatasetPipelineDefinition

MAX_PIPELINE_TASKS = 25_000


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


class _CatalogDataset(_ClosedModel):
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
    schema_version: Literal["1.0"]
    datasets: list[_CatalogDataset]


@dataclass(frozen=True, slots=True)
class CatalogPipelineEntry:
    definition: DatasetPipelineDefinition
    blockers: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ParsedCatalogSnapshot:
    catalog_commit: str
    catalog_digest: str
    plugin_commit: str
    entries: tuple[CatalogPipelineEntry, ...]


def _digest(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def _mapping_digest(dataset: _CatalogDataset, catalog_commit: str) -> str:
    projection = {
        "catalog_commit": catalog_commit,
        "family": dataset.family,
        "id": dataset.id,
        "manifest_path": dataset.manifest_path,
        "source": dataset.source.model_dump(mode="json"),
        "tasks_path": dataset.tasks_path,
    }
    return _digest(
        json.dumps(projection, sort_keys=True, separators=(",", ":")).encode()
    )


def parse_catalog_snapshot(
    raw: bytes, *, catalog_commit: str, plugin_commit: str
) -> ParsedCatalogSnapshot:
    try:
        document = _CatalogDocument.model_validate_json(raw)
    except ValidationError as exc:
        raise CatalogCheckoutRefused("catalog_invalid", str(exc)) from exc

    entries: list[CatalogPipelineEntry] = []
    seen: set[tuple[str, str]] = set()
    for dataset in document.datasets:
        try:
            definition = DatasetPipelineDefinition(
                catalog_dataset_id=dataset.id,
                dataset_root=PurePosixPath(dataset.path),
                tasks_path=PurePosixPath(dataset.tasks_path),
                manifest_path=PurePosixPath(dataset.manifest_path),
                source_id=dataset.source.id,
                source_revision=dataset.source.revision,
                family=dataset.family,
                readiness=dataset.readiness,
                task_count=dataset.task_count,
                adapter_name=dataset.family,
                adapter_version=f"plugin@{plugin_commit}",
                mapping_digest=_mapping_digest(dataset, catalog_commit),
            )
        except ValidationError as exc:
            raise CatalogCheckoutRefused(
                "catalog_invalid", f"{dataset.id}: {exc}"
            ) from exc
        if definition.logical_key in seen:
            raise CatalogCheckoutRefused(
                "catalog_duplicate", ":".join(definition.logical_key)
            )
        seen.add(definition.logical_key)
        blockers: list[str] = []
        if definition.readiness == "blocked":
            blockers.append("catalog_readiness:blocked")
        if definition.task_count > MAX_PIPELINE_TASKS:
            blockers.append(f"resource_limit:max_tasks:{MAX_PIPELINE_TASKS}")
        entries.append(CatalogPipelineEntry(definition, tuple(blockers)))
    return ParsedCatalogSnapshot(
        catalog_commit=catalog_commit,
        catalog_digest=_digest(raw),
        plugin_commit=plugin_commit,
        entries=tuple(entries),
    )


def clean_git_revision(checkout: Path) -> str:
    """Return HEAD only when tracked and untracked files match that commit."""

    try:
        status = subprocess.run(
            ["git", "status", "--porcelain=v1", "--untracked-files=all"],
            cwd=checkout,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        revision = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=checkout,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise CatalogCheckoutRefused("checkout_unreadable") from exc
    if status:
        raise CatalogCheckoutRefused("checkout_dirty")
    return revision


def load_catalog_snapshot(
    catalog_root: Path, plugin_root: Path
) -> ParsedCatalogSnapshot:
    try:
        catalog_commit = clean_git_revision(catalog_root)
    except CatalogCheckoutRefused as exc:
        raise CatalogCheckoutRefused(exc.code, "catalog checkout") from exc
    try:
        plugin_commit = clean_git_revision(plugin_root)
    except CatalogCheckoutRefused as exc:
        raise CatalogCheckoutRefused(exc.code, "converter checkout") from exc
    try:
        raw = (catalog_root / "catalog.json").read_bytes()
    except OSError as exc:
        raise CatalogCheckoutRefused("catalog_unreadable") from exc
    return parse_catalog_snapshot(
        raw,
        catalog_commit=catalog_commit,
        plugin_commit=plugin_commit,
    )


__all__ = [
    "CatalogCheckoutRefused",
    "CatalogPipelineEntry",
    "ParsedCatalogSnapshot",
    "clean_git_revision",
    "load_catalog_snapshot",
    "parse_catalog_snapshot",
]
