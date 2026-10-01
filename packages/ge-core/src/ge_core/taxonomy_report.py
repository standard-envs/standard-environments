"""Canonical controlled-taxonomy report schema shared by every ingest path."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass

from ge_core.layer_manifest import digest_bytes
from ge_core.task_taxonomy import (
    OPENROUTER_FALLBACK_MODEL,
    OPENROUTER_JEV_MODEL,
    OPENROUTER_TAXONOMY_PROVIDER,
    TAXONOMY_CLASSIFIER_VERSION,
    TAXONOMY_REGISTRY,
    TAXONOMY_REPORT_FORMAT,
    FallbackReason,
    TaxonomyAssignment,
    TaxonomyAxis,
    assignments_are_valid,
    is_subscription_route,
)

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}").fullmatch


class TaxonomyReportInvalid(ValueError):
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
            "format_version": TAXONOMY_REPORT_FORMAT,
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
    def low_confidence_total(self) -> int:
        return sum(
            task.fallback_reason == FallbackReason.LOW_CONFIDENCE_BEST_GUESS.value
            for task in self.tasks
        )

    @property
    def report_bytes(self) -> bytes:
        return canonical_taxonomy_report_json(self.document)

    @property
    def digest(self) -> str:
        return digest_bytes(self.report_bytes)


def canonical_taxonomy_report_json(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode() + b"\n"


def _model_revision_matches(model: str, requested: str) -> bool:
    """Recognize a configured model alias or its dated provider revision."""
    return (
        model == requested
        or re.fullmatch(
            re.escape(requested) + r"-(?:[0-9]{8}|[0-9]{4}-[0-9]{2}-[0-9]{2})", model
        )
        is not None
    )


def taxonomy_report_from_document(value: object) -> TaxonomyReport:
    """Validate assignments and exact provenance for configured classifier routes."""
    if not isinstance(value, Mapping) or set(value) != {
        "format_version",
        "taxonomy_version",
        "classifier_version",
        "tasks",
    }:
        raise TaxonomyReportInvalid
    if (
        value["format_version"] != TAXONOMY_REPORT_FORMAT
        or value["taxonomy_version"] != TAXONOMY_REGISTRY.version
        or value["classifier_version"] != TAXONOMY_CLASSIFIER_VERSION
        or not isinstance(value["tasks"], list)
    ):
        raise TaxonomyReportInvalid
    results: list[TaskTaxonomyResult] = []
    identities: set[str] = set()
    required_primaries = {
        policy.axis for policy in TAXONOMY_REGISTRY.policies if policy.requires_primary
    }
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
            raise TaxonomyReportInvalid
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
            raise TaxonomyReportInvalid
        harbor_name = strings["harbor_name"]
        if (
            harbor_name in identities
            or not isinstance(raw_task["assignments"], list)
            or _DIGEST(strings["evidence_digest"]) is None
            or strings["provider"] != OPENROUTER_TAXONOMY_PROVIDER
            or strings["requested_model"] != OPENROUTER_JEV_MODEL
            or not any(
                _model_revision_matches(strings["resolved_model"], model)
                for model in (OPENROUTER_JEV_MODEL, OPENROUTER_FALLBACK_MODEL)
            )
            and not is_subscription_route(strings["resolved_model"])
        ):
            raise TaxonomyReportInvalid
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
                raise TaxonomyReportInvalid
            try:
                axis = TaxonomyAxis(raw_assignment["axis"])
            except (TypeError, ValueError) as exc:
                raise TaxonomyReportInvalid from exc
            key = raw_assignment["key"]
            confidence = raw_assignment["confidence"]
            primary = raw_assignment["primary"]
            if (
                not isinstance(key, str)
                or TAXONOMY_REGISTRY.term(axis, key) is None
                or isinstance(confidence, bool)
                or not isinstance(confidence, (int, float))
                or not 0 <= confidence <= 1
                or not isinstance(primary, bool)
                or (axis, key) in seen
                or (primary and axis in primary_axes)
            ):
                raise TaxonomyReportInvalid
            seen.add((axis, key))
            if primary:
                primary_axes.add(axis)
            assignments.append(
                TaxonomyAssignment(axis, key, float(confidence), primary)
            )
        materialized = tuple(assignments)
        fallback_reason = raw_task["fallback_reason"]
        if fallback_reason is not None:
            try:
                fallback_reason = FallbackReason(fallback_reason).value
            except (TypeError, ValueError) as exc:
                raise TaxonomyReportInvalid from exc
        best_guess = fallback_reason == FallbackReason.LOW_CONFIDENCE_BEST_GUESS.value
        if primary_axes != required_primaries or not assignments_are_valid(
            materialized, allow_low_confidence_primary=best_guess
        ):
            raise TaxonomyReportInvalid
        if not best_guess and _model_revision_matches(
            strings["resolved_model"], OPENROUTER_JEV_MODEL
        ) != (fallback_reason is None):
            raise TaxonomyReportInvalid
        results.append(
            TaskTaxonomyResult(
                **strings,
                fallback_reason=fallback_reason,
                assignments=materialized,
            )
        )
    return TaxonomyReport(
        taxonomy_version=TAXONOMY_REGISTRY.version,
        classifier_version=TAXONOMY_CLASSIFIER_VERSION,
        tasks=tuple(results),
    )


__all__ = [
    "TaskTaxonomyResult",
    "TaxonomyReport",
    "TaxonomyReportInvalid",
    "canonical_taxonomy_report_json",
    "taxonomy_report_from_document",
]
