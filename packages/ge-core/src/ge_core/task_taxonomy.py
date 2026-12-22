"""Closed benchmark taxonomy contracts and provider-neutral decision policy."""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from enum import StrEnum
from operator import attrgetter

OPENROUTER_TAXONOMY_PROVIDER = "openrouter"
OPENROUTER_JEV_MODEL = "typesafe/jev-1.13"
OPENROUTER_FALLBACK_MODEL = "openai/gpt-5.4-mini"
#: AGY takes the bare family name plus --effort (bin/agy-model-check; 5 of 5 live aspi
#: tasks answered on `gemini-3.8-flash --effort low`), so no `-low` slug is needed.
#: Subscription fallback routes in failover order, `<cli>/<model>[:<effort>]`; the
#: route that answers is the row's resolved_model.
SUBSCRIPTION_ROUTES_DEFAULT = "agy/gemini-3.8-flash:low,codex/gpt-6-sol:low"
_SUBSCRIPTION_ROUTE = re.compile(
    r"(agy|codex)/[A-Za-z0-9][A-Za-z0-9._-]*(:(low|medium|high))?"
)
TAXONOMY_CLASSIFIER_VERSION = "openrouter-jev-1.13+structured-fallback-v3"
TAXONOMY_REPORT_FORMAT = "ge.task-taxonomy-classification/v1"
#: Floor for a primary's confidence, except a low_confidence_best_guess primary;
#: settings may only raise it. Secondaries keep their own 0.90 floor.
TAXONOMY_CONFIDENCE_BAR = 0.75
TAXONOMY_SECONDARY_CONFIDENCE_BAR = 0.90


def is_subscription_route(value: str) -> bool:
    return _SUBSCRIPTION_ROUTE.fullmatch(value) is not None


def parse_subscription_routes(spec: str) -> tuple[str, ...]:
    routes = tuple(part.strip() for part in spec.split(","))
    if not all(is_subscription_route(route) for route in routes):
        raise ValueError(f"invalid taxonomy subscription routes: {spec!r}")
    return routes


class TaxonomyAxis(StrEnum):
    DOMAIN = "domain"
    CAPABILITY = "capability"
    ENVIRONMENT = "environment"


@dataclass(frozen=True, slots=True)
class TaxonomyTerm:
    key: str
    label: str
    definition: str
    axis: TaxonomyAxis
    sort_order: int


@dataclass(frozen=True, slots=True)
class AxisPolicy:
    """Describe an axis's meaning and assignment constraints."""

    axis: TaxonomyAxis
    max_selections: int
    requires_primary: bool
    definition: str = ""


@dataclass(frozen=True, slots=True)
class TaxonomyRegistry:
    version: str
    policies: tuple[AxisPolicy, ...]
    terms: tuple[TaxonomyTerm, ...]

    @property
    def axes(self) -> tuple[TaxonomyAxis, ...]:
        return tuple(policy.axis for policy in self.policies)

    def policy_for(self, axis: TaxonomyAxis) -> AxisPolicy:
        return next(policy for policy in self.policies if policy.axis is axis)

    def terms_for(self, axis: TaxonomyAxis) -> tuple[TaxonomyTerm, ...]:
        return tuple(term for term in self.terms if term.axis is axis)

    def term(self, axis: TaxonomyAxis, key: str) -> TaxonomyTerm | None:
        return next(
            (term for term in self.terms if term.axis is axis and term.key == key),
            None,
        )

    def to_document(self) -> dict[str, object]:
        """Serialize the registry's axes and terms in display order."""
        return {
            "version": self.version,
            "axes": [
                {
                    "axis": policy.axis.value,
                    "max_selections": policy.max_selections,
                    "requires_primary": policy.requires_primary,
                    "terms": [
                        {
                            "key": term.key,
                            "label": term.label,
                            "definition": term.definition,
                        }
                        for term in sorted(
                            self.terms_for(policy.axis),
                            key=attrgetter("sort_order"),
                        )
                    ],
                }
                for policy in self.policies
            ],
        }


