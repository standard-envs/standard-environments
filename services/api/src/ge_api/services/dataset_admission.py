"""Closed dataset-admission receipt and pure report contracts."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import tomllib
from collections.abc import Callable, Iterator, Mapping
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    ValidationInfo,
    model_validator,
)

from ge_api.services.dataset_license import LICENSE_EVIDENCE_FILENAMES
from ge_api.services.harbor_dataset_import import (
    ImportLimits,
    verifier_environment_mode,
)
from ge_core.dataset_pipeline import DatasetPipelineDefinition
from ge_core.harbor.continuation import LONG_HORIZON_AGENT_TIMEOUT_SEC
from ge_core.harbor.task_instruction import (
    ROOT_INSTRUCTION,
    STEPS_DIR,
    declared_step_names,
    is_step_name,
    ordered_step_names,
)
from ge_core.models.common import Digest

NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
NonNegative = Annotated[int, Field(ge=0)]
SubOneReward = Annotated[float, Field(gt=0, lt=1, allow_inf_nan=False)]
_DEFAULT_IMPORT_LIMITS = ImportLimits()


@dataclass(frozen=True, slots=True)
class _OracleCalibrationApproval:
    catalog_dataset_id: str
    manifest_digest: str
    source_artifact_digests: frozenset[str]
    task_identity_count: int
    task_identity_digest: str
    task_tree_set_digest: str
    conversion_mapping_digest: str
    controls: tuple[tuple[str, float, str], ...]


_APPROVED_ORACLE_CALIBRATIONS: dict[tuple[str, str], _OracleCalibrationApproval] = {
    (
        "deccan-ai/dra-bench",
        "0433d1c0775249ab768eeded9575011b77dd52be",
    ): _OracleCalibrationApproval(
        catalog_dataset_id="dra-bench/dra-bench",
        manifest_digest=(
            "sha256:35d434c507516234c7e57372e122243209f55be87ff988abf350da80e28facd1"
        ),
        source_artifact_digests=frozenset(
            {"sha256:1a7d3b4ce0b071a063ed1dcc87370e8a04d1b487ea2fe0a8e300f1d0bd178b79"}
        ),
        task_identity_count=42,
        task_identity_digest=(
            "sha256:14684891703046ae76b03876dbf9c77acba53c2950952aa683349494c7bbe260"
        ),
        task_tree_set_digest=(
            "sha256:56274503256898eb13ecc10b4b139e847a802cd48bab6a653056b9e7af6f3e1b"
        ),
        conversion_mapping_digest=(
            "sha256:8392f4e5da41b5df5264cb700abf913907575639061979530c294c087b9df7c2"
        ),
        controls=(
            (
                "dra-bench/cost-optimization-dra-001",
                0.75,
                "sha256:7378057ac500cbc76d903175e2ff1020f8fa20bf618422a3c27ddd166b3994d9",
            ),
        ),
    ),
    (
        "cais/rli-public-set",
        "9082f6552f35a12b4c792959d8352d092de35404",
    ): _OracleCalibrationApproval(
        catalog_dataset_id="rli/rli",
        manifest_digest=(
            "sha256:847a48885754c39bb0ff2df56d01bff1ffb1f8c79315d11ea093a34568509b8e"
        ),
        source_artifact_digests=frozenset(
            {"sha256:13bbc93931229ab33ea6142a4f05b117daf72c796c4b331c89210f2bb3ec2a28"}
        ),
        task_identity_count=10,
        task_identity_digest=(
            "sha256:dd334e23c62fa0f787afff866a022a4f22bc5331e755f460eb8ea0df3ad3b64b"
        ),
        task_tree_set_digest=(
            "sha256:45591c3655e79217182ac2b9749612da42ad031465c5b61310fde744809456d7"
        ),
        conversion_mapping_digest=(
            "sha256:0905900e20e93824ebaab02208efda3c6023a2ca9b9129dc633a5c73d2e95886"
        ),
        controls=(
            (
                "rli/apartment-interior-design-006",
                0.909091,
                "sha256:a78f0ed157b823f1bca9b3f5bf85f7680e67604e26b862613a4d50cb4c5deb75",
            ),
        ),
    ),
}


# A dataset whose every cited real-agent task is long-horizon (task.toml [agent]
# timeout_sec at least LONG_HORIZON_AGENT_TIMEOUT_SEC) is admitted by one real run.
_REAL_AGENT_RUNS = range(3, 11)
_LONG_HORIZON_REAL_AGENT_RUNS = range(1, 11)


_APPROVED_BLOCKER_CODES = frozenset(
    {
        "catalog_readiness:generated",
        "catalog_readiness:blocked",
        "admission_receipt:missing",
        "admission_receipt:digest_mismatch",
        "admission_receipt:identity_mismatch",
        "source_inventory:missing",
        "source_inventory:digest_mismatch",
        "source_inventory:shape_mismatch",
        "conversion_contract:unaccounted_field",
        "conversion_index:coverage_mismatch",
        "output_inventory:task_count_mismatch",
        "output_inventory:limit_exceeded",
        "output_inventory:required_file_missing",
        "metadata:title_missing",
        "metadata:summary_missing",
        "metadata:domain_missing",
        "metadata:category_missing",
        "metadata:source_date_missing",
        "execution_evidence:nop_incomplete",
        "execution_evidence:oracle_incomplete",
        "execution_evidence:real_agent_incomplete",
        "license_evidence:missing_file",
        "license_evidence:shape_mismatch",
        "license_evidence:digest_mismatch",
    }
)
_ABSOLUTE_UNIX_PATH = re.compile(r"(?<![A-Za-z0-9:/])/+[^/\s][^\s]*")
_ABSOLUTE_WINDOWS_PATH = re.compile(
    r"(?<![A-Za-z0-9])(?:[A-Za-z]:[\\/]|\\{1,2}[^\\\s])"
)
_RFC3339_TIMESTAMP = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}"
    r"(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})\b"
)
_CALENDAR_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def parse_source_publication_date(value: str) -> date | None:
    if _CALENDAR_DATE.fullmatch(value) is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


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


class _SourceArtifactBase(_ClosedModel):
    path: RelativePath
    media_type: NonEmpty
    digest: Digest
    size_bytes: NonNegative


class RowSourceArtifact(_SourceArtifactBase):
    member_mode: Literal["rows"]
    identity_fields: Annotated[tuple[NonEmpty, ...], Field(min_length=1)]
    tabular: TabularInventory | None = None

    @model_validator(mode="after")
    def unique_identity_fields(self) -> Self:
        if len(self.identity_fields) != len(set(self.identity_fields)):
            raise ValueError("source identity fields must be unique")
        return self


class OpaqueSourceArtifact(_SourceArtifactBase):
    member_mode: Literal["opaque"]


SourceArtifact = Annotated[
    RowSourceArtifact | OpaqueSourceArtifact,
    Field(discriminator="member_mode"),
]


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

    @model_validator(mode="after")
    def unique_source_fields(self) -> Self:
        if len(self.fields) != len({field.source for field in self.fields}):
            raise ValueError("conversion contract source fields must be unique")
        return self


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
    evidence_digest: Digest
    match: Literal["utf8_exact"]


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


class AllowedNopExceptionPolicy(_ClosedModel):
    exception_type: NonEmpty
    scope: Literal["listed_tasks"]
    task_ids: tuple[NonEmpty, ...]

    @model_validator(mode="after")
    def nonempty_unique_task_scope(self) -> Self:
        if not self.task_ids:
            raise ValueError("allowed nop exception policy requires a task scope")
        if len(self.task_ids) != len(set(self.task_ids)):
            raise ValueError("allowed nop exception task scope must be unique")
        return self


class NopEvidenceReference(EvidenceReference):
    allowed_exception: AllowedNopExceptionPolicy | None = None


class OracleCalibrationControl(_ClosedModel):
    task_id: NonEmpty
    expected_reward: SubOneReward


class OracleCalibrationPolicy(_ClosedModel):
    kind: Literal["derivation_only_semantic_oracle"]
    scope: Literal["listed_tasks"]
    controls: tuple[OracleCalibrationControl, ...]

    @model_validator(mode="after")
    def nonempty_unique_control_scope(self) -> Self:
        task_ids = tuple(control.task_id for control in self.controls)
        if not task_ids:
            raise ValueError("oracle calibration policy requires a control scope")
        if len(task_ids) != len(set(task_ids)):
            raise ValueError("oracle calibration control scope must be unique")
        return self


class OracleEvidenceReference(EvidenceReference):
    calibration: OracleCalibrationPolicy | None = None


class RealAgentEvidence(EvidenceReference):
    environment_subtype: NonEmpty


class _ConversionOutputReference(EvidenceReference):
    source_field: NonEmpty


class _ConversionIndexRow(_ClosedModel):
    source_artifact: RelativePath
    source_identity: Digest
    source_values_digest: Digest
    source_task_id: NonEmpty
    harbor_name: NonEmpty
    instruction_digest: Digest
    task_tree_digest: Digest
    task_files: tuple[_ConversionOutputReference, ...]
    grader_only: tuple[_ConversionOutputReference, ...]
    #: Digest of this task's own line in the sidecar `task-tree-manifests.jsonl`
    #: (254-D). Absent on an older receipt -- callers fall back to a full hash.
    task_tree_manifest_digest: Digest | None = None


class _TaskTreeManifestFile(_ClosedModel):
    """One declared file in a sidecar row; task-relative, unlike every
    other `RelativePath` in this module."""

    path: RelativePath
    size: NonNegative
    digest: Digest
    mtime_ns: NonNegative
    ctime_ns: NonNegative


class _TaskTreeManifestRow(_ClosedModel):
    source_task_id: NonEmpty
    #: The join key (not source_task_id): a many-to-one bundle repeats one
    #: source_task_id across several harbor tasks.
    harbor_name: NonEmpty
    files: tuple[_TaskTreeManifestFile, ...]


class ExecutionEvidence(_ClosedModel):
    nop: NopEvidenceReference
    oracle: OracleEvidenceReference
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


class LicenseArtifact(_ClosedModel):
    """One README/LICENSE file pinned at admission (ticket 134 P2-a). Not a
    `SourceArtifact`: these carry no conversion-coverage obligation."""

    path: RelativePath
    digest: Digest

    @model_validator(mode="after")
    def path_is_a_license_candidate(self) -> Self:
        if self.path.name not in LICENSE_EVIDENCE_FILENAMES:
            raise ValueError(
                f"license evidence path must be one of {LICENSE_EVIDENCE_FILENAMES}"
            )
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
    license_evidence: tuple[LicenseArtifact, ...] = ()

    @model_validator(mode="after")
    def license_evidence_paths_are_unique(self) -> Self:
        paths = [artifact.path for artifact in self.license_evidence]
        if len(paths) != len(set(paths)):
            raise ValueError("license evidence paths must be unique")
        return self

    @model_validator(mode="after")
    def license_evidence_paths_match_the_dataset_layout(
        self, info: ValidationInfo
    ) -> Self:
        """Reject a path outside `<dataset_root>/` or `<tasks_path>/` (ticket 134);
        skipped when parsed without layout context (standalone schema checks)."""
        context = info.context or {}
        dataset_root = context.get("dataset_root")
        tasks_path = context.get("tasks_path")
        if dataset_root is None or tasks_path is None:
            return self
        allowed = {
            (root / name).as_posix()
            for root in (dataset_root, tasks_path)
            for name in LICENSE_EVIDENCE_FILENAMES
        }
        for artifact in self.license_evidence:
            if artifact.path.as_posix() not in allowed:
                raise ValueError(
                    "license evidence path must be directly under the dataset "
                    f"root or the tasks path: {artifact.path}"
                )
        return self


DatasetAdmissionReceipt = AdmissionReceipt


@dataclass(frozen=True, slots=True)
class AdmissionFinding:
    code: str
    detail: str
    evidence_path: str | None = None


@dataclass(frozen=True, slots=True)
class ResolvedProductMetadata:
    title: str
    summary: str
    source_publication_date: str | None
    domain: str | None
    category: str | None


@dataclass(frozen=True, slots=True)
class AdmissionTaskTree:
    identity: str
    digest: str


@dataclass(frozen=True, slots=True)
class AdmissionReport:
    decision: Literal["pass", "blocked"]
    receipt_path: str | None
    receipt_digest: str | None
    findings: tuple[AdmissionFinding, ...]
    report_bytes: bytes
    product_metadata: ResolvedProductMetadata | None = None
    task_trees: tuple[AdmissionTaskTree, ...] = ()
    source_manifest_digest: str | None = None
    #: (path, digest) for every already-verified README/LICENSE source-inventory
    #: artifact (ticket 134 P2-a) -- curation re-hashes against these.
    license_evidence: tuple[tuple[str, str], ...] = ()
    # Runtime-only authorization result. It is derived from the same receipt
    # bytes as this report and deliberately omitted from persisted report bytes.
    approved_oracle_calibration: bool = False
    #: Real-agent runs a long-horizon dataset was validated with; None otherwise.
    long_horizon_real_runs: int | None = None


@dataclass(slots=True)
class _ValidationContext:
    root_fd: int
    definition: DatasetPipelineDefinition
    receipt: AdmissionReceipt
    limits: ImportLimits
    source_fields: dict[str, str]
    source_members: dict[tuple[PurePosixPath, str], _SourceMember | None]
    conversion_rows: list[_ConversionIndexRow]
    task_identities: set[str]
    long_horizon_real_runs: int | None = None
    #: `[agent] timeout_sec` per task, from the task.toml bytes output validation read.
    agent_timeouts: dict[str, float | int] = field(default_factory=dict)
    #: Digest of each declared README as read now, which may differ from its pin.
    readme_digests: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _SourceMember:
    source_values_digest: str | None
    task_file_fields: frozenset[str]
    grader_only_fields: frozenset[str]


def build_admission_report(
    *,
    decision: Literal["pass", "blocked"],
    receipt_path: PurePosixPath | None,
    receipt_digest: str | None,
    findings: tuple[AdmissionFinding, ...],
    product_metadata: ResolvedProductMetadata | None = None,
    task_trees: tuple[AdmissionTaskTree, ...] = (),
    source_manifest_digest: str | None = None,
    license_evidence: tuple[tuple[str, str], ...] = (),
    approved_oracle_calibration: bool = False,
    long_horizon_real_runs: int | None = None,
) -> AdmissionReport:
    if (decision == "pass" and findings) or (decision == "blocked" and not findings):
        raise ValueError("report decision and findings must agree")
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
    document: dict[str, object] = {
        "decision": decision,
        "findings": [asdict(finding) for finding in ordered],
        "receipt_digest": receipt_digest,
        "receipt_path": logical_path,
    }
    if product_metadata is not None:
        document["product_metadata"] = asdict(product_metadata)
    if task_trees:
        document["task_trees"] = [asdict(task_tree) for task_tree in task_trees]
    if source_manifest_digest is not None:
        TypeAdapter(Digest).validate_python(source_manifest_digest, strict=True)
        document["source_manifest_digest"] = source_manifest_digest
    if license_evidence:
        document["license_evidence"] = [
            {"path": path, "digest": digest} for path, digest in license_evidence
        ]
    if long_horizon_real_runs is not None:
        if (
            decision != "pass"
            or type(long_horizon_real_runs) is not int
            or long_horizon_real_runs not in _LONG_HORIZON_REAL_AGENT_RUNS
        ):
            raise ValueError("long-horizon run count belongs to a passing report")
        document["long_horizon_real_runs"] = long_horizon_real_runs
    report_bytes = _canonical_report_bytes(document)
    return AdmissionReport(
        decision=decision,
        receipt_path=logical_path,
        receipt_digest=receipt_digest,
        findings=ordered,
        report_bytes=report_bytes,
        product_metadata=product_metadata,
        task_trees=task_trees,
        source_manifest_digest=source_manifest_digest,
        license_evidence=license_evidence,
        approved_oracle_calibration=approved_oracle_calibration,
        long_horizon_real_runs=long_horizon_real_runs,
    )


def _canonical_report_bytes(document: dict[str, object]) -> bytes:
    return (
        json.dumps(
            document,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        + b"\n"
    )


class AdmissionReportCorrupt(ValueError):
    """A persisted admission-report document does not match its own shape."""


def _report_str(value: object) -> str:
    """A persisted report field that must be a string; anything else is a corrupt
    document, never a later TypeError in a consumer."""
    if isinstance(value, str):
        return value
    raise AdmissionReportCorrupt(
        f"admission report field has type {type(value).__name__}"
    )


def _report_opt_str(value: object) -> str | None:
    """`_report_str` that also admits null."""
    return None if value is None else _report_str(value)


def admission_report_from_document(document: object) -> AdmissionReport:
    """The inverse of `build_admission_report`, for a persisted document (254-F).
    Raises `AdmissionReportCorrupt` on any shape it cannot round-trip.
    """
    if not isinstance(document, dict):
        raise AdmissionReportCorrupt("admission report document is not an object")
    try:
        decision = document["decision"]
        if decision not in ("pass", "blocked"):
            raise AdmissionReportCorrupt(f"unknown decision {decision!r}")
        raw_receipt_path = _report_opt_str(document.get("receipt_path"))
        receipt_path = (
            None if raw_receipt_path is None else PurePosixPath(raw_receipt_path)
        )
        receipt_digest = _report_opt_str(document.get("receipt_digest"))
        findings = tuple(
            AdmissionFinding(
                code=_report_str(item["code"]),
                detail=_report_str(item["detail"]),
                evidence_path=_report_opt_str(item.get("evidence_path")),
            )
            for item in document["findings"]
        )
        raw_metadata = document.get("product_metadata")
        product_metadata = (
            None
            if raw_metadata is None
            else ResolvedProductMetadata(
                title=_report_str(raw_metadata["title"]),
                summary=_report_str(raw_metadata["summary"]),
                source_publication_date=_report_opt_str(
                    raw_metadata["source_publication_date"]
                ),
                domain=_report_opt_str(raw_metadata["domain"]),
                category=_report_opt_str(raw_metadata["category"]),
            )
        )
        task_trees = tuple(
            AdmissionTaskTree(
                identity=_report_str(item["identity"]),
                digest=_report_str(item["digest"]),
            )
            for item in document.get("task_trees", [])
        )
        source_manifest_digest = _report_opt_str(document.get("source_manifest_digest"))
        license_evidence = tuple(
            (_report_str(item["path"]), _report_str(item["digest"]))
            for item in document.get("license_evidence", [])
        )
        long_horizon_real_runs = document.get("long_horizon_real_runs")
        if long_horizon_real_runs is not None and (
            type(long_horizon_real_runs) is not int
        ):
            raise AdmissionReportCorrupt("long_horizon_real_runs is not an integer")
    except (KeyError, TypeError) as exc:
        raise AdmissionReportCorrupt(
            f"admission report shape is invalid: {exc}"
        ) from exc
    # A strict inverse: rebuild through the same builder that produced a genuine
    # report, so every constraint it enforces is re-checked, not re-implemented.
    try:
        rebuilt = build_admission_report(
            decision=decision,
            receipt_path=receipt_path,
            receipt_digest=receipt_digest,
            findings=findings,
            product_metadata=product_metadata,
            task_trees=task_trees,
            source_manifest_digest=source_manifest_digest,
            license_evidence=license_evidence,
            long_horizon_real_runs=long_horizon_real_runs,
        )
    except (ValueError, TypeError, ValidationError) as exc:
        raise AdmissionReportCorrupt(
            f"admission report failed strict reconstruction: {exc}"
        ) from exc
    try:
        canonical = _canonical_report_bytes(document)
    except (ValueError, TypeError) as exc:
        # e.g. a NaN the parser accepted but allow_nan=False refuses to re-emit
        raise AdmissionReportCorrupt(
            f"admission report document cannot be canonicalised: {exc}"
        ) from exc
    if rebuilt.report_bytes != canonical:
        raise AdmissionReportCorrupt(
            "admission report document is not its own builder's canonical form"
        )
    return rebuilt


def _digest_bytes(value: bytes) -> str:
    return f"sha256:{hashlib.sha256(value).hexdigest()}"


_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC


@dataclass(slots=True)
class _OpenedRegular:
    parent_fd: int
    fd: int
    name: str
    initial: os.stat_result


def _stat_identity(value: os.stat_result) -> tuple[int, ...]:
    return (
        value.st_dev,
        value.st_ino,
        value.st_mode,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def _open_root_fd(root: Path) -> int | None:
    absolute = root.absolute()
    try:
        current = os.open(os.sep, _DIRECTORY_FLAGS)
        for part in absolute.parts[1:]:
            next_fd = os.open(part, _DIRECTORY_FLAGS, dir_fd=current)
            os.close(current)
            current = next_fd
        return current
    except OSError:
        if "current" in locals():
            os.close(current)
        return None


def _open_directory_at(root_fd: int, logical: PurePosixPath) -> int | None:
    if logical.is_absolute() or not logical.parts or ".." in logical.parts:
        return None
    current = os.dup(root_fd)
    try:
        for part in logical.parts:
            next_fd = os.open(part, _DIRECTORY_FLAGS, dir_fd=current)
            os.close(current)
            current = next_fd
        return current
    except OSError:
        os.close(current)
        return None


def _open_regular_at(root_fd: int, logical: PurePosixPath) -> _OpenedRegular | None:
    if logical.is_absolute() or not logical.parts or ".." in logical.parts:
        return None
    parent = PurePosixPath(*logical.parts[:-1])
    parent_fd = (
        os.dup(root_fd) if not parent.parts else _open_directory_at(root_fd, parent)
    )
    if parent_fd is None:
        return None
    name = logical.name
    file_fd: int | None = None
    try:
        initial = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if not stat.S_ISREG(initial.st_mode):
            os.close(parent_fd)
            return None
        file_fd = os.open(name, _FILE_FLAGS, dir_fd=parent_fd)
        opened = os.fstat(file_fd)
        if _stat_identity(initial) != _stat_identity(opened):
            raise OSError
        return _OpenedRegular(parent_fd, file_fd, name, initial)
    except OSError:
        if file_fd is not None:
            os.close(file_fd)
        os.close(parent_fd)
        return None


def _close_regular(opened: _OpenedRegular) -> bool:
    unchanged = False
    try:
        final_fd = os.fstat(opened.fd)
        final_path = os.stat(
            opened.name,
            dir_fd=opened.parent_fd,
            follow_symlinks=False,
        )
        unchanged = (
            _stat_identity(opened.initial)
            == _stat_identity(final_fd)
            == _stat_identity(final_path)
        )
    except OSError:
        pass
    finally:
        os.close(opened.fd)
        os.close(opened.parent_fd)
    return unchanged


def _read_regular(root_fd: int, logical: PurePosixPath) -> bytes | None:
    opened = _open_regular_at(root_fd, logical)
    if opened is None:
        return None
    value = _read_opened(opened)
    unchanged = _close_regular(opened)
    return value if value is not None and unchanged else None


def _read_task_instruction(root_fd: int, task_root: PurePosixPath) -> bytes | None:
    """The first sorted declared step's instruction, else the root file."""
    task_toml = _read_regular(root_fd, task_root / "task.toml")
    try:
        declared = declared_step_names(tomllib.loads((task_toml or b"").decode()))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        declared = []
    if not declared:
        return _read_regular(root_fd, task_root / ROOT_INSTRUCTION)
    if not all(
        is_step_name(name)
        and _regular_exists(root_fd, task_root / STEPS_DIR / name / ROOT_INSTRUCTION)
        for name in declared
    ):
        return None
    first = ordered_step_names(declared)[0]
    return _read_regular(root_fd, task_root / STEPS_DIR / first / ROOT_INSTRUCTION)


