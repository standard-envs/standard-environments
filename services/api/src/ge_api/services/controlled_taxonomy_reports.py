"""Result models shared by controlled-taxonomy rollout services."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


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

    @property
    def complete(self) -> bool:
        return self.reachable_pending == 0 and self.latest_unresolved == 0


__all__ = [
    "ControlledBackfillAssignmentReport",
    "ControlledBackfillReport",
    "ControlledBackfillTaskReport",
    "ControlledTaxonomyStatus",
]
