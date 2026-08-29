"""Closed dataset-admission receipt and pure report contracts."""

from __future__ import annotations

import hashlib
import json
import re
import stat
import tomllib
from dataclasses import asdict, dataclass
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
    model_validator,
)

from ge_api.services.harbor_dataset_import import ImportLimits
from ge_core.dataset_pipeline import DatasetPipelineDefinition
from ge_core.models.common import Digest

NonEmpty = Annotated[str, StringConstraints(min_length=1)]
NonNegative = Annotated[int, Field(ge=0)]
_DEFAULT_IMPORT_LIMITS = ImportLimits()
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
        "output_inventory:required_file_missing",
        "metadata:title_missing",
        "metadata:summary_missing",
        "metadata:domain_missing",
        "metadata:category_missing",
        "metadata:source_date_missing",
        "execution_evidence:nop_incomplete",
        "execution_evidence:oracle_incomplete",
        "execution_evidence:real_agent_incomplete",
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


class _ConversionIndexRow(_ClosedModel):
    source_identity: NonEmpty
    source_values_digest: Digest
    source_task_id: NonEmpty
    harbor_name: NonEmpty
    instruction_digest: Digest
    task_files: tuple[EvidenceReference, ...]
    grader_only: tuple[EvidenceReference, ...]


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


@dataclass(slots=True)
class _ValidationContext:
    root: Path
    definition: DatasetPipelineDefinition
    receipt: AdmissionReceipt
    limits: ImportLimits
    source_fields: dict[str, str]
    source_rows: list[dict[str, object]]
    conversion_rows: list[_ConversionIndexRow]
    task_index_rows: list[dict[str, object]]
    task_identities: set[str]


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


def _digest_bytes(value: bytes) -> str:
    return f"sha256:{hashlib.sha256(value).hexdigest()}"


def _confined_regular_file(root: Path, logical_path: PurePosixPath) -> Path | None:
    if (
        logical_path.is_absolute()
        or not logical_path.parts
        or ".." in logical_path.parts
    ):
        return None
    try:
        root_stat = root.lstat()
        if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
            return None
        resolved_root = root.resolve(strict=True)
        candidate = root
        for index, part in enumerate(logical_path.parts):
            candidate /= part
            candidate_stat = candidate.lstat()
            if stat.S_ISLNK(candidate_stat.st_mode):
                return None
            if index < len(logical_path.parts) - 1 and not stat.S_ISDIR(
                candidate_stat.st_mode
            ):
                return None
        if not stat.S_ISREG(candidate_stat.st_mode):
            return None
        if not candidate.resolve(strict=True).is_relative_to(resolved_root):
            return None
    except (OSError, RuntimeError):
        return None
    return candidate


def _confined_directory(root: Path, logical_path: PurePosixPath) -> Path | None:
    if (
        logical_path.is_absolute()
        or not logical_path.parts
        or ".." in logical_path.parts
    ):
        return None
    try:
        root_stat = root.lstat()
        if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
            return None
        resolved_root = root.resolve(strict=True)
        candidate = root
        for part in logical_path.parts:
            candidate /= part
            candidate_stat = candidate.lstat()
            if stat.S_ISLNK(candidate_stat.st_mode) or not stat.S_ISDIR(
                candidate_stat.st_mode
            ):
                return None
        if not candidate.resolve(strict=True).is_relative_to(resolved_root):
            return None
    except (OSError, RuntimeError):
        return None
    return candidate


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


def _parquet_rows(path: Path) -> list[dict[str, object]] | None:
    try:
        import duckdb

        connection = duckdb.connect(":memory:")
        try:
            cursor = connection.execute("SELECT * FROM read_parquet(?)", [str(path)])
            columns = [description[0] for description in cursor.description]
            return [
                dict(zip(columns, values, strict=True)) for values in cursor.fetchall()
            ]
        finally:
            connection.close()
    except Exception:
        return None