def _read_regular_limited(
    root_fd: int, logical: PurePosixPath, max_bytes: int
) -> bytes | None:
    opened = _open_regular_at(root_fd, logical)
    if opened is None:
        return None
    if opened.initial.st_size > max_bytes:
        _close_regular(opened)
        return None
    value = _read_opened(opened)
    unchanged = _close_regular(opened)
    return value if value is not None and unchanged else None


#: The running scan's stop request, set by `validate_dataset_admission` for one call.
_SHOULD_STOP: ContextVar[Callable[[], bool] | None] = ContextVar(
    "admission_should_stop", default=None
)


class AdmissionCancelled(Exception):
    """A scan stopped because its caller asked it to; it reports nothing."""


def _stop_if_asked(opened: _OpenedRegular | None = None) -> None:
    """Raise `AdmissionCancelled` once the scan's caller asks it to stop, closing the
    file being read first so a cancelled scan leaves no descriptor open."""
    should_stop = _SHOULD_STOP.get()
    if should_stop is None or not should_stop():
        return
    if opened is not None:
        _close_regular(opened)
    raise AdmissionCancelled


def _read_opened(opened: _OpenedRegular) -> bytes | None:
    """The opened file's bytes from its start, polling the stop request per chunk;
    None when a read fails."""
    chunks: list[bytes] = []
    try:
        os.lseek(opened.fd, 0, os.SEEK_SET)
        while chunk := os.read(opened.fd, 1024 * 1024):
            chunks.append(chunk)
            _stop_if_asked(opened)
    except OSError:
        return None
    return b"".join(chunks)