def _terms(
    axis: TaxonomyAxis, rows: tuple[tuple[str, str, str], ...]
) -> tuple[TaxonomyTerm, ...]:
    return tuple(
        TaxonomyTerm(
            key=key,
            label=label,
            definition=definition,
            axis=axis,
            sort_order=sort_order,
        )
        for sort_order, (key, label, definition) in enumerate(rows)
    )


_DOMAIN_TERMS = _terms(
    TaxonomyAxis.DOMAIN,
    (
        (
            "general_cross_domain",
            "General & Cross-domain",
            "Broad, interdisciplinary, or everyday knowledge without one "
            "dominant field.",
        ),
        (
            "software_computing",
            "Software & Computing",
            "Computer science, programming, software systems, and information "
            "technology.",
        ),
        (
            "mathematics",
            "Mathematics",
            "Pure and applied mathematics, statistics, logic, and quantitative "
            "methods.",
        ),
        (
            "natural_sciences",
            "Natural Sciences",
            "Biology, chemistry, physics, earth science, and related empirical "
            "sciences.",
        ),
        (
            "engineering",
            "Engineering",
            "Design and analysis of physical, electrical, chemical, and built systems.",
        ),
        (
            "health_medicine",
            "Health & Medicine",
            "Clinical care, biomedical knowledge, public health, and health services.",
        ),
        (
            "business_operations",
            "Business & Operations",
            "Organizations, commerce, supply chains, management, and operational "
            "processes.",
        ),
        (
            "finance_accounting",
            "Finance & Accounting",
            "Financial markets, banking, investment, accounting, and financial "
            "reporting.",
        ),
        (
            "law_public_policy",
            "Law & Public Policy",
            "Legal systems, regulation, government policy, and public administration.",
        ),
        (
            "social_sciences",
            "Social Sciences",
            "Human societies, behavior, institutions, economics, and social research.",
        ),
        (
            "humanities_creative_arts",
            "Humanities & Creative Arts",
            "Language, history, philosophy, culture, literature, and creative "
            "practice.",
        ),
        (
            "cybersecurity",
            "Cybersecurity",
            "Security, privacy, threats, vulnerabilities, and defensive practices.",
        ),
        # Review, shown invalid: Engineering needs no matching exclusion. The classifier
        # reads both definitions together, and this one draws the line between them.
        (
            "robotics",
            "Robotics & Embodied AI",
            "Robot manipulation, locomotion, navigation, control, and embodied "
            "agents acting in a real or simulated world; designing the machine "
            "itself is engineering.",
        ),
    ),
)

_CAPABILITY_TERMS = _terms(
    TaxonomyAxis.CAPABILITY,
    (
        (
            "knowledge_question_answering",
            "Knowledge & Question Answering",
            "Recall or apply knowledge to answer questions accurately.",
        ),
        (
            "research_information_retrieval",
            "Research & Information Retrieval",
            "Find, select, and synthesize information from available sources.",
        ),
        (
            "analysis_reasoning",
            "Analysis & Reasoning",
            "Infer, compare, diagnose, or solve through multi-step reasoning.",
        ),
        (
            "planning_optimization",
            "Planning & Optimization",
            "Construct plans, schedules, routes, or resource-optimal decisions.",
        ),
        (
            "data_analysis_modeling",
            "Data Analysis & Modeling",
            "Transform, analyze, visualize, or model structured and numeric data.",
        ),
        (
            "coding_software_maintenance",
            "Coding & Software Maintenance",
            "Create, modify, debug, test, or review software artifacts.",
        ),
        (
            "scientific_experimentation",
            "Scientific Experimentation",
            "Design, execute, or interpret experiments and scientific procedures.",
        ),
        (
            "perception_multimodal_understanding",
            "Perception & Multimodal Understanding",
            "Interpret images, audio, video, diagrams, or mixed-modal evidence.",
        ),
        (
            "memory_context_management",
            "Memory & Context Management",
            "Retain, retrieve, and organize information across extended interactions.",
        ),
        (
            "tool_api_use",
            "Tool & API Use",
            "Select and invoke tools or programmatic interfaces correctly.",
        ),
        (
            "computer_gui_use",
            "Computer & GUI Use",
            "Operate visual computer interfaces through user-level interactions.",
        ),
        (
            "workflow_execution",
            "Workflow Execution",
            "Complete a multi-step operational process with stateful dependencies.",
        ),
        (
            "content_transformation",
            "Content Transformation",
            "Translate, summarize, extract, rewrite, or reformat supplied content.",
        ),
        (
            "communication_support",
            "Communication & Support",
            "Conduct conversations or produce audience-appropriate guidance and "
            "support.",
        ),
        (
            "games_simulation",
            "Games & Simulation",
            "Act strategically within games, simulations, or rule-bound worlds.",
        ),
        (
            "safety_robustness",
            "Safety & Robustness",
            "Resist harmful, deceptive, adversarial, or distribution-shifted "
            "conditions.",
        ),
    ),
)

