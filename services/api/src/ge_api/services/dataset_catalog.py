"""Read a committed Harbor portfolio catalog into logical pipeline definitions."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from ge_api.services.dataset_admission import validate_dataset_admission
from ge_api.services.harbor_dataset_import import ImportLimits
from ge_api.settings import get_api_settings
from ge_core.dataset_pipeline import (
    CATALOG_ADAPTER_NAME,
    CATALOG_ADAPTER_VERSION,
    DatasetPipelineDefinition,
)

READINESS_BLOCKERS = {
    "blocked": "catalog_readiness:blocked",
    "generated": "catalog_readiness:generated",
}


def readiness_blocker(readiness: str) -> str | None:
    return READINESS_BLOCKERS.get(readiness)


#: The ApplicationError type beast's `dataset_catalog_sync` raises for a refusal.
CATALOG_CHECKOUT_REFUSED = "catalog_checkout_refused"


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


class _CatalogDatasetBase(_ClosedModel):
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


class _CatalogDatasetV10(_CatalogDatasetBase):
    pass


class _CatalogDatasetV11(_CatalogDatasetBase):
    admission: _CatalogAdmission | None = None


class _CatalogDocumentV10(_ClosedModel):
    schema_version: Literal["1.0"]
    datasets: list[_CatalogDatasetV10]


class _CatalogDocumentV11(_ClosedModel):
    schema_version: Literal["1.1"]
    datasets: list[_CatalogDatasetV11]


_CatalogDocument = Annotated[
    _CatalogDocumentV10 | _CatalogDocumentV11,
    Field(discriminator="schema_version"),
]
_CATALOG_DOCUMENT: TypeAdapter[_CatalogDocument] = TypeAdapter(_CatalogDocument)


@dataclass(frozen=True, slots=True)
class CatalogPipelineEntry:
    definition: DatasetPipelineDefinition
    blockers: tuple[str, ...]
    catalog_schema_version: Literal["1.0", "1.1"] = "1.1"


@dataclass(frozen=True, slots=True)
class ParsedCatalogSnapshot:
    catalog_digest: str
    entries: tuple[CatalogPipelineEntry, ...]


def _digest(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def _mapping_digest(dataset: _CatalogDatasetBase) -> str:
    return _digest(
        json.dumps(
            dataset.model_dump(mode="json", exclude_none=True),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    )


def _catalog_entry(
    dataset: _CatalogDatasetBase,
    schema_version: Literal["1.0", "1.1"],
) -> CatalogPipelineEntry:
    admission = dataset.admission if isinstance(dataset, _CatalogDatasetV11) else None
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
            admission_decision=None,
        )
    except ValidationError as exc:
        raise CatalogCheckoutRefused("catalog_invalid", f"{dataset.id}: {exc}") from exc
    blockers: list[str] = []
    if blocker := readiness_blocker(definition.readiness):
        blockers.append(blocker)
    elif admission is None:
        blockers.append("admission_receipt:missing")
    if admission is not None:
        blockers.append("admission_receipt:unchecked")
    return CatalogPipelineEntry(definition, tuple(blockers), schema_version)


def parse_catalog_snapshot(raw: bytes) -> ParsedCatalogSnapshot:
    try:
        document = _CATALOG_DOCUMENT.validate_json(raw)
    except ValidationError as exc:
        raise CatalogCheckoutRefused("catalog_invalid", str(exc)) from exc
    entries = tuple(
        _catalog_entry(dataset, document.schema_version)
        for dataset in document.datasets
    )
    logical_keys = [entry.definition.logical_key for entry in entries]
    if len(logical_keys) != len(set(logical_keys)):
        raise CatalogCheckoutRefused("catalog_duplicate")
    return ParsedCatalogSnapshot(
        catalog_digest=_digest(raw),
        entries=entries,
    )


def load_catalog_snapshot(
    catalog_root: Path, limits: ImportLimits | None = None
) -> ParsedCatalogSnapshot:
    """Parse the catalog, admitting each receipt under `limits` or the settings'."""
    limits = limits or ImportLimits.from_settings(get_api_settings())
    try:
        raw = (catalog_root / "catalog.json").read_bytes()
    except OSError as exc:
        raise CatalogCheckoutRefused("catalog_unreadable") from exc
    snapshot = parse_catalog_snapshot(raw)
    entries: list[CatalogPipelineEntry] = []
    for entry in snapshot.entries:
        # Calibrated receipts require full admission regardless of their
        # producer-authored readiness; ordinary receipts retain cheap sync.
        report = validate_dataset_admission(
            catalog_root,
            entry.definition,
            mode="calibration",
            limits=limits,
        )
        definition = entry.definition
        calibration_promoted = (
            definition.readiness == "generated"
            and report.decision == "pass"
            and report.approved_oracle_calibration
        )
        if calibration_promoted:
            definition = definition.model_copy(update={"readiness": "runnable"})
        if definition.admission_path is not None:
            definition = definition.model_copy(
                update={"admission_decision": report.decision}
            )
        parsed_blockers = tuple(
            blocker
            for blocker in entry.blockers
            if blocker != "admission_receipt:unchecked"
            and not (calibration_promoted and blocker == "catalog_readiness:generated")
        )
        blockers = tuple(
            dict.fromkeys(
                (*parsed_blockers, *(finding.code for finding in report.findings))
            )
        )
        entries.append(
            CatalogPipelineEntry(
                definition,
                blockers,
                entry.catalog_schema_version,
            )
        )
    return ParsedCatalogSnapshot(snapshot.catalog_digest, tuple(entries))


def maintenance_blockers(entry: CatalogPipelineEntry) -> tuple[str, ...]:
    blockers = tuple(
        blocker
        for blocker in entry.blockers
        if not (
            entry.catalog_schema_version == "1.0"
            and blocker == "admission_receipt:missing"
        )
    )
    readiness = readiness_blocker(entry.definition.readiness)
    readiness_blockers = () if readiness is None else (readiness,)
    return tuple(dict.fromkeys((*readiness_blockers, *blockers)))


__all__ = [
    "CATALOG_CHECKOUT_REFUSED",
    "CatalogCheckoutRefused",
    "CatalogPipelineEntry",
    "ParsedCatalogSnapshot",
    "load_catalog_snapshot",
    "maintenance_blockers",
    "parse_catalog_snapshot",
    "readiness_blocker",
]