def _regular_exists(root_fd: int, logical: PurePosixPath) -> bool:
    opened = _open_regular_at(root_fd, logical)
    return opened is not None and _close_regular(opened)


def _blocked_report(
    receipt_path: PurePosixPath | None,
    receipt_digest: str | None,
    findings: list[AdmissionFinding],
) -> AdmissionReport:
    return build_admission_report(
        decision="blocked",
        receipt_path=receipt_path,
        receipt_digest=receipt_digest,
        findings=tuple(findings),
    )


def _identity_mismatches(
    receipt: AdmissionReceipt, definition: DatasetPipelineDefinition
) -> tuple[str, ...]:
    expected: dict[str, object] = {
        "catalog_dataset_id": definition.catalog_dataset_id,
        "source_id": definition.source_id,
        "source_revision": definition.source_revision,
        "family": definition.family,
        "manifest_path": definition.manifest_path,
        "task_index_path": definition.task_index_path,
        "expected_task_count": definition.task_count,
    }
    return tuple(
        field
        for field, value in expected.items()
        if getattr(receipt.identity, field) != value
    )


def _jsonl_rows(value: bytes) -> list[dict[str, object]] | None:
    rows: list[dict[str, object]] = []
    try:
        for line in value.splitlines():
            if not line:
                continue
            row = json.loads(line)
            if not isinstance(row, dict) or not all(
                isinstance(key, str) for key in row
            ):
                return None
            rows.append(row)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return rows


class _ParquetReadError(Exception):
    pass


class _ParquetResourceError(Exception):
    pass


def _parquet_rows(
    opened: _OpenedRegular, *, max_decoded_bytes: int | None = None
) -> Iterator[dict[str, object]] | None:
    try:
        import duckdb
    except ImportError:
        raise

    connection = None
    try:
        connection = duckdb.connect(":memory:")
        configured_memory = (
            ImportLimits().max_source_validation_bytes
            if max_decoded_bytes is None
            else max_decoded_bytes
        )
        memory_limit = max(
            16 * 1024 * 1024,
            configured_memory,
        )
        connection.execute("SET memory_limit = ?", [f"{memory_limit}B"])
        descriptor_path = f"/dev/fd/{opened.fd}"
        cursor = connection.execute("SELECT * FROM read_parquet(?)", [descriptor_path])
        columns = [description[0] for description in cursor.description]
    except duckdb.OutOfMemoryException as exc:
        if connection is not None:
            connection.close()
        raise _ParquetResourceError from exc
    except (duckdb.DataError, duckdb.IOException, duckdb.InvalidInputException):
        if connection is not None:
            connection.close()
        return None
    except BaseException:
        if connection is not None:
            connection.close()
        raise

    def rows() -> Iterator[dict[str, object]]:
        try:
            while (values := cursor.fetchone()) is not None:
                yield dict(zip(columns, values, strict=True))
        except duckdb.OutOfMemoryException as exc:
            raise _ParquetResourceError from exc
        except (
            duckdb.DataError,
            duckdb.IOException,
            duckdb.InvalidInputException,
        ) as exc:
            raise _ParquetReadError from exc
        finally:
            connection.close()

    return rows()


def _typed_source_value(value: object) -> object:
    if value is None:
        return ["null"]
    if isinstance(value, bool):
        return ["boolean", value]
    if isinstance(value, int):
        return ["integer", str(value)]
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite source value")
        return ["float", value.hex()]
    if isinstance(value, str):
        return ["string", value]
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("non-finite source value")
        return ["decimal", str(value)]
    if isinstance(value, datetime):
        return ["datetime", value.isoformat()]
    if isinstance(value, date):
        return ["date", value.isoformat()]
    if isinstance(value, time):
        return ["time", value.isoformat()]
    if isinstance(value, bytes):
        return ["binary", value.hex()]
    if isinstance(value, (list, tuple)):
        return ["array", [_typed_source_value(item) for item in value]]
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        return [
            "object",
            [[key, _typed_source_value(value[key])] for key in sorted(value)],
        ]
    raise TypeError("unsupported source value")


