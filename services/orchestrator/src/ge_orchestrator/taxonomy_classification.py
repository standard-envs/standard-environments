"""Deterministic evidence extraction and controlled taxonomy classification."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import tempfile
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath

from ge_core.layer_manifest import digest_bytes as layer_digest_bytes
from ge_core.ports.taxonomy_classifier import TaxonomyClassifier
from ge_core.task_taxonomy import (
    OPENROUTER_FALLBACK_MODEL,
    OPENROUTER_JEV_MODEL,
    OPENROUTER_TAXONOMY_PROVIDER,
    TAXONOMY_CLASSIFIER_VERSION,
    TAXONOMY_REGISTRY,
    FallbackReason,
    TaxonomyAssignment,
    TaxonomyAxis,
    TaxonomyEvidence,
    assignments_are_valid,
    resolve_classification,
)

REPORT_NAME = "taxonomy-classification.v1.json"
REPORT_FORMAT = "ge.task-taxonomy-classification/v1"
CLASSIFIER_VERSION = TAXONOMY_CLASSIFIER_VERSION
JEV_MODEL = OPENROUTER_JEV_MODEL
FALLBACK_MODEL = OPENROUTER_FALLBACK_MODEL
_MAX_FILE_BYTES = 32_768
_MAX_REPORT_BYTES = 128 * 1024 * 1024
_CLASSIFICATION_CONCURRENCY = 8


class TaxonomyClassificationRefused(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class TaxonomyClassificationRetryable(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class TaskTaxonomyResult:
    harbor_name: str
    source_task_id: str
    evidence_digest: str
    provider: str
    requested_model: str
    resolved_model: str
    fallback_reason: str | None
    assignments: tuple[TaxonomyAssignment, ...]


@dataclass(frozen=True, slots=True)
class TaxonomyReport:
    taxonomy_version: str
    classifier_version: str
    tasks: tuple[TaskTaxonomyResult, ...]

    @property
    def document(self) -> dict[str, object]:
        return {
            "format_version": REPORT_FORMAT,
            "taxonomy_version": self.taxonomy_version,
            "classifier_version": self.classifier_version,
            "tasks": [
                {
                    "harbor_name": task.harbor_name,
                    "source_task_id": task.source_task_id,
                    "evidence_digest": task.evidence_digest,
                    "provider": task.provider,
                    "requested_model": task.requested_model,
                    "resolved_model": task.resolved_model,
                    "fallback_reason": task.fallback_reason,
                    "assignments": [
                        {
                            "axis": item.axis.value,
                            "key": item.key,
                            "confidence": item.confidence,
                            "primary": item.primary,
                        }
                        for item in task.assignments
                    ],
                }
                for task in self.tasks
            ],
        }

    @property
    def report_bytes(self) -> bytes:
        return canonical_json(self.document)

    @property
    def digest(self) -> str:
        return digest_bytes(self.report_bytes)


def canonical_json(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode() + b"\n"


def digest_bytes(value: bytes) -> str:
    return layer_digest_bytes(value)


def _regular_bytes(path: Path, limit: int) -> tuple[bytes, bool]:
    flags = os.O_RDONLY | os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor: int | None = None
    try:
        descriptor = os.open(path, flags)
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise OSError("file is not a bounded regular file")
        chunks: list[bytes] = []
        remaining = limit + 1
        while remaining:
            chunk = os.read(descriptor, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    finally:
        if descriptor is not None:
            os.close(descriptor)
    truncated = metadata.st_size > limit or len(raw) > limit
    return raw[:limit], truncated


def _bounded_regular_file(path: Path, *, required: bool = False) -> str:
    try:
        raw, truncated = _regular_bytes(path, _MAX_FILE_BYTES)
        text = raw.decode("utf-8", errors="strict" if not truncated else "ignore")
    except FileNotFoundError as exc:
        if not required:
            return ""
        raise TaxonomyClassificationRefused("taxonomy_evidence_missing") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise TaxonomyClassificationRefused("taxonomy_evidence_invalid") from exc
    if truncated:
        return f"{text}\n[truncated at {_MAX_FILE_BYTES} bytes]\n"
    return text


def _safe_bundle_path(root: Path, value: object) -> Path:
    if not isinstance(value, str):
        raise TaxonomyClassificationRefused("taxonomy_manifest_invalid")
    relative = PurePosixPath(value)
    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
        raise TaxonomyClassificationRefused("taxonomy_manifest_invalid")
    return root.joinpath(*relative.parts)


def _strings(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return ()
    return tuple(value)


def evidence_from_task(
    envelope_root: Path,
    dataset: Mapping[str, object],
    task: Mapping[str, object],
) -> TaxonomyEvidence:
    bundle = _safe_bundle_path(envelope_root, task.get("bundle_path"))
    task_toml = _bounded_regular_file(bundle / "task.toml", required=True)
    runtime: list[tuple[str, str]] = []
    if task_toml:
        try:
            parsed = tomllib.loads(task_toml)
        except tomllib.TOMLDecodeError:
            parsed = {}
        environment = parsed.get("environment")
        if isinstance(environment, Mapping):
            runtime.extend(
                (str(key), str(value))
                for key, value in environment.items()
                if isinstance(key, str) and isinstance(value, (str, int, float, bool))
            )
    topology = task.get("topology")
    if isinstance(topology, Mapping):
        for key in ("environment_type", "verifier_environment_mode", "step_count"):
            value = topology.get(key)
            if isinstance(value, (str, int)):
                runtime.append((key, str(value)))
        dimensions = _strings(topology.get("dimensions"))
        if dimensions:
            runtime.append(("dimensions", ",".join(dimensions)))
    harbor_name = task.get("harbor_name")
    source_task_id = task.get("source_task_id")
    if not isinstance(harbor_name, str) or not isinstance(source_task_id, str):
        raise TaxonomyClassificationRefused("taxonomy_manifest_invalid")
    source_labels = tuple(
        (key, value)
        for key, value in (
            ("dataset_name", dataset.get("name")),
            ("dataset_version", dataset.get("version")),
        )
        if isinstance(value, str)
    )
    return TaxonomyEvidence(
        task_id=source_task_id,
        benchmark_id=str(dataset.get("name", "")),
        title=harbor_name,
        summary=str(dataset.get("description", "")),
        instructions=_bounded_regular_file(bundle / "instruction.md", required=True),
        readme=_bounded_regular_file(bundle / "README.md"),
        source_labels=source_labels,
        declared_tools=_strings(task.get("app_identities")),
        runtime_shape=tuple(sorted(runtime)),
    )


def evidence_digest(evidence: TaxonomyEvidence) -> str:
    content = asdict(evidence)
    content.pop("task_id")
    content.pop("benchmark_id")
    content.pop("title")
    return digest_bytes(canonical_json(content))


async def classify_evidence(
    evidence: TaxonomyEvidence,
    primary: TaxonomyClassifier,
    fallback: TaxonomyClassifier,
) -> tuple[tuple[TaxonomyAssignment, ...], FallbackReason | None, str]:
    first = resolve_classification(await primary.classify(evidence))
    if not first.requires_fallback:
        return first.assignments, None, JEV_MODEL
    second = resolve_classification(await fallback.classify(evidence))
    if second.requires_fallback:
        if (
            first.fallback_reason is FallbackReason.TRANSPORT_ERROR
            and second.fallback_reason is FallbackReason.TRANSPORT_ERROR
        ):
            raise TaxonomyClassificationRetryable("taxonomy_provider_unavailable")
        raise TaxonomyClassificationRefused("taxonomy_classification_unresolved")
    return second.assignments, first.fallback_reason, FALLBACK_MODEL


async def build_report(
    envelope_root: Path,
    manifest: Mapping[str, object],
    primary: TaxonomyClassifier,
    fallback: TaxonomyClassifier,
) -> TaxonomyReport:
    dataset = manifest.get("dataset")
    tasks = manifest.get("tasks")
    if not isinstance(dataset, Mapping) or not isinstance(tasks, list):
        raise TaxonomyClassificationRefused("taxonomy_manifest_invalid")
    evidence_rows: list[tuple[TaxonomyEvidence, str]] = []
    unique: dict[str, TaxonomyEvidence] = {}
    if not all(isinstance(raw_task, Mapping) for raw_task in tasks):
        raise TaxonomyClassificationRefused("taxonomy_manifest_invalid")
    for offset in range(0, len(tasks), _CLASSIFICATION_CONCURRENCY):
        batch = tasks[offset : offset + _CLASSIFICATION_CONCURRENCY]
        evidence_batch = await asyncio.gather(
            *(
                asyncio.to_thread(evidence_from_task, envelope_root, dataset, raw_task)
                for raw_task in batch
            )
        )
        for evidence in evidence_batch:
            digest = evidence_digest(evidence)
            evidence_rows.append((evidence, digest))
            unique.setdefault(digest, evidence)

    cache: dict[
        str, tuple[tuple[TaxonomyAssignment, ...], FallbackReason | None, str]
    ] = {}
    unique_rows = list(unique.items())
    for offset in range(0, len(unique_rows), _CLASSIFICATION_CONCURRENCY):
        batch = unique_rows[offset : offset + _CLASSIFICATION_CONCURRENCY]
        pending: dict[str, asyncio.Task] = {}
        try:
            async with asyncio.TaskGroup() as group:
                pending = {
                    digest: group.create_task(
                        classify_evidence(evidence, primary, fallback)
                    )
                    for digest, evidence in batch
                }
        except* TaxonomyClassificationRetryable as group:
            retryable = next(
                exception
                for exception in group.exceptions
                if isinstance(exception, TaxonomyClassificationRetryable)
            )
            raise TaxonomyClassificationRetryable(str(retryable)) from group
        except* TaxonomyClassificationRefused as group:
            refused = next(
                exception
                for exception in group.exceptions
                if isinstance(exception, TaxonomyClassificationRefused)
            )
            raise TaxonomyClassificationRefused(refused.code) from group
        cache.update((digest, task.result()) for digest, task in pending.items())
    results: list[TaskTaxonomyResult] = []
    for evidence, digest in evidence_rows:
        decision = cache[digest]
        assignments, fallback_reason, model = decision
        results.append(
            TaskTaxonomyResult(
                harbor_name=evidence.title,
                source_task_id=evidence.task_id,
                evidence_digest=digest,
                provider=OPENROUTER_TAXONOMY_PROVIDER,
                requested_model=JEV_MODEL,
                resolved_model=model,
                fallback_reason=(
                    None if fallback_reason is None else fallback_reason.value
                ),
                assignments=assignments,
            )
        )
    return TaxonomyReport(
        taxonomy_version=TAXONOMY_REGISTRY.version,
        classifier_version=CLASSIFIER_VERSION,
        tasks=tuple(results),
    )


def report_from_document(value: object) -> TaxonomyReport:
    if not isinstance(value, Mapping) or set(value) != {
        "format_version",
        "taxonomy_version",
        "classifier_version",
        "tasks",
    }:
        raise TaxonomyClassificationRefused("taxonomy_report_invalid")
    if (
        value["format_version"] != REPORT_FORMAT
        or value["taxonomy_version"] != TAXONOMY_REGISTRY.version
        or value["classifier_version"] != CLASSIFIER_VERSION
        or not isinstance(value["tasks"], list)
    ):
        raise TaxonomyClassificationRefused("taxonomy_report_invalid")
    results: list[TaskTaxonomyResult] = []
    identities: set[str] = set()
    for raw_task in value["tasks"]:
        if not isinstance(raw_task, Mapping) or set(raw_task) != {
            "harbor_name",
            "source_task_id",
            "evidence_digest",
            "provider",
            "requested_model",
            "resolved_model",
            "fallback_reason",
            "assignments",
        }:
            raise TaxonomyClassificationRefused("taxonomy_report_invalid")
        strings = {
            key: raw_task[key]
            for key in (
                "harbor_name",
                "source_task_id",
                "evidence_digest",
                "provider",
                "requested_model",
                "resolved_model",
            )
        }
        if not all(isinstance(item, str) and item for item in strings.values()):
            raise TaxonomyClassificationRefused("taxonomy_report_invalid")
        harbor_name = strings["harbor_name"]
        if harbor_name in identities or not isinstance(raw_task["assignments"], list):
            raise TaxonomyClassificationRefused("taxonomy_report_invalid")
        identities.add(harbor_name)
        assignments: list[TaxonomyAssignment] = []
        primary_axes: set[TaxonomyAxis] = set()
        seen: set[tuple[TaxonomyAxis, str]] = set()
        for raw_assignment in raw_task["assignments"]:
            if not isinstance(raw_assignment, Mapping) or set(raw_assignment) != {
                "axis",
                "key",
                "confidence",
                "primary",
            }:
                raise TaxonomyClassificationRefused("taxonomy_report_invalid")
            try:
                axis = TaxonomyAxis(raw_assignment["axis"])
            except (TypeError, ValueError) as exc:
                raise TaxonomyClassificationRefused("taxonomy_report_invalid") from exc
            key = raw_assignment["key"]
            confidence = raw_assignment["confidence"]
            primary_flag = raw_assignment["primary"]
            if (
                not isinstance(key, str)
                or TAXONOMY_REGISTRY.term(axis, key) is None
                or isinstance(confidence, bool)
                or not isinstance(confidence, (int, float))
                or not 0 <= confidence <= 1
                or not isinstance(primary_flag, bool)
                or (axis, key) in seen
                or (primary_flag and axis in primary_axes)
            ):
                raise TaxonomyClassificationRefused("taxonomy_report_invalid")
            seen.add((axis, key))
            if primary_flag:
                primary_axes.add(axis)
            assignments.append(
                TaxonomyAssignment(axis, key, float(confidence), primary_flag)
            )
        required_primaries = {
            policy.axis
            for policy in TAXONOMY_REGISTRY.policies
            if policy.requires_primary
        }
        materialized = tuple(assignments)
        if primary_axes != required_primaries or not assignments_are_valid(
            materialized
        ):
            raise TaxonomyClassificationRefused("taxonomy_report_invalid")
        fallback_reason = raw_task["fallback_reason"]
        if fallback_reason is not None:
            try:
                fallback_reason = FallbackReason(fallback_reason).value
            except (TypeError, ValueError) as exc:
                raise TaxonomyClassificationRefused("taxonomy_report_invalid") from exc
        results.append(
            TaskTaxonomyResult(
                **strings,
                fallback_reason=fallback_reason,
                assignments=materialized,
            )
        )
    return TaxonomyReport(
        taxonomy_version=TAXONOMY_REGISTRY.version,
        classifier_version=CLASSIFIER_VERSION,
        tasks=tuple(results),
    )


def read_report(path: Path) -> TaxonomyReport:
    try:
        raw, truncated = _regular_bytes(path, _MAX_REPORT_BYTES)
        if truncated:
            raise TaxonomyClassificationRefused("taxonomy_report_invalid")
        document = json.loads(raw)
    except FileNotFoundError:
        raise
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TaxonomyClassificationRefused("taxonomy_report_invalid") from exc
    report = report_from_document(document)
    if raw != report.report_bytes:
        raise TaxonomyClassificationRefused("taxonomy_report_invalid")
    return report


def write_report(path: Path, report: TaxonomyReport) -> None:
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    temporary = Path(temporary_name)
    try:
        try:
            data = report.report_bytes
            view = memoryview(data)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise OSError("incomplete taxonomy report write")
                view = view[written:]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.link(temporary, path, follow_symlinks=False)
        directory = os.open(path.parent, os.O_RDONLY | os.O_CLOEXEC)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def require_report_matches_manifest(
    report: TaxonomyReport, manifest: Mapping[str, object]
) -> None:
    tasks = manifest.get("tasks")
    if not isinstance(tasks, Sequence) or isinstance(tasks, (str, bytes)):
        raise TaxonomyClassificationRefused("taxonomy_manifest_invalid")
    manifest_names = [
        task.get("harbor_name") if isinstance(task, Mapping) else None for task in tasks
    ]
    if manifest_names != [task.harbor_name for task in report.tasks]:
        raise TaxonomyClassificationRefused("taxonomy_report_manifest_mismatch")


__all__ = [
    "REPORT_NAME",
    "TaxonomyClassificationRefused",
    "TaxonomyClassificationRetryable",
    "TaxonomyReport",
    "build_report",
    "read_report",
    "require_report_matches_manifest",
    "write_report",
]