def _validate_source_inventory(
    context: _ValidationContext,
) -> list[AdmissionFinding]:
    findings: list[AdmissionFinding] = []
    for artifact in context.receipt.source_inventory.artifacts:
        logical = artifact.path
        evidence_path = logical.as_posix()
        candidate = (
            _confined_regular_file(context.root, logical)
            if logical.is_relative_to(context.definition.dataset_root)
            else None
        )
        if candidate is None:
            findings.append(
                AdmissionFinding(
                    code="source_inventory:missing",
                    detail="declared source artifact is unavailable",
                    evidence_path=evidence_path,
                )
            )
            continue
        try:
            artifact_bytes = candidate.read_bytes()
        except OSError:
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
        if artifact.tabular is None:
            continue
        if (
            artifact.media_type == "application/vnd.apache.parquet"
            or logical.suffix == ".parquet"
        ):
            rows = _parquet_rows(candidate)
        else:
            rows = _jsonl_rows(artifact_bytes)
        expected_columns = artifact.tabular.columns
        actual_columns = tuple(rows[0]) if rows else ()
        consistent_columns = rows is not None and all(
            tuple(row) == actual_columns for row in rows
        )
        if (
            rows is None
            or len(rows) != artifact.tabular.row_count
            or actual_columns != expected_columns
            or not consistent_columns
        ):
            findings.append(
                AdmissionFinding(
                    code="source_inventory:shape_mismatch",
                    detail="source row or column shape differs from the receipt",
                    evidence_path=evidence_path,
                )
            )
        if rows is not None:
            context.source_rows.extend(rows)
            for row in rows:
                for source_field in row:
                    context.source_fields.setdefault(source_field, evidence_path)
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


def _source_row_identity(row: dict[str, object]) -> str | None:
    for key in ("source_identity", "source_task_id", "task_id", "id"):
        value = row.get(key)
        if isinstance(value, str):
            return value
    return None


