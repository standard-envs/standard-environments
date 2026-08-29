"""Closed dataset-admission receipt and pure report contracts."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import PurePosixPath
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    model_validator,
)

from ge_core.models.common import Digest

NonEmpty = Annotated[str, StringConstraints(min_length=1)]
NonNegative = Annotated[int, Field(ge=0)]
_ABSOLUTE_UNIX_PATH = re.compile(r"(?<![A-Za-z0-9:/])/+[^/\s][^\s]*")
_ABSOLUTE_WINDOWS_PATH = re.compile(
    r"(?<![A-Za-z0-9])(?:[A-Za-z]:[\\/]|\\{1,2}[^\\\s])"
)
_RFC3339_TIMESTAMP = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}"
    r"(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})\b"
)


def _relative_path(value: PurePosixPath) -> PurePosixPath:
    raw = value.as_posix()
    if (
        value.is_absolute()
        or not value.parts
        or ".." in value.parts
        or "\\" in raw
        or (len(raw) >= 2 and raw[0].isalpha() and raw[1] == ":")
    ):
        raise ValueError("receipt paths must be nonempty relative POSIX paths")
    return value


RelativePath = Annotated[PurePosixPath, AfterValidator(_relative_path)]


def _stable_detail(value: str) -> str:
    if any(
        pattern.search(value)
        for pattern in (
            _ABSOLUTE_UNIX_PATH,
            _ABSOLUTE_WINDOWS_PATH,
            _RFC3339_TIMESTAMP,
        )
    ):
        raise ValueError("stable detail cannot contain host paths or timestamps")
    return value


class _ClosedModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class AdmissionIdentity(_ClosedModel):
    catalog_dataset_id: NonEmpty
    source_id: NonEmpty
    source_revision: NonEmpty
    family: NonEmpty
    manifest_path: RelativePath
    task_index_path: RelativePath
    expected_task_count: NonNegative


class TabularInventory(_ClosedModel):
    row_count: NonNegative
    columns: tuple[NonEmpty, ...]


class SourceArtifact(_ClosedModel):
    path: RelativePath
    media_type: NonEmpty
    digest: Digest
    size_bytes: NonNegative
    tabular: TabularInventory | None = None


class SourceInventory(_ClosedModel):
    artifacts: tuple[SourceArtifact, ...]


class ConversionDisposition(_ClosedModel):
    source: NonEmpty
    disposition: Literal[
        "instruction", "task_file", "grader_only", "metadata", "omitted"
    ]
    reason: NonEmpty | None = None

    @model_validator(mode="after")
    def valid_omission(self) -> Self:
        if self.disposition == "omitted" and self.reason is None:
            raise ValueError("omitted source material requires a reason")
        if self.disposition != "omitted" and self.reason is not None:
            raise ValueError("only omitted source material may include a reason")
        return self


class ConversionContract(_ClosedModel):
    generator_id: NonEmpty
    generator_digest: Digest
    fields: tuple[ConversionDisposition, ...]


class ConversionIndex(_ClosedModel):
    path: RelativePath
    digest: Digest
    source_identity_count: NonNegative
    task_identity_count: NonNegative


class OutputInventory(_ClosedModel):
    manifest_digest: Digest
    task_index_digest: Digest
    task_count: NonNegative
    task_identity_digest: Digest
    required_task_files: tuple[RelativePath, ...]
    environment_subtypes: tuple[NonEmpty, ...]
    verifier_modes: tuple[NonEmpty, ...]


class MetadataValue(_ClosedModel):
    kind: Literal["value"]
    value: NonEmpty
    evidence_path: RelativePath


class MetadataWaiver(_ClosedModel):
    kind: Literal["waiver"]
    reason: NonEmpty


MetadataDisposition = Annotated[
    MetadataValue | MetadataWaiver,
    Field(discriminator="kind"),
]


class ProductMetadata(_ClosedModel):
    title: NonEmpty
    summary: NonEmpty
    source_publication_date: MetadataDisposition
    domain: MetadataDisposition
    category: MetadataDisposition


class EvidenceReference(_ClosedModel):
    path: RelativePath
    digest: Digest


class RealAgentEvidence(EvidenceReference):
    environment_subtype: NonEmpty


class ExecutionEvidence(_ClosedModel):
    nop: EvidenceReference
    oracle: EvidenceReference
    real_agents: tuple[RealAgentEvidence, ...]


class ReceiptDecision(_ClosedModel):
    status: Literal["pass", "blocked"]
    blockers: tuple[NonEmpty, ...]

    @model_validator(mode="after")
    def coherent_status(self) -> Self:
        if self.status == "pass" and self.blockers:
            raise ValueError("passing receipts cannot include blockers")
        if self.status == "blocked" and not self.blockers:
            raise ValueError("blocked receipts require at least one blocker")
        return self


class AdmissionReceipt(_ClosedModel):
    version: Literal["1.0"]
    identity: AdmissionIdentity
    source_inventory: SourceInventory
    conversion_contract: ConversionContract
    conversion_index: ConversionIndex
    output_inventory: OutputInventory
    product_metadata: ProductMetadata
    execution_evidence: ExecutionEvidence
    decision: ReceiptDecision


DatasetAdmissionReceipt = AdmissionReceipt


@dataclass(frozen=True, slots=True)
class AdmissionFinding:
    code: str
    detail: str
    evidence_path: str | None = None


@dataclass(frozen=True, slots=True)
class AdmissionReport:
    decision: Literal["pass", "blocked"]
    receipt_path: str | None
    receipt_digest: str | None
    findings: tuple[AdmissionFinding, ...]
    report_bytes: bytes


def build_admission_report(
    *,
    decision: Literal["pass", "blocked"],
    receipt_path: PurePosixPath | None,
    receipt_digest: str | None,
    findings: tuple[AdmissionFinding, ...],
) -> AdmissionReport:
    logical_path = (
        None if receipt_path is None else _relative_path(receipt_path).as_posix()
    )
    if receipt_digest is not None:
        TypeAdapter(Digest).validate_python(receipt_digest, strict=True)
    normalized = tuple(
        AdmissionFinding(
            code=finding.code,
            detail=_stable_detail(finding.detail),
            evidence_path=(
                None
                if finding.evidence_path is None
                else _relative_path(PurePosixPath(finding.evidence_path)).as_posix()
            ),
        )
        for finding in findings
    )
    ordered = tuple(
        sorted(
            normalized,
            key=lambda finding: (
                finding.code,
                finding.evidence_path or "",
                finding.detail,
            ),
        )
    )
    document = {
        "decision": decision,
        "findings": [asdict(finding) for finding in ordered],
        "receipt_digest": receipt_digest,
        "receipt_path": logical_path,
    }
    report_bytes = (
        json.dumps(
            document,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        + b"\n"
    )
    return AdmissionReport(
        decision=decision,
        receipt_path=logical_path,
        receipt_digest=receipt_digest,
        findings=ordered,
        report_bytes=report_bytes,
    )


__all__ = [
    "AdmissionFinding",
    "AdmissionIdentity",
    "AdmissionReceipt",
    "AdmissionReport",
    "ConversionContract",
    "ConversionDisposition",
    "ConversionIndex",
    "DatasetAdmissionReceipt",
    "EvidenceReference",
    "ExecutionEvidence",
    "MetadataDisposition",
    "MetadataValue",
    "MetadataWaiver",
    "OutputInventory",
    "ProductMetadata",
    "RealAgentEvidence",
    "ReceiptDecision",
    "RelativePath",
    "SourceArtifact",
    "SourceInventory",
    "TabularInventory",
    "build_admission_report",
]