_ENVIRONMENT_TERMS = _terms(
    TaxonomyAxis.ENVIRONMENT,
    (
        (
            "text_only",
            "Text-only",
            "A text exchange without an external interactive system.",
        ),
        (
            "terminal_shell",
            "Terminal/Shell",
            "A command-line shell and its accessible processes or filesystem.",
        ),
        (
            "code_repository",
            "Code Repository",
            "A source repository whose files and history form the task state.",
        ),
        (
            "web_browser",
            "Web Browser",
            "Web pages operated or inspected through a browser.",
        ),
        (
            "desktop_gui",
            "Desktop GUI",
            "Native desktop applications operated through a graphical interface.",
        ),
        (
            "api_service",
            "API/Service",
            "A remote or local service operated through a programmatic interface.",
        ),
        (
            "database",
            "Database",
            "A database queried or modified as the primary task environment.",
        ),
        (
            "game_simulator",
            "Game/Simulator",
            "An interactive game or simulated world with evolving state.",
        ),
        (
            "physical_robotic",
            "Physical/Robotic",
            "A physical or robotic system observed or controlled by the agent.",
        ),
    ),
)

TAXONOMY_REGISTRY = TaxonomyRegistry(
    version="v1",
    policies=(
        AxisPolicy(
            TaxonomyAxis.DOMAIN,
            max_selections=3,
            requires_primary=True,
            definition=(
                "Domain is the task's subject matter. Base it on the substantive "
                "request, not the benchmark's name, tools, runtime, or answer format. "
                "Arithmetic within a subject-specific task does not make its domain "
                "mathematics; using APIs, a GUI, or Python does not make its domain "
                "software_computing. Choose general_cross_domain for everyday or "
                "interdisciplinary requests without a dominant specialist subject."
            ),
        ),
        AxisPolicy(
            TaxonomyAxis.CAPABILITY,
            max_selections=5,
            requires_primary=True,
            definition=(
                "Capability is the behavior the task evaluates. Choose the behavior "
                "central to satisfying the substantive request. Incidental answer "
                "serialization, file writing, or tool calls do not override that goal."
            ),
        ),
        AxisPolicy(
            TaxonomyAxis.ENVIRONMENT,
            max_selections=3,
            requires_primary=False,
            definition=(
                "Environment is the interface and external state available to the "
                "agent. Describe the actual task environment separately from the "
                "task's subject matter and evaluated behavior."
            ),
        ),
    ),
    terms=_DOMAIN_TERMS + _CAPABILITY_TERMS + _ENVIRONMENT_TERMS,
)

#: Labels only a user's benchmark takes: the classifier never offers them, so no task
#: carries one and the seeded registry table does not hold them.
_BENCHMARK_TERMS = TAXONOMY_REGISTRY.terms + (
    TaxonomyTerm(
        key="multiple",
        label="Multiple",
        definition="A benchmark spanning more domains than its domain slots can "
        "show. No task carries it.",
        axis=TaxonomyAxis.DOMAIN,
        sort_order=len(_DOMAIN_TERMS),
    ),
)