def _canonical_source_bytes(value: object) -> bytes:
    return (
        json.dumps(
            _typed_source_value(value),
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        + b"\n"
    )


def _source_member_identity(
    artifact: RowSourceArtifact, row: dict[str, object]
) -> str | None:
    if any(field not in row for field in artifact.identity_fields):
        return None
    identity = {"fields": [[field, row[field]] for field in artifact.identity_fields]}
    try:
        return _digest_bytes(_canonical_source_bytes(identity))
    except (TypeError, ValueError):
        return None


def _source_member_summary(
    context: _ValidationContext, row: dict[str, object]
) -> _SourceMember:
    dispositions = context.receipt.conversion_contract.fields
    return _SourceMember(
        source_values_digest=_covered_source_digest(context, row),
        task_file_fields=frozenset(
            field.source
            for field in dispositions
            if field.disposition == "task_file" and field.source in row
        ),
        grader_only_fields=frozenset(
            field.source
            for field in dispositions
            if field.disposition == "grader_only" and field.source in row
        ),
    )


def _license_evidence(
    receipt: AdmissionReceipt, readme_digests: Mapping[str, str]
) -> tuple[tuple[str, str], ...]:
    """(path, digest) per declared artifact; a README carries the digest read now."""
    return tuple(
        (
            artifact.path.as_posix(),
            readme_digests.get(artifact.path.as_posix(), artifact.digest),
        )
        for artifact in receipt.license_evidence
    )


def _validate_license_evidence(context: _ValidationContext) -> list[AdmissionFinding]:
    """Re-hash every declared README/LICENSE artifact (ticket 134 P2-a)."""
    findings: list[AdmissionFinding] = []
    evidence_bytes = 0
    for artifact in context.receipt.license_evidence:
        logical = artifact.path
        evidence_path = logical.as_posix()
        opened = (
            _open_regular_at(context.root_fd, logical)
            if logical.is_relative_to(context.definition.dataset_root)
            else None
        )
        if opened is None:
            findings.append(
                AdmissionFinding(
                    code="license_evidence:missing_file",
                    detail="declared license artifact is unavailable",
                    evidence_path=evidence_path,
                )
            )
            continue
        evidence_bytes += opened.initial.st_size
        if evidence_bytes > context.limits.max_license_evidence_bytes:
            _close_regular(opened)
            findings.append(
                AdmissionFinding(
                    code="license_evidence:shape_mismatch",
                    detail="license evidence exceeds max_license_evidence_bytes",
                    evidence_path=evidence_path,
                )
            )
            continue
        if opened.initial.st_size > context.limits.max_manifest_bytes:
            _close_regular(opened)
            findings.append(
                AdmissionFinding(
                    code="license_evidence:shape_mismatch",
                    detail="license evidence exceeds max_manifest_bytes",
                    evidence_path=evidence_path,
                )
            )
            continue
        artifact_bytes = _read_opened(opened)
        unchanged = _close_regular(opened)
        if artifact_bytes is None:
            findings.append(
                AdmissionFinding(
                    code="license_evidence:missing_file",
                    detail="declared license artifact is unreadable",
                    evidence_path=evidence_path,
                )
            )
            continue
        if not unchanged:
            findings.append(
                AdmissionFinding(
                    code="license_evidence:missing_file",
                    detail="declared license artifact changed during validation",
                    evidence_path=evidence_path,
                )
            )
            continue
        current = _digest_bytes(artifact_bytes)
        if artifact.path.name == "README.md":
            # An edited README is not a refusal: curation reads its licence as it is
            # now, and the digest read here is what the report carries forward.
            context.readme_digests[evidence_path] = current
        elif current != artifact.digest:
            findings.append(
                AdmissionFinding(
                    code="license_evidence:digest_mismatch",
                    detail="license bytes differ from the receipt",
                    evidence_path=evidence_path,
                )
            )
    return findings


def _validate_source_inventory(
    context: _ValidationContext,
) -> list[AdmissionFinding]:
    findings: list[AdmissionFinding] = []
    source_bytes = 0
    source_rows = 0
    decoded_source_bytes = 0
    for artifact in context.receipt.source_inventory.artifacts:
        logical = artifact.path
        evidence_path = logical.as_posix()
        opened = (
            _open_regular_at(context.root_fd, logical)
            if logical.is_relative_to(context.definition.dataset_root)
            else None
        )
        if opened is None:
            findings.append(
                AdmissionFinding(
                    code="source_inventory:missing",
                    detail="declared source artifact is unavailable",
                    evidence_path=evidence_path,
                )
            )
            continue
        source_bytes += opened.initial.st_size
        if (
            artifact.size_bytes > context.limits.max_source_validation_bytes
            or opened.initial.st_size > context.limits.max_source_validation_bytes
            or source_bytes > context.limits.max_source_validation_bytes
        ):
            _close_regular(opened)
            findings.append(
                AdmissionFinding(
                    code="source_inventory:shape_mismatch",
                    detail="source inventory exceeds max_source_validation_bytes",
                    evidence_path=evidence_path,
                )
            )
            continue
        artifact_bytes = _read_opened(opened)
        if artifact_bytes is None:
            _close_regular(opened)
            findings.append(
                AdmissionFinding(
                    code="source_inventory:missing",
                    detail="declared source artifact is unreadable",
                    evidence_path=evidence_path,
                )
            )
            continue
        if (
            _digest_bytes(artifact_bytes) != artifact.digest
            or len(artifact_bytes) != artifact.size_bytes
        ):
            findings.append(
                AdmissionFinding(
                    code="source_inventory:digest_mismatch",
                    detail="source bytes or size differ from the receipt",
                    evidence_path=evidence_path,
                )
            )
        is_parquet = (
            isinstance(artifact, RowSourceArtifact)
            and artifact.media_type == "application/vnd.apache.parquet"
        )
        is_jsonl = isinstance(artifact, RowSourceArtifact) and (
            artifact.media_type in {"application/x-ndjson", "application/jsonl"}
        )
        rows: Iterator[dict[str, object]] | list[dict[str, object]] | None = None
        if is_parquet:
            del artifact_bytes
            try:
                rows = _parquet_rows(
                    opened,
                    max_decoded_bytes=context.limits.max_source_validation_bytes,
                )
            except _ParquetResourceError:
                findings.append(
                    AdmissionFinding(
                        code="source_inventory:shape_mismatch",
                        detail="Parquet validation exceeded DuckDB resource limits",
                        evidence_path=evidence_path,
                    )
                )
                if not _close_regular(opened):
                    findings.append(
                        AdmissionFinding(
                            code="source_inventory:missing",
                            detail=(
                                "declared source artifact changed during validation"
                            ),
                            evidence_path=evidence_path,
                        )
                    )
                continue
        elif is_jsonl:
            rows = _jsonl_rows(artifact_bytes)
        if isinstance(artifact, OpaqueSourceArtifact):
            unchanged = _close_regular(opened)
            if not unchanged:
                findings.append(
                    AdmissionFinding(
                        code="source_inventory:missing",
                        detail="declared source artifact changed during validation",
                        evidence_path=evidence_path,
                    )
                )
                continue
            member_key = (artifact.path, artifact.digest)
            if member_key in context.source_members:
                findings.append(
                    AdmissionFinding(
                        code="source_inventory:shape_mismatch",
                        detail="source artifact has duplicate member identity",
                        evidence_path=evidence_path,
                    )
                )
            else:
                context.source_members[member_key] = None
            continue
        if not (is_parquet or is_jsonl):
            _close_regular(opened)
            findings.append(
                AdmissionFinding(
                    code="source_inventory:shape_mismatch",
                    detail="declared row member format is unsupported",
                    evidence_path=evidence_path,
                )
            )
            continue
        if rows is None:
            _close_regular(opened)
            findings.append(
                AdmissionFinding(
                    code="source_inventory:shape_mismatch",
                    detail="source row format is unreadable",
                    evidence_path=evidence_path,
                )
            )
            continue
        row_count = 0
        actual_columns: tuple[str, ...] | None = None
        consistent_columns = True
        staged_fields: dict[str, str] = {}
        staged_members: dict[tuple[PurePosixPath, str], _SourceMember] = {}
        aborted = False
        try:
            for row in rows:
                if is_parquet:
                    source_rows += 1
                    if (
                        context.limits.max_tasks is not None
                        and source_rows > context.limits.max_tasks
                    ):
                        findings.append(
                            AdmissionFinding(
                                code="source_inventory:shape_mismatch",
                                detail="source rows exceed max_tasks",
                                evidence_path=evidence_path,
                            )
                        )
                        aborted = True
                        break
                    try:
                        row_bytes = len(_canonical_source_bytes(row))
                    except (TypeError, ValueError):
                        row_bytes = context.limits.max_source_validation_bytes + 1
                    decoded_source_bytes += row_bytes
                    if (
                        decoded_source_bytes
                        > context.limits.max_source_validation_bytes
                    ):
                        findings.append(
                            AdmissionFinding(
                                code="source_inventory:shape_mismatch",
                                detail=(
                                    "decoded source rows exceed "
                                    "max_source_validation_bytes"
                                ),
                                evidence_path=evidence_path,
                            )
                        )
                        aborted = True
                        break
                row_count += 1
                columns = tuple(row)
                if actual_columns is None:
                    actual_columns = columns
                elif columns != actual_columns:
                    consistent_columns = False
                for source_field in row:
                    staged_fields.setdefault(source_field, evidence_path)
                member_identity = _source_member_identity(artifact, row)
                if member_identity is None:
                    findings.append(
                        AdmissionFinding(
                            code="source_inventory:shape_mismatch",
                            detail="source member identity cannot be canonicalized",
                            evidence_path=evidence_path,
                        )
                    )
                    continue
                member_key = (artifact.path, member_identity)
                if member_key in context.source_members or member_key in staged_members:
                    findings.append(
                        AdmissionFinding(
                            code="source_inventory:shape_mismatch",
                            detail="source artifact has duplicate member identity",
                            evidence_path=evidence_path,
                        )
                    )
                    continue
                staged_members[member_key] = _source_member_summary(context, row)
        except _ParquetReadError:
            findings.append(
                AdmissionFinding(
                    code="source_inventory:shape_mismatch",
                    detail="source row format is unreadable",
                    evidence_path=evidence_path,
                )
            )
            aborted = True
        except _ParquetResourceError:
            findings.append(
                AdmissionFinding(
                    code="source_inventory:shape_mismatch",
                    detail="Parquet validation exceeded DuckDB resource limits",
                    evidence_path=evidence_path,
                )
            )
            aborted = True
        finally:
            close_rows = getattr(rows, "close", None)
            if close_rows is not None:
                close_rows()
        if not _close_regular(opened):
            findings.append(
                AdmissionFinding(
                    code="source_inventory:missing",
                    detail="declared source artifact changed during validation",
                    evidence_path=evidence_path,
                )
            )
            continue
        if aborted:
            continue
        if artifact.tabular is not None:
            expected_columns = artifact.tabular.columns
            if (
                row_count != artifact.tabular.row_count
                or (actual_columns or ()) != expected_columns
                or not consistent_columns
            ):
                findings.append(
                    AdmissionFinding(
                        code="source_inventory:shape_mismatch",
                        detail="source row or column shape differs from the receipt",
                        evidence_path=evidence_path,
                    )
                )
        context.source_fields.update(staged_fields)
        context.source_members.update(staged_members)
    return findings


def _validate_conversion_contract(
    context: _ValidationContext,
) -> list[AdmissionFinding]:
    accounted = {
        disposition.source for disposition in context.receipt.conversion_contract.fields
    }
    return [
        AdmissionFinding(
            code="conversion_contract:unaccounted_field",
            detail="source field has no disposition",
            evidence_path=evidence_path,
        )
        for source_field, evidence_path in context.source_fields.items()
        if source_field not in accounted
    ]


def _conversion_finding(detail: str, evidence_path: str) -> AdmissionFinding:
    return AdmissionFinding(
        code="conversion_index:coverage_mismatch",
        detail=detail,
        evidence_path=evidence_path,
    )


def _covered_source_digest(
    context: _ValidationContext, row: dict[str, object]
) -> str | None:
    covered = {
        disposition.source: row[disposition.source]
        for disposition in context.receipt.conversion_contract.fields
        if disposition.disposition != "omitted" and disposition.source in row
    }
    try:
        return _digest_bytes(_canonical_source_bytes(covered))
    except (TypeError, ValueError):
        return None


def _validate_conversion_reference(
    context: _ValidationContext,
    task_root: PurePosixPath,
    reference: _ConversionOutputReference,
    kind: str,
    index_path: str,
) -> AdmissionFinding | None:
    candidate = (
        _read_regular(context.root_fd, reference.path)
        if reference.path.is_relative_to(task_root)
        else None
    )
    matches = candidate is not None and _digest_bytes(candidate) == reference.digest
    if matches:
        return None
    return _conversion_finding(
        f"{kind} digest does not match the task mapping",
        index_path,
    )


def _validate_conversion_index(
    context: _ValidationContext,
) -> list[AdmissionFinding]:
    logical = context.receipt.conversion_index.path
    index_path = logical.as_posix()
    index_bytes = (
        _read_regular(context.root_fd, logical)
        if logical.is_relative_to(context.definition.dataset_root)
        else None
    )
    if index_bytes is None:
        return [_conversion_finding("conversion index is unavailable", index_path)]
    findings: list[AdmissionFinding] = []
    if _digest_bytes(index_bytes) != context.receipt.conversion_index.digest:
        findings.append(
            _conversion_finding("conversion index digest differs", index_path)
        )
    rows: list[_ConversionIndexRow] = []
    malformed = False
    for raw_line in index_bytes.splitlines():
        if not raw_line:
            malformed = True
            continue
        try:
            rows.append(_ConversionIndexRow.model_validate_json(raw_line))
        except ValidationError:
            malformed = True
    if malformed:
        findings.append(
            _conversion_finding("conversion index has malformed JSONL", index_path)
        )
    context.conversion_rows.extend(rows)
    sort_keys = [
        (
            row.source_artifact.as_posix(),
            row.source_identity,
            row.harbor_name,
        )
        for row in rows
    ]
    if sort_keys != sorted(sort_keys):
        findings.append(
            _conversion_finding("conversion index rows are not sorted", index_path)
        )
    if len(sort_keys) != len(set(sort_keys)):
        findings.append(
            _conversion_finding(
                "conversion index has a duplicate source/task mapping", index_path
            )
        )
    task_identities = {row.harbor_name for row in rows}
    if len(task_identities) != len(rows):
        findings.append(
            _conversion_finding(
                "conversion index has a duplicate task identity", index_path
            )
        )
    source_identities = {(row.source_artifact, row.source_identity) for row in rows}
    if len(source_identities) != context.receipt.conversion_index.source_identity_count:
        findings.append(
            _conversion_finding(
                "conversion index source identity count differs", index_path
            )
        )
    if source_identities != set(context.source_members):
        findings.append(
            _conversion_finding(
                "conversion index omits a declared source member", index_path
            )
        )
    if (
        len(task_identities) != context.receipt.conversion_index.task_identity_count
        or len(task_identities) != context.receipt.output_inventory.task_count
    ):
        findings.append(
            _conversion_finding(
                "conversion index task identity count differs", index_path
            )
        )
    for row in rows:
        source_key = (row.source_artifact, row.source_identity)
        if source_key not in context.source_members:
            findings.append(
                _conversion_finding(
                    "source identity is not inventoried",
                    index_path,
                )
            )
            continue
        source_member = context.source_members[source_key]
        expected_digest = (
            row.source_identity
            if source_member is None
            else source_member.source_values_digest
        )
        if expected_digest != row.source_values_digest:
            findings.append(
                _conversion_finding(
                    "source values digest differs",
                    index_path,
                )
            )
        for disposition, references in (
            ("task_file", row.task_files),
            ("grader_only", row.grader_only),
        ):
            expected_fields = (
                set()
                if source_member is None
                else set(getattr(source_member, f"{disposition}_fields"))
            )
            referenced_fields = {reference.source_field for reference in references}
            if expected_fields != referenced_fields:
                findings.append(
                    _conversion_finding(
                        f"{disposition} field output mapping is incomplete",
                        index_path,
                    )
                )
    return findings


def _output_finding(
    detail: str,
    evidence_path: str,
    *,
    required: bool = False,
    limit: bool = False,
) -> AdmissionFinding:
    """One output-inventory finding; `limit` marks an import limit, not a count."""
    if required:
        code = "output_inventory:required_file_missing"
    elif limit:
        code = "output_inventory:limit_exceeded"
    else:
        code = "output_inventory:task_count_mismatch"
    return AdmissionFinding(code=code, detail=detail, evidence_path=evidence_path)


def _task_identity_set_digest(task_identities: set[str]) -> str:
    encoded = (
        json.dumps(
            sorted(task_identities),
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        + b"\n"
    )
    return _digest_bytes(encoded)


def _task_tree_set_digest(task_trees: dict[str, str]) -> str:
    encoded = (
        json.dumps(
            [
                {"digest": task_trees[identity], "identity": identity}
                for identity in sorted(task_trees)
            ],
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        + b"\n"
    )
    return _digest_bytes(encoded)


def _conversion_mapping_digest(rows: list[_ConversionIndexRow]) -> str:
    encoded = (
        json.dumps(
            [
                row.model_dump(mode="json")
                for row in sorted(rows, key=lambda row: row.harbor_name)
            ],
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        + b"\n"
    )
    return _digest_bytes(encoded)


def _manifest_task_identities(
    manifest_bytes: bytes,
) -> tuple[list[str], bool]:
    try:
        document = tomllib.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return [], False
    tasks = document.get("tasks")
    if not isinstance(tasks, list):
        return [], False
    identities: list[str] = []
    for task in tasks:
        name = task.get("name") if isinstance(task, dict) else None
        if not isinstance(name, str) or not name:
            return [], False
        identities.append(name)
    return identities, True


def _task_directory_map(task_identities: set[str]) -> dict[str, str] | None:
    """Map each `namespace/directory` identity to its directory, or None if unsafe."""
    mapping: dict[str, str] = {}
    directories: set[str] = set()
    for identity in task_identities:
        parts = identity.split("/")
        if len(parts) != 2 or any(part in {"", ".", ".."} for part in parts):
            return None
        directory = parts[1]
        if directory in directories:
            return None
        directories.add(directory)
        mapping[identity] = directory
    return mapping


def _task_index_records(
    task_index_bytes: bytes,
) -> tuple[list[dict[str, object]], bool]:
    try:
        document = json.loads(task_index_bytes)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return [], False
    if isinstance(document, dict):
        document = document.get("tasks")
    if not isinstance(document, list):
        return [], False
    rows: list[dict[str, object]] = []
    for item in document:
        if not isinstance(item, dict):
            return [], False
        name = item.get("name")
        source_task_id = item.get("source_task_id")
        instruction = item.get("instruction")
        environment_subtype = item.get("environment_subtype")
        if not all(
            isinstance(value, str) and value
            for value in (
                name,
                source_task_id,
                instruction,
                environment_subtype,
            )
        ):
            return [], False
        rows.append(item)
    return rows, True


def _directory_names(
    root_fd: int, logical: PurePosixPath
) -> tuple[set[str], bool] | None:
    directory_fd = _open_directory_at(root_fd, logical)
    if directory_fd is None:
        return None
    names: set[str] = set()
    unsafe = False
    try:
        for name in os.listdir(directory_fd):
            _stop_if_asked()
            entry = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            if stat.S_ISLNK(entry.st_mode):
                unsafe = True
            elif stat.S_ISDIR(entry.st_mode):
                names.add(name)
            elif not stat.S_ISREG(entry.st_mode):
                unsafe = True
    except OSError:
        return None
    finally:
        os.close(directory_fd)
    return names, unsafe


def _directory_resources(
    root_fd: int, logical: PurePosixPath
) -> tuple[str, int, int] | None:
    initial_fd = _open_directory_at(root_fd, logical)
    if initial_fd is None:
        return None
    logical_bytes = 0
    max_file_bytes = 0
    file_digests: list[dict[str, str]] = []
    pending = [(initial_fd, PurePosixPath())]
    try:
        while pending:
            directory_fd, relative_directory = pending.pop()
            try:
                for name in os.listdir(directory_fd):
                    # Per entry, not only per read chunk: a zero-byte file has none.
                    _stop_if_asked()
                    entry = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                    if stat.S_ISLNK(entry.st_mode):
                        return None
                    if stat.S_ISDIR(entry.st_mode):
                        child_fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=directory_fd)
                        try:
                            child_stat = os.fstat(child_fd)
                        except OSError:
                            os.close(child_fd)
                            raise
                        if _stat_identity(entry) != _stat_identity(child_stat):
                            os.close(child_fd)
                            return None
                        pending.append((child_fd, relative_directory / name))
                    elif stat.S_ISREG(entry.st_mode):
                        file_fd = os.open(name, _FILE_FLAGS, dir_fd=directory_fd)
                        try:
                            opened = os.fstat(file_fd)
                            digest = hashlib.sha256()
                            bytes_read = 0
                            while chunk := os.read(file_fd, 1024 * 1024):
                                _stop_if_asked()
                                digest.update(chunk)
                                bytes_read += len(chunk)
                            final_fd = os.fstat(file_fd)
                            final = os.stat(
                                name,
                                dir_fd=directory_fd,
                                follow_symlinks=False,
                            )
                        finally:
                            os.close(file_fd)
                        if (
                            not (
                                _stat_identity(entry)
                                == _stat_identity(opened)
                                == _stat_identity(final_fd)
                                == _stat_identity(final)
                            )
                            or bytes_read != entry.st_size
                        ):
                            return None
                        file_digests.append(
                            {
                                "digest": f"sha256:{digest.hexdigest()}",
                                "path": (relative_directory / name).as_posix(),
                            }
                        )
                        logical_bytes += entry.st_size
                        max_file_bytes = max(max_file_bytes, entry.st_size)
                    else:
                        return None
            finally:
                os.close(directory_fd)
    except (OSError, UnicodeError):
        return None
    finally:
        for directory_fd, _ in pending:
            os.close(directory_fd)
    return _tree_digest_from_file_digests(file_digests), logical_bytes, max_file_bytes


def _tree_digest_from_file_digests(file_digests: list[dict[str, str]]) -> str:
    """`tree_digest()`'s aggregate, from a `{"digest", "path"}` list already
    in hand -- the exact construction `bin/build-admission-receipt` uses.
    """
    tree_bytes = (
        json.dumps(
            sorted(file_digests, key=lambda item: item["path"]),
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        + b"\n"
    )
    return _digest_bytes(tree_bytes)


#: Sidecar `bin/build-admission-receipt` writes beside `admission.json` (254-D):
#: one JSONL row per task, fixed by convention, not receipt-declared.
_TASK_TREE_MANIFESTS_PATH = PurePosixPath("_work/task-tree-manifests.jsonl")

#: Canonical JSON sorts keys, so `harbor_name` sits after `files`; a bounded line
#: is scanned for it without materialising the whole row.
_MANIFEST_HARBOR_NAME = re.compile(rb'"harbor_name":("(?:[^"\\]|\\.)*")')


@dataclass(slots=True)
class _TaskTreeManifestIndex:
    """Where each task's sidecar row lives: O(tasks) offsets, never the file's bytes.
    `identity` pins the file so a row read later is refused if the sidecar changed."""

    logical: PurePosixPath
    identity: tuple[int, ...] | None
    offsets: dict[str, tuple[int, int]]
    duplicates: set[str]
    oversized: int
    unreadable: bool
    wanted: frozenset[str]
    over_budget: bool = False


def _index_task_tree_manifests(
    context: _ValidationContext, wanted: frozenset[str]
) -> _TaskTreeManifestIndex:
    """One chunked pass recording (offset, length) for `wanted` harbor_names only,
    bounding memory by the receipt's task count; an empty `wanted` opens nothing."""
    logical = context.definition.dataset_root / _TASK_TREE_MANIFESTS_PATH
    index = _TaskTreeManifestIndex(logical, None, {}, set(), 0, False, wanted)
    if not wanted:
        return index
    opened = _open_regular_at(context.root_fd, logical)
    if opened is None:
        return index
    limit = context.limits.max_task_tree_manifest_line_bytes
    budget = context.limits.max_task_tree_manifest_bytes
    pending = bytearray()
    line_start = 0
    scanned = 0
    skipping = False
    try:
        os.lseek(opened.fd, 0, os.SEEK_SET)
        while chunk := os.read(opened.fd, 1024 * 1024):
            _stop_if_asked(opened)
            scanned += len(chunk)
            if scanned > budget:
                # Aggregate ceiling: millions of short rows must fail fast, not
                # grow the index or read to EOF.
                index.over_budget = True
                pending.clear()
                break
            pending += chunk
            while True:
                newline = pending.find(b"\n")
                if newline < 0:
                    if len(pending) > limit and not skipping:
                        skipping = True
                        index.oversized += 1
                    if skipping:
                        line_start += len(pending)
                        pending.clear()
                    break
                line = bytes(pending[:newline])
                del pending[: newline + 1]
                if skipping:
                    skipping = False
                elif line and len(line) <= limit:
                    _record_manifest_row(index, line, line_start)
                elif line:
                    index.oversized += 1
                line_start += newline + 1
    except OSError:
        index.unreadable = True
    if pending and not skipping and len(pending) <= limit:
        _record_manifest_row(index, bytes(pending), line_start)
    if not _close_regular(opened):
        index.unreadable = True
    index.identity = _stat_identity(opened.initial)
    return index


def _record_manifest_row(
    index: _TaskTreeManifestIndex, line: bytes, start: int
) -> None:
    match = _MANIFEST_HARBOR_NAME.search(line)
    if match is None:
        return
    try:
        name = json.loads(match.group(1).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return
    if not isinstance(name, str) or name not in index.wanted:
        return
    if name in index.offsets:
        index.duplicates.add(name)
        return
    index.offsets[name] = (start, len(line) + 1)


def _task_tree_manifest_line(
    context: _ValidationContext, index: _TaskTreeManifestIndex, name: str
) -> bytes | None:
    """That task's raw sidecar line plus its newline, re-read by offset from the
    same unchanged file; None when the sidecar moved, shrank, or changed under us."""
    offset, length = index.offsets[name]
    opened = _open_regular_at(context.root_fd, index.logical)
    if opened is None:
        return None
    try:
        if _stat_identity(opened.initial) != index.identity:
            return None
        raw = os.pread(opened.fd, length, offset)
    except OSError:
        return None
    finally:
        unchanged = _close_regular(opened)
    return raw if unchanged and len(raw) == length else None


def _stat_regular_at(root_fd: int, logical: PurePosixPath) -> os.stat_result | None:
    """A regular file's current lstat via the safe per-component open; None for a
    missing path, a symlink, or anything that is not a regular file."""
    opened = _open_regular_at(root_fd, logical)
    if opened is None:
        return None
    # A file replaced or written between the open and this close is not the
    # file whose stat we would return: refuse it.
    return opened.initial if _close_regular(opened) else None


def _digest_regular_streaming(
    root_fd: int, logical: PurePosixPath, max_bytes: int
) -> str | None:
    """sha256 of a regular file hashed in 1 MiB chunks -- never the whole file in
    memory; None on a symlink, an oversized file, or a file that changed mid-read."""
    opened = _open_regular_at(root_fd, logical)
    if opened is None:
        return None
    if opened.initial.st_size > max_bytes:
        _close_regular(opened)
        return None
    hasher = hashlib.sha256()
    try:
        os.lseek(opened.fd, 0, os.SEEK_SET)
        while chunk := os.read(opened.fd, 1024 * 1024):
            _stop_if_asked(opened)
            hasher.update(chunk)
    except OSError:
        _close_regular(opened)
        return None
    if not _close_regular(opened):
        return None
    return f"sha256:{hasher.hexdigest()}"


def _task_tree_stat_index(
    root_fd: int, logical: PurePosixPath
) -> dict[str, os.stat_result] | None:
    """Every regular file's stat under a task tree by task-relative path, no
    content; None on any symlink or special member (same refusal as a full hash)."""
    initial_fd = _open_directory_at(root_fd, logical)
    if initial_fd is None:
        return None
    index: dict[str, os.stat_result] = {}
    pending = [(initial_fd, PurePosixPath())]
    try:
        while pending:
            directory_fd, relative_directory = pending.pop()
            try:
                for name in os.listdir(directory_fd):
                    _stop_if_asked()
                    entry = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                    if stat.S_ISLNK(entry.st_mode):
                        return None
                    if stat.S_ISDIR(entry.st_mode):
                        child_fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=directory_fd)
                        try:
                            child_stat = os.fstat(child_fd)
                        except OSError:
                            os.close(child_fd)
                            raise
                        if _stat_identity(entry) != _stat_identity(child_stat):
                            os.close(child_fd)
                            return None
                        pending.append((child_fd, relative_directory / name))
                    elif stat.S_ISREG(entry.st_mode):
                        index[(relative_directory / name).as_posix()] = entry
                    else:
                        return None
            finally:
                os.close(directory_fd)
    except OSError:
        return None
    finally:
        for directory_fd, _ in pending:
            os.close(directory_fd)
    return index


def _spot_check_sample(
    files: tuple[_TaskTreeManifestFile, ...], count: int, seed: str
) -> list[_TaskTreeManifestFile]:
    """Up to `count` files, deterministic for one `seed` (the task's declared tree
    digest): a real content change resamples rather than repeating one pick."""
    if count <= 0 or not files:
        return []
    ranked = sorted(
        files,
        key=lambda f: hashlib.sha256(f"{seed}:{f.path.as_posix()}".encode()).digest(),
    )
    return ranked[:count]


def _task_tree_resources(
    context: _ValidationContext,
    task_logical: PurePosixPath,
    task_conversion_row: _ConversionIndexRow | None,
    manifests: _TaskTreeManifestIndex,
    task_index_path: str,
) -> tuple[list[AdmissionFinding], tuple[int, int] | None]:
    """A task's findings and `(logical_bytes, max_file_bytes)`: by declared manifest
    plus stat identity (254-D) when the receipt names one, else a full re-hash."""
    manifest_digest = (
        None
        if task_conversion_row is None
        else task_conversion_row.task_tree_manifest_digest
    )
    if manifest_digest is None:
        resources = _directory_resources(context.root_fd, task_logical)
        if resources is None:
            return [
                _output_finding("task directory is not a regular tree", task_index_path)
            ], None
        tree_digest, task_bytes, max_file_bytes = resources
        findings: list[AdmissionFinding] = []
        if (
            task_conversion_row is not None
            and tree_digest != task_conversion_row.task_tree_digest
        ):
            findings.append(
                _conversion_finding(
                    "task tree digest differs",
                    context.receipt.conversion_index.path.as_posix(),
                )
            )
        return findings, (task_bytes, max_file_bytes)
    assert task_conversion_row is not None
    evidence_path = context.receipt.conversion_index.path.as_posix()
    name = task_conversion_row.harbor_name
    if name in manifests.duplicates:
        return [
            _conversion_finding("task tree manifest has duplicate rows", evidence_path)
        ], None
    if name not in manifests.offsets:
        return [
            _conversion_finding("task tree manifest is unavailable", evidence_path)
        ], None
    raw_line = _task_tree_manifest_line(context, manifests, name)
    if raw_line is None:
        return [
            _conversion_finding(
                "task tree manifest changed during validation", evidence_path
            )
        ], None
    if _digest_bytes(raw_line) != manifest_digest:
        return [
            _conversion_finding("task tree manifest digest differs", evidence_path)
        ], None
    try:
        row = _TaskTreeManifestRow.model_validate_json(raw_line)
    except ValidationError:
        return [
            _conversion_finding("task tree manifest row is malformed", evidence_path)
        ], None
    if (
        row.harbor_name != task_conversion_row.harbor_name
        or row.source_task_id != task_conversion_row.source_task_id
    ):
        return [
            _conversion_finding(
                "task tree manifest names a different task", evidence_path
            )
        ], None
    declared_paths = {f.path.as_posix() for f in row.files}
    if len(declared_paths) != len(row.files):
        return [
            _conversion_finding("task tree manifest repeats a path", evidence_path)
        ], None
    reconstructed = _tree_digest_from_file_digests(
        [{"digest": f.digest, "path": f.path.as_posix()} for f in row.files]
    )
    if reconstructed != task_conversion_row.task_tree_digest:
        return [
            _conversion_finding(
                "task tree manifest disagrees with its own tree digest", evidence_path
            )
        ], None
    stat_index = _task_tree_stat_index(context.root_fd, task_logical)
    if stat_index is None:
        return [
            _output_finding("task directory is not a regular tree", task_index_path)
        ], None
    if set(stat_index) != declared_paths:
        return [
            _conversion_finding(
                "task tree manifest disagrees with the tree's files", evidence_path
            )
        ], None
    max_file_bytes = context.limits.max_file_bytes
    hashed: set[str] = set()
    checked: dict[str, tuple[int, ...]] = {}
    for f in row.files:
        changed = _conversion_finding(
            f"task tree file changed since the receipt: {f.path.as_posix()}",
            evidence_path,
        )
        # Fresh stat at comparison time, never the walk's snapshot: an edit
        # between the walk and this check is caught here.
        member = _stat_regular_at(context.root_fd, task_logical / f.path)
        if member is None or member.st_size != f.size:
            return [changed], None
        checked[f.path.as_posix()] = _stat_identity(member)
        if member.st_mtime_ns != f.mtime_ns or member.st_ctime_ns != f.ctime_ns:
            # A copied or restored checkout carries new timestamps for identical
            # bytes: hash just that file instead of refusing the whole task.
            actual = _digest_regular_streaming(
                context.root_fd, task_logical / f.path, max_file_bytes
            )
            if actual != f.digest:
                return [changed], None
            hashed.add(f.path.as_posix())
    sample = _spot_check_sample(
        row.files,
        context.limits.tree_content_spot_check_files,
        task_conversion_row.task_tree_digest,
    )
    for f in sample:
        if f.path.as_posix() in hashed:
            continue
        actual = _digest_regular_streaming(
            context.root_fd, task_logical / f.path, max_file_bytes
        )
        if actual != f.digest:
            return [
                _conversion_finding(
                    f"spot check failed for {f.path.as_posix()}", evidence_path
                )
            ], None
    final_index = _task_tree_stat_index(context.root_fd, task_logical)
    if final_index is None or set(final_index) != declared_paths:
        return [
            _conversion_finding(
                "task tree membership changed during validation", evidence_path
            )
        ], None
    # Every file must still be the exact inode/size/timestamps it was when it was
    # checked: an edit after a file's own check, before this walk, is refused.
    for path, final_stat in final_index.items():
        if _stat_identity(final_stat) != checked.get(path):
            return [
                _conversion_finding(
                    f"task tree file changed during validation: {path}", evidence_path
                )
            ], None
    task_bytes = sum(f.size for f in row.files)
    largest = max((f.size for f in row.files), default=0)
    return [], (task_bytes, largest)


def _validate_output_inventory(
    context: _ValidationContext,
) -> list[AdmissionFinding]:
    findings: list[AdmissionFinding] = []
    manifest_logical = context.receipt.identity.manifest_path
    task_index_logical = context.receipt.identity.task_index_path
    manifest_path = manifest_logical.as_posix()
    task_index_path = task_index_logical.as_posix()
    manifest_bytes = _read_regular(context.root_fd, manifest_logical)
    task_index_bytes = _read_regular(context.root_fd, task_index_logical)
    manifest_identities: list[str] = []
    if manifest_bytes is None:
        findings.append(_output_finding("manifest is unavailable", manifest_path))
    else:
        if (
            _digest_bytes(manifest_bytes)
            != context.receipt.output_inventory.manifest_digest
        ):
            findings.append(_output_finding("manifest digest differs", manifest_path))
        manifest_identities, valid_manifest = _manifest_task_identities(manifest_bytes)
        if not valid_manifest:
            findings.append(
                _output_finding("manifest task inventory is malformed", manifest_path)
            )
    task_index_rows: list[dict[str, object]] = []
    if task_index_bytes is None:
        findings.append(_output_finding("task_index is unavailable", task_index_path))
    else:
        if (
            _digest_bytes(task_index_bytes)
            != context.receipt.output_inventory.task_index_digest
        ):
            findings.append(
                _output_finding("task_index digest differs", task_index_path)
            )
        task_index_rows, valid_task_index = _task_index_records(task_index_bytes)
        if not valid_task_index:
            findings.append(
                _output_finding(
                    "task_index task inventory is malformed", task_index_path
                )
            )
    indexed_identities = {str(row["name"]) for row in task_index_rows}
    context.task_identities.update(indexed_identities)
    indexed_subtypes = {str(row["environment_subtype"]) for row in task_index_rows}
    declared_subtypes = set(context.receipt.output_inventory.environment_subtypes)
    if indexed_subtypes != declared_subtypes or len(declared_subtypes) != len(
        context.receipt.output_inventory.environment_subtypes
    ):
        findings.append(
            _output_finding(
                "task_index subtype set differs from the receipt",
                task_index_path,
            )
        )
    converted_identities = {row.harbor_name for row in context.conversion_rows}
    manifested_identities = set(manifest_identities)
    exact_identity_sets = (
        manifested_identities == indexed_identities == converted_identities
    )
    if not exact_identity_sets:
        findings.append(
            _output_finding(
                "manifest, task_index, and conversion identity sets differ",
                task_index_path,
            )
        )
    directory_map = _task_directory_map(manifested_identities)
    if directory_map is None:
        findings.append(
            _output_finding(
                "task identities do not map one-to-one to directories",
                manifest_path,
            )
        )
    directory_identities: set[str] = set()
    unsafe_directory_entry = False
    directory_names = _directory_names(context.root_fd, context.definition.tasks_path)
    if directory_names is None:
        unsafe_directory_entry = True
    else:
        directory_identities, unsafe_directory_entry = directory_names
    expected_directories = (
        set() if directory_map is None else set(directory_map.values())
    )
    if unsafe_directory_entry or directory_identities != expected_directories:
        findings.append(
            _output_finding(
                "task directory identity set differs from the manifest",
                manifest_path,
            )
        )
    counts = (
        len(manifest_identities),
        len(task_index_rows),
        len(indexed_identities),
        context.receipt.output_inventory.task_count,
        context.definition.task_count,
    )
    if len(set(counts)) != 1:
        findings.append(_output_finding("output task counts differ", task_index_path))
    if (
        _task_identity_set_digest(indexed_identities)
        != context.receipt.output_inventory.task_identity_digest
    ):
        findings.append(
            _output_finding("task identity digest differs", task_index_path)
        )
    if (
        context.limits.max_tasks is not None
        and len(manifest_identities) > context.limits.max_tasks
    ):
        findings.append(
            _output_finding("output exceeds max_tasks", manifest_path, limit=True)
        )
    index_by_name = {str(row["name"]): row for row in task_index_rows}
    for conversion_row in context.conversion_rows:
        indexed = index_by_name.get(conversion_row.harbor_name)
        if indexed is None:
            continue
        instruction = str(indexed["instruction"]).encode("utf-8")
        if (
            indexed["source_task_id"] != conversion_row.source_task_id
            or _digest_bytes(instruction) != conversion_row.instruction_digest
        ):
            findings.append(
                _conversion_finding(
                    "task index mapping differs from the conversion index",
                    task_index_path,
                )
            )
        task_directory = (
            None
            if not exact_identity_sets or directory_map is None
            else directory_map.get(conversion_row.harbor_name)
        )
        if task_directory is None:
            continue
        task_root = context.definition.tasks_path / task_directory
        instruction_file = _read_task_instruction(context.root_fd, task_root)
        if (
            instruction_file is None
            or _digest_bytes(instruction_file) != conversion_row.instruction_digest
        ):
            findings.append(
                _conversion_finding(
                    "instruction digest differs",
                    context.receipt.conversion_index.path.as_posix(),
                )
            )
        for kind, references in (
            ("task_files", conversion_row.task_files),
            ("grader_only", conversion_row.grader_only),
        ):
            findings.extend(
                finding
                for reference in references
                if (
                    finding := _validate_conversion_reference(
                        context,
                        task_root,
                        reference,
                        kind,
                        context.receipt.conversion_index.path.as_posix(),
                    )
                )
                is not None
            )
    conversion_by_name = {row.harbor_name: row for row in context.conversion_rows}
    manifest_names = frozenset(
        row.harbor_name
        for row in context.conversion_rows
        if row.task_tree_manifest_digest is not None
    )
    task_tree_manifests = _index_task_tree_manifests(context, manifest_names)
    if task_tree_manifests.unreadable:
        findings.append(
            _conversion_finding(
                "task tree manifest is unreadable or changed during validation",
                context.receipt.conversion_index.path.as_posix(),
            )
        )
    if task_tree_manifests.over_budget:
        findings.append(
            _conversion_finding(
                "task tree manifest exceeds max_task_tree_manifest_bytes",
                context.receipt.conversion_index.path.as_posix(),
            )
        )
    if task_tree_manifests.oversized:
        findings.append(
            _conversion_finding(
                "task tree manifest has a row over max_task_tree_manifest_line_bytes",
                context.receipt.conversion_index.path.as_posix(),
            )
        )
    job_bytes = 0
    verifier_modes: set[str] = set()
    verifier_inventory_valid = True
    for task_identity in sorted(manifested_identities | indexed_identities):
        task_directory = (
            None if directory_map is None else directory_map.get(task_identity)
        )
        if task_directory is None:
            continue
        task_logical = context.definition.tasks_path / task_directory
        task_fd = _open_directory_at(context.root_fd, task_logical)
        if task_fd is None:
            findings.append(
                _output_finding(
                    "task directory is unavailable",
                    task_index_path,
                )
            )
            continue
        os.close(task_fd)
        for required in context.receipt.output_inventory.required_task_files:
            required_logical = task_logical / required
            if not _regular_exists(context.root_fd, required_logical):
                findings.append(
                    _output_finding(
                        "required task file is unavailable",
                        required_logical.as_posix(),
                        required=True,
                    )
                )
        task_toml = _read_regular(context.root_fd, task_logical / "task.toml")
        if task_toml is None:
            verifier_inventory_valid = False
        else:
            try:
                task_document = tomllib.loads(task_toml.decode("utf-8"))
            except (UnicodeDecodeError, tomllib.TOMLDecodeError):
                verifier_inventory_valid = False
            else:
                verifier_modes.add(verifier_environment_mode(task_document))
                # Same read and trust as verifier_modes above: a catalog writer racing
                # validation can forge either, and the builder sets this value anyway.
                context.agent_timeouts[task_identity] = _document_agent_timeout(
                    task_document
                )
        task_conversion_row = conversion_by_name.get(task_identity)
        tree_findings, resources = _task_tree_resources(
            context,
            task_logical,
            task_conversion_row,
            task_tree_manifests,
            task_index_path,
        )
        findings.extend(tree_findings)
        if resources is None:
            continue
        task_bytes, max_file_bytes = resources
        job_bytes += task_bytes
        if max_file_bytes > context.limits.max_file_bytes:
            findings.append(
                _output_finding(
                    "task exceeds max_file_bytes",
                    task_index_path,
                    limit=True,
                )
            )
        if task_bytes > context.limits.max_task_bytes:
            findings.append(
                _output_finding(
                    f"task {task_identity} exceeds max_task_bytes "
                    f"({task_bytes} bytes > {context.limits.max_task_bytes})",
                    task_index_path,
                    limit=True,
                )
            )
    if job_bytes > context.limits.max_job_bytes:
        findings.append(
            _output_finding("output exceeds max_job_bytes", task_index_path, limit=True)
        )
    declared_modes = context.receipt.output_inventory.verifier_modes
    if (
        not verifier_inventory_valid
        or verifier_modes != set(declared_modes)
        or len(declared_modes) != len(set(declared_modes))
    ):
        findings.append(
            _output_finding(
                "task verifier mode set differs from the receipt",
                task_index_path,
            )
        )
    return findings


def _validate_product_metadata(
    context: _ValidationContext,
) -> list[AdmissionFinding]:
    metadata = context.receipt.product_metadata
    findings: list[AdmissionFinding] = []
    if not metadata.title:
        findings.append(
            AdmissionFinding(code="metadata:title_missing", detail="title is empty")
        )
    if not metadata.summary:
        findings.append(
            AdmissionFinding(code="metadata:summary_missing", detail="summary is empty")
        )
    for disposition, code in (
        (metadata.domain, "metadata:domain_missing"),
        (metadata.category, "metadata:category_missing"),
        (metadata.source_publication_date, "metadata:source_date_missing"),
    ):
        if not isinstance(disposition, MetadataValue):
            continue
        if (
            code == "metadata:source_date_missing"
            and parse_source_publication_date(disposition.value) is None
        ):
            findings.append(
                AdmissionFinding(
                    code=code,
                    detail="source publication date must use YYYY-MM-DD",
                )
            )
            continue
        logical = disposition.evidence_path
        source_artifact = next(
            (
                artifact
                for artifact in context.receipt.source_inventory.artifacts
                if artifact.path == logical
            ),
            None,
        )
        evidence_bytes = (
            _read_regular_limited(
                context.root_fd,
                logical,
                context.limits.max_source_validation_bytes,
            )
            if source_artifact is not None
            and source_artifact.size_bytes <= context.limits.max_source_validation_bytes
            and logical.is_relative_to(context.definition.dataset_root)
            else None
        )
        available = (
            source_artifact is not None
            and evidence_bytes is not None
            and disposition.evidence_digest == source_artifact.digest
            and _digest_bytes(evidence_bytes) == source_artifact.digest
            and disposition.value.encode("utf-8") in evidence_bytes
        )
        if not available:
            findings.append(
                AdmissionFinding(
                    code=code,
                    detail=(
                        "declared metadata evidence does not substantiate its value"
                    ),
                    evidence_path=logical.as_posix(),
                )
            )
    return findings


def _resolved_product_metadata(metadata: ProductMetadata) -> ResolvedProductMetadata:
    def value(disposition: MetadataDisposition) -> str | None:
        return disposition.value if isinstance(disposition, MetadataValue) else None

    return ResolvedProductMetadata(
        title=metadata.title,
        summary=metadata.summary,
        source_publication_date=value(metadata.source_publication_date),
        domain=value(metadata.domain),
        category=value(metadata.category),
    )


def _execution_finding(code: str, evidence_path: str, detail: str) -> AdmissionFinding:
    return AdmissionFinding(
        code=code,
        detail=detail,
        evidence_path=evidence_path,
    )


def _read_evidence(
    context: _ValidationContext, reference: EvidenceReference
) -> tuple[dict[str, object] | None, bool]:
    logical = reference.path
    evidence_bytes = (
        _read_regular(context.root_fd, logical)
        if logical.is_relative_to(context.definition.dataset_root)
        else None
    )
    if evidence_bytes is None:
        return None, False
    try:
        document = json.loads(evidence_bytes)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, False
    if not isinstance(document, dict):
        return None, False
    return document, _digest_bytes(evidence_bytes) == reference.digest


def _gate_document_complete(
    document: dict[str, object],
    kind: str,
    task_identities: set[str],
    covered: set[str],
    *,
    allowed_exception: AllowedNopExceptionPolicy | None = None,
) -> bool:
    """Passed on a non-empty, unique set of admitted tasks that covers every task the
    real-agent evidence ran on; ``scope: full | sampled`` are both accepted."""
    task_ids = document.get("task_ids")
    if not (
        document.get("kind") == kind
        and document.get("status") == "passed"
        and isinstance(task_ids, list)
        and task_ids
        and all(isinstance(task_id, str) for task_id in task_ids)
        and len(task_ids) == len(set(task_ids))
    ):
        return False
    ids = set(task_ids)
    if not (ids.issubset(task_identities) and covered.issubset(ids)):
        return False
    documented_policy = document.get("allowed_exception")
    if allowed_exception is None:
        return documented_policy is None and "trials" not in document
    if kind != "nop" or documented_policy != allowed_exception.model_dump(mode="json"):
        return False
    return _allowed_nop_exception_complete(
        allowed_exception,
        document.get("trials"),
        ids,
    )


def _allowed_nop_exception_complete(
    policy: AllowedNopExceptionPolicy,
    trials: object,
    gate_task_ids: set[str],
) -> bool:
    """Validate a nop gate whose expected result is one exact verifier exception.

    The evidence producer must retain one closed trial summary for every scoped
    task.  This keeps the policy narrow: it cannot turn a nonempty answer, a
    numeric reward, another exception, or an absent result into a passing nop.
    """
    if not (
        policy.scope == "listed_tasks"
        and set(policy.task_ids) == gate_task_ids
        and isinstance(trials, list)
        and len(trials) == len(gate_task_ids)
    ):
        return False
    observed: set[str] = set()
    for trial in trials:
        if not isinstance(trial, dict) or set(trial) != {
            "answer_bytes",
            "exception_type",
            "outcome",
            "reward_present",
            "task_id",
        }:
            return False
        task_id = trial.get("task_id")
        if not (
            isinstance(task_id, str)
            and task_id in gate_task_ids
            and task_id not in observed
            and trial.get("outcome") == "expected_exception"
            and trial.get("exception_type") == policy.exception_type
            and type(trial.get("answer_bytes")) is int
            and trial.get("answer_bytes") == 0
            and trial.get("reward_present") is False
        ):
            return False
        observed.add(task_id)
    return observed == gate_task_ids


def _oracle_document_complete(
    document: dict[str, object],
    task_identities: set[str],
    covered: set[str],
    *,
    calibration: OracleCalibrationPolicy | None = None,
) -> bool:
    """Validate ordinary or calibrated semantic-oracle evidence.
    Calibrated documents may retain only perfect ordinary controls."""
    if calibration is None:
        return (
            "calibration" not in document
            and "trials" not in document
            and _gate_document_complete(document, "oracle", task_identities, covered)
        )
    controls = calibration.controls
    control_task_ids = [control.task_id for control in controls]
    calibrated_ids = set(control_task_ids)
    task_ids = document.get("task_ids")
    if not (
        document.get("kind") == "oracle"
        and document.get("status") == "calibrated"
        and document.get("calibration") == calibration.model_dump(mode="json")
        and isinstance(task_ids, list)
        and task_ids
        and all(isinstance(task_id, str) for task_id in task_ids)
        and len(task_ids) == len(set(task_ids))
        and calibrated_ids.issubset(task_ids)
        and set(task_ids).issubset(task_identities)
        and covered.issubset(task_ids)
    ):
        return False
    trials = document.get("trials")
    if not isinstance(trials, list) or len(trials) != len(task_ids):
        return False
    expected = {control.task_id: control.expected_reward for control in controls}
    observed: set[str] = set()
    for trial in trials:
        if not isinstance(trial, dict) or set(trial) != {
            "exceptions",
            "reward",
            "task_id",
        }:
            return False
        task_id = trial.get("task_id")
        reward = trial.get("reward")
        if not (
            isinstance(task_id, str)
            and task_id in task_ids
            and task_id not in observed
            and type(reward) is float
            and reward == expected.get(task_id, 1.0)
            and type(trial.get("exceptions")) is int
            and trial.get("exceptions") == 0
        ):
            return False
        observed.add(task_id)
    return observed == set(task_ids)


def _gate_evidence_complete(
    context: _ValidationContext,
    reference: EvidenceReference,
    kind: str,
    covered: set[str],
) -> bool:
    document, digest_matches = _read_evidence(context, reference)
    if document is None or not digest_matches:
        return False
    return _gate_document_complete(
        document,
        kind,
        context.task_identities,
        covered,
        allowed_exception=(
            reference.allowed_exception
            if isinstance(reference, NopEvidenceReference)
            else None
        ),
    )


def _oracle_evidence_complete(
    context: _ValidationContext,
    reference: OracleEvidenceReference,
    covered: set[str],
) -> bool:
    calibration = reference.calibration
    if calibration is not None and not _oracle_calibration_approved(
        context, calibration
    ):
        return False
    document, digest_matches = _read_evidence(context, reference)
    if document is None or not digest_matches:
        return False
    return _oracle_document_complete(
        document,
        context.task_identities,
        covered,
        calibration=calibration,
    )


def _oracle_calibration_approved(
    context: _ValidationContext, calibration: OracleCalibrationPolicy
) -> bool:
    approved = _APPROVED_ORACLE_CALIBRATIONS.get(
        (context.definition.source_id, context.definition.source_revision)
    )
    if approved is None:
        return False
    source_digests = frozenset(
        str(artifact.digest) for artifact in context.receipt.source_inventory.artifacts
    )
    conversion_rows = {
        row.harbor_name: str(row.task_tree_digest) for row in context.conversion_rows
    }
    declared = {
        control.task_id: (
            control.expected_reward,
            conversion_rows.get(control.task_id),
        )
        for control in calibration.controls
    }
    approved_controls = {
        task_id: (reward, task_tree_digest)
        for task_id, reward, task_tree_digest in approved.controls
    }
    return (
        context.definition.catalog_dataset_id == approved.catalog_dataset_id
        and str(context.receipt.output_inventory.manifest_digest)
        == approved.manifest_digest
        and source_digests == approved.source_artifact_digests
        and len(context.conversion_rows) == approved.task_identity_count
        and len(context.task_identities) == approved.task_identity_count
        and _task_identity_set_digest(context.task_identities)
        == approved.task_identity_digest
        and _task_tree_set_digest(conversion_rows) == approved.task_tree_set_digest
        and _conversion_mapping_digest(context.conversion_rows)
        == approved.conversion_mapping_digest
        and declared == approved_controls
    )


def _real_agent_task_ids(document: dict[str, object]) -> set[str] | None:
    task_id = document.get("task_id")
    if isinstance(task_id, str):
        return {task_id}
    task_ids = document.get("task_ids")
    if isinstance(task_ids, list) and all(isinstance(item, str) for item in task_ids):
        return set(task_ids)
    return None


def _document_agent_timeout(document: dict[str, object]) -> float | int:
    agent = document.get("agent")
    timeout = agent.get("timeout_sec") if isinstance(agent, dict) else None
    # An `inf` timeout counts: an unbounded agent run is long-horizon by definition.
    if isinstance(timeout, bool) or not isinstance(timeout, int | float):
        return 0.0
    return timeout


def _is_long_horizon(context: _ValidationContext, task_ids: set[str]) -> bool:
    # Cited tasks only, by design: nop and oracle already cover exactly these, and a
    # review asked for whole-inventory scope (finding shown not to be a defect).
    return bool(task_ids) and all(
        task_id in context.task_identities
        and context.agent_timeouts.get(task_id, 0.0) >= LONG_HORIZON_AGENT_TIMEOUT_SEC
        for task_id in task_ids
    )


def _validate_execution_evidence(
    context: _ValidationContext,
) -> list[AdmissionFinding]:
    evidence = context.receipt.execution_evidence
    findings: list[AdmissionFinding] = []
    # nop and oracle must cover the tasks the real-agent evidence ran on, not the
    # whole admitted inventory (the recipe runs all three on the same tasks).
    real_task_ids: set[str] = set()
    for reference in evidence.real_agents:
        document, digest_matches = _read_evidence(context, reference)
        if document is not None and digest_matches:
            real_task_ids |= _real_agent_task_ids(document) or set()
    oracle_authorized = (
        evidence.oracle.calibration is None
        or _oracle_calibration_approved(context, evidence.oracle.calibration)
    )
    if not oracle_authorized:
        findings.append(
            _execution_finding(
                "oracle_calibration:approval_mismatch",
                evidence.oracle.path.as_posix(),
                "oracle calibration does not match a server-owned approval",
            )
        )
    for kind, gate_reference, code in (
        ("nop", evidence.nop, "execution_evidence:nop_incomplete"),
        ("oracle", evidence.oracle, "execution_evidence:oracle_incomplete"),
    ):
        if kind == "oracle" and not oracle_authorized:
            continue
        complete = (
            _oracle_evidence_complete(context, gate_reference, real_task_ids)
            if isinstance(gate_reference, OracleEvidenceReference)
            else _gate_evidence_complete(context, gate_reference, kind, real_task_ids)
        )
        if not complete:
            findings.append(
                _execution_finding(
                    code,
                    gate_reference.path.as_posix(),
                    f"{kind} evidence does not cover the real-agent tasks",
                )
            )
    references = evidence.real_agents
    long_horizon = _is_long_horizon(context, real_task_ids)
    runs = _LONG_HORIZON_REAL_AGENT_RUNS if long_horizon else _REAL_AGENT_RUNS
    complete = len(references) in runs
    complete = complete and len({item.path for item in references}) == len(references)
    observed_subtypes: set[str] = set()
    observed_agents: set[str] = set()
    for reference in references:
        document, digest_matches = _read_evidence(context, reference)
        if document is None:
            complete = False
            continue
        task_ids = _real_agent_task_ids(document)
        agent = document.get("agent")
        valid_document = (
            digest_matches
            and document.get("kind") == "real_agent"
            and isinstance(agent, str)
            and bool(agent)
            and agent not in observed_agents
            and document.get("environment_subtype") == reference.environment_subtype
            and task_ids is not None
            and bool(task_ids)
            and task_ids.issubset(context.task_identities)
        )
        if not valid_document:
            complete = False
        else:
            assert isinstance(agent, str)
            observed_subtypes.add(reference.environment_subtype)
            observed_agents.add(agent)
    declared_subtypes = set(context.receipt.output_inventory.environment_subtypes)
    if declared_subtypes != observed_subtypes:
        complete = False
    if not complete:
        findings.append(
            _execution_finding(
                "execution_evidence:real_agent_incomplete",
                context.definition.dataset_root.as_posix(),
                "real-agent diagnostics are incomplete",
            )
        )
    elif long_horizon:
        context.long_horizon_real_runs = len(references)
    return findings


def validate_dataset_admission(
    catalog_root: Path,
    definition: DatasetPipelineDefinition,
    *,
    mode: Literal["sync", "full", "calibration"],
    limits: ImportLimits = _DEFAULT_IMPORT_LIMITS,
    should_stop: Callable[[], bool] | None = None,
) -> AdmissionReport:
    """Validate a catalog dataset against its admission receipt; `should_stop` is polled
    per 1 MiB read, and true raises `AdmissionCancelled`."""
    token = _SHOULD_STOP.set(should_stop)
    try:
        return _validate_dataset_admission(
            catalog_root, definition, mode=mode, limits=limits
        )
    finally:
        _SHOULD_STOP.reset(token)


def _validate_dataset_admission(
    catalog_root: Path,
    definition: DatasetPipelineDefinition,
    *,
    mode: Literal["sync", "full", "calibration"],
    limits: ImportLimits,
) -> AdmissionReport:
    """The scan `validate_dataset_admission` runs with its stop request set."""
    receipt_path = definition.admission_path
    if receipt_path is None or not receipt_path.is_relative_to(definition.dataset_root):
        return _blocked_report(
            receipt_path,
            None,
            [
                AdmissionFinding(
                    code="admission_receipt:missing",
                    detail="receipt is unavailable",
                    evidence_path=(
                        None if receipt_path is None else receipt_path.as_posix()
                    ),
                )
            ],
        )
    root_fd = _open_root_fd(Path(catalog_root))
    if root_fd is None:
        return _blocked_report(
            receipt_path,
            None,
            [
                AdmissionFinding(
                    code="admission_receipt:missing",
                    detail="receipt is unavailable",
                    evidence_path=receipt_path.as_posix(),
                )
            ],
        )
    try:
        receipt_bytes = _read_regular(root_fd, receipt_path)
        if receipt_bytes is None:
            return _blocked_report(
                receipt_path,
                None,
                [
                    AdmissionFinding(
                        code="admission_receipt:missing",
                        detail="receipt is unreadable",
                        evidence_path=receipt_path.as_posix(),
                    )
                ],
            )
        return _validate_receipt_bytes(
            root_fd, receipt_path, receipt_bytes, definition, mode, limits
        )
    finally:
        os.close(root_fd)


def _validate_receipt_bytes(
    root_fd: int,
    receipt_path: PurePosixPath,
    receipt_bytes: bytes,
    definition: DatasetPipelineDefinition,
    mode: Literal["sync", "full", "calibration"],
    limits: ImportLimits,
) -> AdmissionReport:
    receipt_digest = _digest_bytes(receipt_bytes)
    findings: list[AdmissionFinding] = []
    if receipt_digest != definition.admission_digest:
        findings.append(
            AdmissionFinding(
                code="admission_receipt:digest_mismatch",
                detail="receipt bytes do not match the catalog digest",
                evidence_path=receipt_path.as_posix(),
            )
        )
    try:
        receipt = AdmissionReceipt.model_validate_json(
            receipt_bytes,
            context={
                "dataset_root": definition.dataset_root,
                "tasks_path": definition.tasks_path,
            },
        )
    except ValidationError:
        findings.append(
            AdmissionFinding(
                code="admission_receipt:identity_mismatch",
                detail="receipt does not match the closed schema",
                evidence_path=receipt_path.as_posix(),
            )
        )
        return _blocked_report(
            receipt_path,
            receipt_digest,
            findings,
        )
    mismatches = _identity_mismatches(receipt, definition)
    decision_mismatch = (
        definition.admission_decision is not None
        and receipt.decision.status != definition.admission_decision
    )
    if mismatches or decision_mismatch:
        detail = (
            "receipt identity differs from the catalog definition"
            if not mismatches
            else "receipt identity differs in " + ", ".join(mismatches)
        )
        findings.append(
            AdmissionFinding(
                code="admission_receipt:identity_mismatch",
                detail=detail,
                evidence_path=receipt_path.as_posix(),
            )
        )
    if any(
        blocker not in _APPROVED_BLOCKER_CODES for blocker in receipt.decision.blockers
    ):
        findings.append(
            AdmissionFinding(
                code="admission_receipt:identity_mismatch",
                detail="receipt contains an unapproved blocker code",
                evidence_path=receipt_path.as_posix(),
            )
        )
    else:
        findings.extend(
            AdmissionFinding(
                code=blocker,
                detail="receipt records this blocker",
                evidence_path=receipt_path.as_posix(),
            )
            for blocker in receipt.decision.blockers
        )
    product_metadata: ResolvedProductMetadata | None = None
    task_trees: tuple[AdmissionTaskTree, ...] = ()
    source_manifest_digest: str | None = None
    license_evidence: tuple[tuple[str, str], ...] = ()
    approved_oracle_calibration = False
    long_horizon_real_runs: int | None = None
    full_validation = mode == "full" or (
        mode == "calibration"
        and receipt.execution_evidence.oracle.calibration is not None
    )
    if full_validation:
        context = _ValidationContext(
            root_fd=root_fd,
            definition=definition,
            receipt=receipt,
            limits=limits,
            source_fields={},
            source_members={},
            conversion_rows=[],
            task_identities=set(),
        )
        for validator in (
            _validate_source_inventory,
            _validate_conversion_contract,
            _validate_conversion_index,
            _validate_output_inventory,
            _validate_product_metadata,
            _validate_execution_evidence,
            _validate_license_evidence,
        ):
            findings.extend(validator(context))
        product_metadata = _resolved_product_metadata(receipt.product_metadata)
        task_trees = tuple(
            AdmissionTaskTree(identity=row.harbor_name, digest=row.task_tree_digest)
            for row in sorted(context.conversion_rows, key=lambda row: row.harbor_name)
        )
        source_manifest_digest = receipt.output_inventory.manifest_digest
        license_evidence = _license_evidence(receipt, context.readme_digests)
        calibration = receipt.execution_evidence.oracle.calibration
        approved_oracle_calibration = (
            calibration is not None
            and _oracle_calibration_approved(context, calibration)
        )
        long_horizon_real_runs = context.long_horizon_real_runs
    if findings:
        return build_admission_report(
            decision="blocked",
            receipt_path=receipt_path,
            receipt_digest=receipt_digest,
            findings=tuple(findings),
            product_metadata=product_metadata,
            task_trees=task_trees,
            source_manifest_digest=source_manifest_digest,
            license_evidence=license_evidence,
            approved_oracle_calibration=approved_oracle_calibration,
        )
    return build_admission_report(
        decision="pass",
        receipt_path=receipt_path,
        receipt_digest=receipt_digest,
        findings=(),
        product_metadata=product_metadata,
        task_trees=task_trees,
        source_manifest_digest=source_manifest_digest,
        license_evidence=license_evidence,
        approved_oracle_calibration=approved_oracle_calibration,
        long_horizon_real_runs=long_horizon_real_runs,
    )


__all__ = [
    "AdmissionCancelled",
    "AdmissionFinding",
    "AdmissionIdentity",
    "AdmissionReceipt",
    "AdmissionReport",
    "AdmissionReportCorrupt",
    "AllowedNopExceptionPolicy",
    "ConversionContract",
    "ConversionDisposition",
    "ConversionIndex",
    "DatasetAdmissionReceipt",
    "EvidenceReference",
    "ExecutionEvidence",
    "MetadataDisposition",
    "MetadataValue",
    "MetadataWaiver",
    "NopEvidenceReference",
    "OracleCalibrationControl",
    "OracleCalibrationPolicy",
    "OracleEvidenceReference",
    "OutputInventory",
    "ProductMetadata",
    "RealAgentEvidence",
    "ReceiptDecision",
    "RelativePath",
    "SourceArtifact",
    "SourceInventory",
    "TabularInventory",
    "admission_report_from_document",
    "build_admission_report",
    "parse_source_publication_date",
    "validate_dataset_admission",
]
