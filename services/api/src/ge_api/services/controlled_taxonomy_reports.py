"""Result models shared by controlled-taxonomy rollout services."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from ge_core.task_taxonomy import (
    ClassificationResolution,
    ClassifierUsage,
    FallbackReason,
    TaxonomyAssignment,
    TaxonomyAxis,
    assignments_are_valid,
)


@dataclass(frozen=True, slots=True)
class ControlledBackfillAssignmentReport:
    axis: str
    key: str
    confidence: float
    primary: bool


@dataclass(frozen=True, slots=True)
class ControlledBackfillTaskReport:
    task_id: str
    evidence_digest: str
    status: str
    resolved_model: str
    fallback_reason: str | None
    reused: bool
    model_calls: int
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal
    cost_complete: bool
    request_ids: tuple[str, ...]
    assignments: tuple[ControlledBackfillAssignmentReport, ...]
    classification_id: str | None = None


@dataclass(frozen=True, slots=True)
class ControlledBackfillReport:
    apply: bool
    selected: int
    classified: int
    fallback: int
    reused: int
    unresolved: int
    remaining: int
    model_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: Decimal = Decimal(0)
    cost_complete: bool = True
    tasks: tuple[ControlledBackfillTaskReport, ...] = ()


@dataclass(frozen=True, slots=True)
class ControlledReplayDecision:
    resolution: ClassificationResolution
    fallback_reason: FallbackReason | None
    resolved_model: str
    usages: tuple[ClassifierUsage, ...]
    model_calls: int
    cost_complete: bool


def replay_decision_from_report(
    report: ControlledBackfillTaskReport,
) -> ControlledReplayDecision:
    try:
        fallback_reason = (
            None
            if report.fallback_reason is None
            else FallbackReason(report.fallback_reason)
        )
        assignments = tuple(
            TaxonomyAssignment(
                axis=TaxonomyAxis(item.axis),
                key=item.key,
                confidence=item.confidence,
                primary=item.primary,
            )
            for item in report.assignments
        )
    except ValueError as exc:
        raise ValueError("invalid replayed taxonomy task report") from exc
    if assignments:
        if not assignments_are_valid(
            assignments,
            allow_low_confidence_primary=(
                fallback_reason is FallbackReason.LOW_CONFIDENCE_BEST_GUESS
            ),
        ):
            raise ValueError("invalid replayed taxonomy task report")
        resolution = ClassificationResolution(assignments=assignments)
    elif fallback_reason in {
        FallbackReason.ACCOUNTING_ERROR,
        FallbackReason.EVIDENCE_UNAVAILABLE,
        FallbackReason.PROVIDER_REJECTED,
    }:
        resolution = ClassificationResolution(fallback_reason=fallback_reason)
    else:
        raise ValueError("incomplete replayed taxonomy task report")
    request_ids: tuple[str | None, ...] = report.request_ids or (None,)
    usages = (
        ClassifierUsage(
            input_tokens=report.input_tokens,
            output_tokens=report.output_tokens,
            cost_usd=report.cost_usd,
            model=report.resolved_model,
            request_id=request_ids[0],
        ),
        *(ClassifierUsage(request_id=value) for value in request_ids[1:]),
    )
    return ControlledReplayDecision(
        resolution=resolution,
        fallback_reason=(fallback_reason if assignments else None),
        resolved_model=report.resolved_model,
        usages=usages,
        model_calls=report.model_calls,
        cost_complete=report.cost_complete,
    )


@dataclass(frozen=True, slots=True)
class ControlledTaxonomyStatus:
    current_total: int
    current_assigned: int
    current_pending: int
    reachable_total: int
    reachable_assigned: int
    reachable_pending: int
    accepted_runs: int
    unresolved_runs: int
    latest_unresolved: int
    reused_runs: int
    fallback_runs: int
    recorded_cost_usd: Decimal
    unknown_cost_runs: int = 0

    @property
    def complete(self) -> bool:
        return self.reachable_pending == 0 and self.latest_unresolved == 0


__all__ = [
    "ControlledBackfillAssignmentReport",
    "ControlledBackfillReport",
    "ControlledBackfillTaskReport",
    "ControlledReplayDecision",
    "ControlledTaxonomyStatus",
    "replay_decision_from_report",
]