#: What a user's benchmark labels choose from: the task registry plus its benchmark-only
#: terms, with a capability cap that admits every capability (#1793).
BENCHMARK_TAXONOMY_REGISTRY = TaxonomyRegistry(
    version=TAXONOMY_REGISTRY.version,
    policies=tuple(
        replace(
            policy,
            max_selections=sum(term.axis is policy.axis for term in _BENCHMARK_TERMS),
        )
        if policy.axis is TaxonomyAxis.CAPABILITY
        else policy
        for policy in TAXONOMY_REGISTRY.policies
    ),
    terms=_BENCHMARK_TERMS,
)


@dataclass(frozen=True, slots=True)
class TaxonomyEvidence:
    task_id: str
    benchmark_id: str
    title: str = ""
    summary: str = ""
    instructions: str = ""
    readme: str = ""
    source_labels: tuple[tuple[str, str], ...] = ()
    declared_tools: tuple[str, ...] = ()
    runtime_shape: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class TaxonomyAssignment:
    axis: TaxonomyAxis
    key: str
    confidence: float
    primary: bool


@dataclass(frozen=True, slots=True)
class PrimaryChoice:
    key: str
    confidence: float


@dataclass(frozen=True, slots=True)
class SecondaryScore:
    key: str
    score: float


@dataclass(frozen=True, slots=True)
class AxisDecision:
    axis: TaxonomyAxis
    primary: PrimaryChoice | None = None
    secondary: tuple[SecondaryScore, ...] = ()


class ClassificationError(StrEnum):
    RATE_LIMIT = "rate_limit"
    PERMANENT = "permanent"
    TRANSPORT = "transport"
    SCHEMA = "schema"


@dataclass(frozen=True, slots=True)
class ClassifierUsage:
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: Decimal | None = None
    model: str | None = None
    request_id: str | None = None


@dataclass(frozen=True, slots=True)
class ClassifierResponse:
    """One classifier result, including whether its decision came from replay."""

    decisions: tuple[AxisDecision, ...] = ()
    error: ClassificationError | None = None
    retry_after_seconds: float | None = None
    usage: ClassifierUsage | None = None
    credits_exhausted: bool = False
    in_flight_budget: bool = False
    #: The route that answered, when the classifier picks among several.
    resolved_model: str | None = None
    replayed: bool = False


class FallbackReason(StrEnum):
    ACCOUNTING_ERROR = "accounting_error"
    EVIDENCE_UNAVAILABLE = "evidence_unavailable"
    PROVIDER_REJECTED = "provider_rejected"
    TRANSPORT_ERROR = "transport_error"
    SCHEMA_ERROR = "schema_error"
    LOW_PRIMARY_CONFIDENCE = "low_primary_confidence"
    SECONDARY_NEAR_THRESHOLD = "secondary_near_threshold"
    CAPACITY_EXCEEDED = "capacity_exceeded"
    LOW_CONFIDENCE_BEST_GUESS = "low_confidence_best_guess"


@dataclass(frozen=True, slots=True)
class ClassificationResolution:
    assignments: tuple[TaxonomyAssignment, ...] = ()
    fallback_reason: FallbackReason | None = None

    @property
    def requires_fallback(self) -> bool:
        return self.fallback_reason is not None


def _fallback(reason: FallbackReason) -> ClassificationResolution:
    return ClassificationResolution(fallback_reason=reason)


def _valid_probability(value: float) -> bool:
    return math.isfinite(value) and 0 <= value <= 1