def _covered_source_digest(context: _ValidationContext, row: dict[str, object]) -> str:
    covered = {
        disposition.source: row[disposition.source]
        for disposition in context.receipt.conversion_contract.fields
        if disposition.disposition != "omitted" and disposition.source in row
    }
    encoded = (
        json.dumps(
            covered,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        + b"\n"
    )
    return _digest_bytes(encoded)


def _validate_conversion_reference(
    context: _ValidationContext,
    row: _ConversionIndexRow,
    reference: EvidenceReference,
    kind: str,
    index_path: str,
) -> AdmissionFinding | None:
    short_name = row.harbor_name.rpartition("/")[2]
    task_root = context.definition.tasks_path / short_name
    candidate = (
        _confined_regular_file(context.root, reference.path)
        if reference.path.is_relative_to(task_root)
        else None
    )
    try:
        matches = (
            candidate is not None
            and _digest_bytes(candidate.read_bytes()) == reference.digest
        )
    except OSError:
        matches = False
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
    candidate = (
        _confined_regular_file(context.root, logical)
        if logical.is_relative_to(context.definition.dataset_root)
        else None
    )
    if candidate is None:
        return [_conversion_finding("conversion index is unavailable", index_path)]
    try:
        index_bytes = candidate.read_bytes()
    except OSError:
        return [_conversion_finding("conversion index is unreadable", index_path)]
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
    sort_keys = [(row.source_identity, row.harbor_name) for row in rows]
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
    source_identities = {row.source_identity for row in rows}
    if len(
        source_identities
    ) != context.receipt.conversion_index.source_identity_count or len(
        source_identities
    ) != len(context.source_rows):
        findings.append(
            _conversion_finding(
                "conversion index source identity count differs", index_path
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
    source_by_identity = {
        identity: row
        for row in context.source_rows
        if (identity := _source_row_identity(row)) is not None
    }
    requires_task_files = any(
        field.disposition == "task_file"
        for field in context.receipt.conversion_contract.fields
    )
    requires_grader_only = any(
        field.disposition == "grader_only"
        for field in context.receipt.conversion_contract.fields
    )
    for row in rows:
        source_row = source_by_identity.get(row.source_identity)
        if source_row is None:
            findings.append(
                _conversion_finding(
                    "source identity is not inventoried",
                    index_path,
                )
            )
        elif _covered_source_digest(context, source_row) != row.source_values_digest:
            findings.append(
                _conversion_finding(
                    "source values digest differs",
                    index_path,
                )
            )
        short_name = row.harbor_name.rpartition("/")[2]
        instruction_path = context.definition.tasks_path / short_name / "instruction.md"
        instruction = _confined_regular_file(context.root, instruction_path)
        try:
            instruction_matches = (
                instruction is not None
                and _digest_bytes(instruction.read_bytes()) == row.instruction_digest
            )
        except OSError:
            instruction_matches = False
        if not instruction_matches:
            findings.append(
                _conversion_finding(
                    "instruction digest differs",
                    index_path,
                )
            )
        if requires_task_files and not row.task_files:
            findings.append(
                _conversion_finding(
                    "task_file disposition has no task mapping",
                    index_path,
                )
            )
        if requires_grader_only and not row.grader_only:
            findings.append(
                _conversion_finding(
                    "grader_only disposition has no task mapping",
                    index_path,
                )
            )
        for kind, references in (
            ("task_files", row.task_files),
            ("grader_only", row.grader_only),
        ):
            findings.extend(
                finding
                for reference in references
                if (
                    finding := _validate_conversion_reference(
                        context, row, reference, kind, index_path
                    )
                )
                is not None
            )
    return findings


def _output_finding(
    detail: str, evidence_path: str, *, required: bool = False
) -> AdmissionFinding:
    return AdmissionFinding(
        code=(
            "output_inventory:required_file_missing"
            if required
            else "output_inventory:task_count_mismatch"
        ),
        detail=detail,
        evidence_path=evidence_path,
    )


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
        identities.append(name.rpartition("/")[2])
    return identities, True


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


def _directory_resources(path: Path) -> tuple[int, int] | None:
    logical_bytes = 0
    max_file_bytes = 0
    pending = [path]
    try:
        while pending:
            directory = pending.pop()
            for child in directory.iterdir():
                child_stat = child.lstat()
                if stat.S_ISLNK(child_stat.st_mode):
                    return None
                if stat.S_ISDIR(child_stat.st_mode):
                    pending.append(child)
                elif stat.S_ISREG(child_stat.st_mode):
                    logical_bytes += child_stat.st_size
                    max_file_bytes = max(max_file_bytes, child_stat.st_size)
                else:
                    return None
    except OSError:
        return None
    return logical_bytes, max_file_bytes


def _validate_output_inventory(
    context: _ValidationContext,
) -> list[AdmissionFinding]:
    findings: list[AdmissionFinding] = []
    manifest_logical = context.receipt.identity.manifest_path
    task_index_logical = context.receipt.identity.task_index_path
    manifest_path = manifest_logical.as_posix()
    task_index_path = task_index_logical.as_posix()
    manifest = _confined_regular_file(context.root, manifest_logical)
    task_index = _confined_regular_file(context.root, task_index_logical)
    try:
        manifest_bytes = None if manifest is None else manifest.read_bytes()
    except OSError:
        manifest_bytes = None
    try:
        task_index_bytes = None if task_index is None else task_index.read_bytes()
    except OSError:
        task_index_bytes = None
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
    context.task_index_rows.extend(task_index_rows)
    indexed_identities = {
        str(row["name"]).rpartition("/")[2] for row in task_index_rows
    }
    context.task_identities.update(indexed_identities)
    converted_identities = {
        row.harbor_name.rpartition("/")[2] for row in context.conversion_rows
    }
    manifested_identities = set(manifest_identities)
    if not (manifested_identities == indexed_identities == converted_identities):
        findings.append(
            _output_finding(
                "manifest, task_index, and conversion identity sets differ",
                task_index_path,
            )
        )
    tasks_root = _confined_directory(context.root, context.definition.tasks_path)
    directory_identities: set[str] = set()
    unsafe_directory_entry = False
    if tasks_root is not None:
        try:
            for child in tasks_root.iterdir():
                child_stat = child.lstat()
                if stat.S_ISLNK(child_stat.st_mode):
                    unsafe_directory_entry = True
                elif stat.S_ISDIR(child_stat.st_mode):
                    directory_identities.add(child.name)
        except OSError:
            unsafe_directory_entry = True
    else:
        unsafe_directory_entry = True
    if unsafe_directory_entry or directory_identities != manifested_identities:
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
    if len(manifest_identities) > context.limits.max_tasks:
        findings.append(_output_finding("output exceeds max_tasks", manifest_path))
    index_by_name = {
        str(row["name"]).rpartition("/")[2]: row for row in task_index_rows
    }
    for conversion_row in context.conversion_rows:
        short_name = conversion_row.harbor_name.rpartition("/")[2]
        indexed = index_by_name.get(short_name)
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
    job_bytes = 0
    for task_identity in sorted(manifested_identities | indexed_identities):
        task_logical = context.definition.tasks_path / task_identity
        task_path = _confined_directory(context.root, task_logical)
        if task_path is None:
            findings.append(
                _output_finding(
                    "task directory is unavailable",
                    task_index_path,
                )
            )
            continue
        for required in context.receipt.output_inventory.required_task_files:
            required_logical = task_logical / required
            if _confined_regular_file(context.root, required_logical) is None:
                findings.append(
                    _output_finding(
                        "required task file is unavailable",
                        required_logical.as_posix(),
                        required=True,
                    )
                )
        resources = _directory_resources(task_path)
        if resources is None:
            findings.append(
                _output_finding(
                    "task directory is not a regular tree",
                    task_index_path,
                )
            )
            continue
        task_bytes, max_file_bytes = resources
        job_bytes += task_bytes
        if max_file_bytes > context.limits.max_file_bytes:
            findings.append(
                _output_finding(
                    "task exceeds max_file_bytes",
                    task_index_path,
                )
            )
        if task_bytes > context.limits.max_task_bytes:
            findings.append(
                _output_finding(
                    "task exceeds max_task_bytes",
                    task_index_path,
                )
            )
    if job_bytes > context.limits.max_job_bytes:
        findings.append(
            _output_finding("output exceeds max_job_bytes", task_index_path)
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
        logical = disposition.evidence_path
        candidate = (
            _confined_regular_file(context.root, logical)
            if logical.is_relative_to(context.definition.dataset_root)
            else None
        )
        if candidate is None:
            findings.append(
                AdmissionFinding(
                    code=code,
                    detail="declared metadata evidence is unavailable",
                    evidence_path=logical.as_posix(),
                )
            )
    return findings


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
    candidate = (
        _confined_regular_file(context.root, logical)
        if logical.is_relative_to(context.definition.dataset_root)
        else None
    )
    if candidate is None:
        return None, False
    try:
        evidence_bytes = candidate.read_bytes()
        document = json.loads(evidence_bytes)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None, False
    if not isinstance(document, dict):
        return None, False
    return document, _digest_bytes(evidence_bytes) == reference.digest


def _full_corpus_evidence_complete(
    context: _ValidationContext,
    reference: EvidenceReference,
    kind: str,
) -> bool:
    document, digest_matches = _read_evidence(context, reference)
    if document is None or not digest_matches:
        return False
    task_ids = document.get("task_ids")
    return (
        document.get("kind") == kind
        and document.get("status") == "passed"
        and isinstance(task_ids, list)
        and all(isinstance(task_id, str) for task_id in task_ids)
        and len(task_ids) == len(set(task_ids))
        and set(task_ids) == context.task_identities
    )


def _real_agent_task_ids(document: dict[str, object]) -> set[str] | None:
    task_id = document.get("task_id")
    if isinstance(task_id, str):
        return {task_id}
    task_ids = document.get("task_ids")
    if isinstance(task_ids, list) and all(isinstance(item, str) for item in task_ids):
        return set(task_ids)
    return None


def _validate_execution_evidence(
    context: _ValidationContext,
) -> list[AdmissionFinding]:
    evidence = context.receipt.execution_evidence
    findings: list[AdmissionFinding] = []
    for kind, reference, code in (
        ("nop", evidence.nop, "execution_evidence:nop_incomplete"),
        ("oracle", evidence.oracle, "execution_evidence:oracle_incomplete"),
    ):
        if not _full_corpus_evidence_complete(context, reference, kind):
            findings.append(
                _execution_finding(
                    code,
                    reference.path.as_posix(),
                    f"{kind} evidence does not cover the admitted inventory",
                )
            )
    references = evidence.real_agents
    complete = 3 <= len(references) <= 10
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
    if not declared_subtypes.issubset(observed_subtypes):
        complete = False
    if not complete:
        findings.append(
            _execution_finding(
                "execution_evidence:real_agent_incomplete",
                context.definition.dataset_root.as_posix(),
                "real-agent diagnostics are incomplete",
            )
        )
    return findings


def validate_dataset_admission(
    catalog_root: Path,
    definition: DatasetPipelineDefinition,
    *,
    mode: Literal["sync", "full"],
    limits: ImportLimits = _DEFAULT_IMPORT_LIMITS,
) -> AdmissionReport:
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
    candidate = _confined_regular_file(Path(catalog_root), receipt_path)
    if candidate is None:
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
        receipt_bytes = candidate.read_bytes()
    except OSError:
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
        receipt = AdmissionReceipt.model_validate_json(receipt_bytes)
    except ValidationError:
        findings.append(
            AdmissionFinding(
                code="admission_receipt:identity_mismatch",
                detail="receipt does not match the closed schema",
                evidence_path=receipt_path.as_posix(),
            )
        )
        return _blocked_report(receipt_path, receipt_digest, findings)
    mismatches = _identity_mismatches(receipt, definition)
    if mismatches or receipt.decision.status != definition.admission_decision:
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
    if mode == "full":
        context = _ValidationContext(
            root=Path(catalog_root),
            definition=definition,
            receipt=receipt,
            limits=limits,
            source_fields={},
            source_rows=[],
            conversion_rows=[],
            task_index_rows=[],
            task_identities=set(),
        )
        for validator in (
            _validate_source_inventory,
            _validate_conversion_contract,
            _validate_conversion_index,
            _validate_output_inventory,
            _validate_product_metadata,
            _validate_execution_evidence,
        ):
            findings.extend(validator(context))
    if findings:
        return _blocked_report(receipt_path, receipt_digest, findings)
    return build_admission_report(
        decision="pass",
        receipt_path=receipt_path,
        receipt_digest=receipt_digest,
        findings=(),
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
    "validate_dataset_admission",
]