def assignments_are_valid(
    assignments: tuple[TaxonomyAssignment, ...],
    *,
    registry: TaxonomyRegistry = TAXONOMY_REGISTRY,
    minimum_confidence: float = TAXONOMY_CONFIDENCE_BAR,
    allow_low_confidence_primary: bool = False,
) -> bool:
    """Check a materialized assignment set against one registry version."""
    if not _valid_probability(minimum_confidence):
        raise ValueError("minimum confidence must be a probability")
    minimum_confidence = max(minimum_confidence, TAXONOMY_CONFIDENCE_BAR)
    secondary_floor = max(minimum_confidence, TAXONOMY_SECONDARY_CONFIDENCE_BAR)
    seen: set[tuple[TaxonomyAxis, str]] = set()
    primary_axes: set[TaxonomyAxis] = set()
    counts: dict[TaxonomyAxis, int] = {axis: 0 for axis in registry.axes}
    for assignment in assignments:
        identity = (assignment.axis, assignment.key)
        if (
            assignment.axis not in counts
            or registry.term(*identity) is None
            or identity in seen
            or not _valid_probability(assignment.confidence)
            or (
                assignment.primary
                and assignment.confidence < minimum_confidence
                and not allow_low_confidence_primary
            )
            or (not assignment.primary and assignment.confidence < secondary_floor)
            or (assignment.primary and assignment.axis in primary_axes)
        ):
            return False
        seen.add(identity)
        counts[assignment.axis] += 1
        if assignment.primary:
            primary_axes.add(assignment.axis)
    for policy in registry.policies:
        if counts[policy.axis] > policy.max_selections:
            return False
        if policy.requires_primary != (policy.axis in primary_axes):
            return False
    return True


def resolve_classification(
    response: ClassifierResponse,
    *,
    registry: TaxonomyRegistry = TAXONOMY_REGISTRY,
    primary_threshold: float = TAXONOMY_CONFIDENCE_BAR,
    secondary_threshold: float = TAXONOMY_SECONDARY_CONFIDENCE_BAR,
    ambiguity_margin: float = 0.05,
) -> ClassificationResolution:
    """Validate normalized model output and select closed-registry assignments."""
    if not all(
        _valid_probability(value)
        for value in (primary_threshold, secondary_threshold, ambiguity_margin)
    ):
        raise ValueError("thresholds and margins must be probabilities")
    primary_threshold = max(primary_threshold, TAXONOMY_CONFIDENCE_BAR)
    secondary_threshold = max(secondary_threshold, TAXONOMY_SECONDARY_CONFIDENCE_BAR)
    if response.error is ClassificationError.TRANSPORT:
        return _fallback(FallbackReason.TRANSPORT_ERROR)
    if response.error is ClassificationError.PERMANENT:
        return _fallback(FallbackReason.PROVIDER_REJECTED)
    if response.error is not None:
        return _fallback(FallbackReason.SCHEMA_ERROR)

    decisions = {decision.axis: decision for decision in response.decisions}
    if len(decisions) != len(response.decisions) or set(decisions) != set(
        registry.axes
    ):
        return _fallback(FallbackReason.SCHEMA_ERROR)

    assignments: list[TaxonomyAssignment] = []
    for axis in registry.axes:
        policy = registry.policy_for(axis)
        decision = decisions[axis]
        if policy.requires_primary != (decision.primary is not None):
            return _fallback(FallbackReason.SCHEMA_ERROR)

        seen: set[str] = set()
        if decision.primary is not None:
            primary = decision.primary
            if registry.term(axis, primary.key) is None or not _valid_probability(
                primary.confidence
            ):
                return _fallback(FallbackReason.SCHEMA_ERROR)
            if primary.confidence < primary_threshold:
                return _fallback(FallbackReason.LOW_PRIMARY_CONFIDENCE)
            seen.add(primary.key)
            assignments.append(
                TaxonomyAssignment(axis, primary.key, primary.confidence, primary=True)
            )

        for secondary in decision.secondary:
            if (
                secondary.key in seen
                or registry.term(axis, secondary.key) is None
                or not _valid_probability(secondary.score)
            ):
                return _fallback(FallbackReason.SCHEMA_ERROR)
            seen.add(secondary.key)
            if secondary.score >= secondary_threshold:
                assignments.append(
                    TaxonomyAssignment(
                        axis, secondary.key, secondary.score, primary=False
                    )
                )
            elif secondary.score >= secondary_threshold - ambiguity_margin:
                return _fallback(FallbackReason.SECONDARY_NEAR_THRESHOLD)

        selection_count = sum(item.axis is axis for item in assignments)
        if selection_count > policy.max_selections:
            return _fallback(FallbackReason.CAPACITY_EXCEEDED)

    return ClassificationResolution(assignments=tuple(assignments))


def _usable_assignments(
    response: ClassifierResponse,
    registry: TaxonomyRegistry,
    secondary_threshold: float,
) -> tuple[tuple[TaxonomyAssignment, ...], float] | None:
    if response.error is not None:
        return None
    decisions = {decision.axis: decision for decision in response.decisions}
    if len(decisions) != len(response.decisions) or set(decisions) != set(
        registry.axes
    ):
        return None
    assignments: list[TaxonomyAssignment] = []
    weakest = 1.0
    for axis in registry.axes:
        policy = registry.policy_for(axis)
        decision = decisions[axis]
        if policy.requires_primary != (decision.primary is not None):
            return None
        seen: set[str] = set()
        chosen: list[TaxonomyAssignment] = []
        if decision.primary is not None:
            primary = decision.primary
            if registry.term(axis, primary.key) is None or not _valid_probability(
                primary.confidence
            ):
                return None
            seen.add(primary.key)
            weakest = min(weakest, primary.confidence)
            chosen.append(
                TaxonomyAssignment(axis, primary.key, primary.confidence, primary=True)
            )
        secondaries: list[TaxonomyAssignment] = []
        for secondary in decision.secondary:
            if (
                secondary.key in seen
                or registry.term(axis, secondary.key) is None
                or not _valid_probability(secondary.score)
            ):
                return None
            seen.add(secondary.key)
            if secondary.score >= secondary_threshold:
                secondaries.append(
                    TaxonomyAssignment(
                        axis, secondary.key, secondary.score, primary=False
                    )
                )
        secondaries.sort(key=lambda item: -item.confidence)
        chosen.extend(secondaries[: policy.max_selections - len(chosen)])
        assignments.extend(chosen)
    return tuple(assignments), weakest


def best_guess_classification(
    responses: Sequence[ClassifierResponse],
    *,
    registry: TaxonomyRegistry = TAXONOMY_REGISTRY,
    secondary_threshold: float = TAXONOMY_SECONDARY_CONFIDENCE_BAR,
) -> tuple[int, tuple[TaxonomyAssignment, ...]] | None:
    """Pick the response whose weakest primary is strongest, keeping every primary.

    Returns the chosen response's index and its assignments, or None when no
    response carries a structurally valid decision. Earlier responses win ties.
    """
    best: tuple[int, tuple[TaxonomyAssignment, ...], float] | None = None
    for index, response in enumerate(responses):
        usable = _usable_assignments(
            response,
            registry,
            max(secondary_threshold, TAXONOMY_SECONDARY_CONFIDENCE_BAR),
        )
        if usable is not None and (best is None or usable[1] > best[2]):
            best = (index, usable[0], usable[1])
    return None if best is None else (best[0], best[1])


__all__ = [
    "best_guess_classification",
    "AxisDecision",
    "AxisPolicy",
    "BENCHMARK_TAXONOMY_REGISTRY",
    "ClassificationError",
    "ClassificationResolution",
    "ClassifierResponse",
    "ClassifierUsage",
    "FallbackReason",
    "OPENROUTER_FALLBACK_MODEL",
    "SUBSCRIPTION_ROUTES_DEFAULT",
    "is_subscription_route",
    "parse_subscription_routes",
    "OPENROUTER_JEV_MODEL",
    "OPENROUTER_TAXONOMY_PROVIDER",
    "PrimaryChoice",
    "SecondaryScore",
    "TAXONOMY_REGISTRY",
    "TAXONOMY_CLASSIFIER_VERSION",
    "TAXONOMY_CONFIDENCE_BAR",
    "TAXONOMY_SECONDARY_CONFIDENCE_BAR",
    "TAXONOMY_REPORT_FORMAT",
    "TaxonomyAssignment",
    "TaxonomyAxis",
    "TaxonomyEvidence",
    "TaxonomyRegistry",
    "TaxonomyTerm",
    "assignments_are_valid",
    "resolve_classification",
]
