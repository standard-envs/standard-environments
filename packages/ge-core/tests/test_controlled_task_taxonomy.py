from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from ge_core.ports import TaxonomyClassifier
from ge_core.task_taxonomy import (
    BENCHMARK_TAXONOMY_REGISTRY,
    TAXONOMY_CLASSIFIER_VERSION,
    TAXONOMY_CONFIDENCE_BAR,
    TAXONOMY_REGISTRY,
    TAXONOMY_REPORT_FORMAT,
    AxisDecision,
    ClassificationError,
    ClassifierResponse,
    FallbackReason,
    PrimaryChoice,
    SecondaryScore,
    TaxonomyAssignment,
    TaxonomyAxis,
    TaxonomyEvidence,
    assignments_are_valid,
    best_guess_classification,
    resolve_classification,
)
from ge_core.taxonomy_report import (
    TaxonomyReportInvalid,
    taxonomy_report_from_document,
)

EXPECTED_LABELS = {
    TaxonomyAxis.DOMAIN: (
        "General & Cross-domain",
        "Software & Computing",
        "Mathematics",
        "Natural Sciences",
        "Engineering",
        "Health & Medicine",
        "Business & Operations",
        "Finance & Accounting",
        "Law & Public Policy",
        "Social Sciences",
        "Humanities & Creative Arts",
        "Cybersecurity",
        "Robotics & Embodied AI",
    ),
    TaxonomyAxis.CAPABILITY: (
        "Knowledge & Question Answering",
        "Research & Information Retrieval",
        "Analysis & Reasoning",
        "Planning & Optimization",
        "Data Analysis & Modeling",
        "Coding & Software Maintenance",
        "Scientific Experimentation",
        "Perception & Multimodal Understanding",
        "Memory & Context Management",
        "Tool & API Use",
        "Computer & GUI Use",
        "Workflow Execution",
        "Content Transformation",
        "Communication & Support",
        "Games & Simulation",
        "Safety & Robustness",
    ),
    TaxonomyAxis.ENVIRONMENT: (
        "Text-only",
        "Terminal/Shell",
        "Code Repository",
        "Web Browser",
        "Desktop GUI",
        "API/Service",
        "Database",
        "Game/Simulator",
        "Physical/Robotic",
    ),
}


def _successful_response(
    *,
    domain_confidence: float = 0.98,
    domain_secondaries: tuple[SecondaryScore, ...] = (),
) -> ClassifierResponse:
    return ClassifierResponse(
        decisions=(
            AxisDecision(
                axis=TaxonomyAxis.DOMAIN,
                primary=PrimaryChoice("natural_sciences", domain_confidence),
                secondary=domain_secondaries,
            ),
            AxisDecision(
                axis=TaxonomyAxis.CAPABILITY,
                primary=PrimaryChoice("scientific_experimentation", 0.97),
                secondary=(SecondaryScore("analysis_reasoning", 0.96),),
            ),
            AxisDecision(
                axis=TaxonomyAxis.ENVIRONMENT,
                secondary=(SecondaryScore("text_only", 0.99),),
            ),
        )
    )


def test_v1_registry_is_closed_ordered_and_uses_expected_limits() -> None:
    assert TAXONOMY_REGISTRY.version == "v1"
    assert TAXONOMY_REGISTRY.axes == tuple(TaxonomyAxis)
    assert {
        axis: tuple(term.label for term in TAXONOMY_REGISTRY.terms_for(axis))
        for axis in TaxonomyAxis
    } == EXPECTED_LABELS
    assert [
        term.sort_order
        for axis in TaxonomyAxis
        for term in TAXONOMY_REGISTRY.terms_for(axis)
    ] == [order for axis in TaxonomyAxis for order in range(len(EXPECTED_LABELS[axis]))]
    assert TAXONOMY_REGISTRY.policy_for(TaxonomyAxis.DOMAIN).max_selections == 3
    assert TAXONOMY_REGISTRY.policy_for(TaxonomyAxis.CAPABILITY).max_selections == 5
    assert TAXONOMY_REGISTRY.policy_for(TaxonomyAxis.ENVIRONMENT).max_selections == 3
    assert TAXONOMY_REGISTRY.policy_for(TaxonomyAxis.DOMAIN).requires_primary
    assert TAXONOMY_REGISTRY.policy_for(TaxonomyAxis.CAPABILITY).requires_primary
    assert not TAXONOMY_REGISTRY.policy_for(TaxonomyAxis.ENVIRONMENT).requires_primary
    assert all(term.definition for term in TAXONOMY_REGISTRY.terms)
    assert len({term.key for term in TAXONOMY_REGISTRY.terms}) == len(
        TAXONOMY_REGISTRY.terms
    )


def test_answers_given_before_robotics_was_offered_are_refused() -> None:
    """A stored v2 report answered a question without robotics, so it is not current."""
    report = {
        "format_version": TAXONOMY_REPORT_FORMAT,
        "taxonomy_version": TAXONOMY_REGISTRY.version,
        "classifier_version": "openrouter-jev-1.13+structured-fallback-v2",
        "tasks": [],
    }
    with pytest.raises(TaxonomyReportInvalid):
        taxonomy_report_from_document(report)
    current = {**report, "classifier_version": TAXONOMY_CLASSIFIER_VERSION}
    assert taxonomy_report_from_document(current).tasks == ()


def test_benchmark_registry_adds_multiple_and_every_capability() -> None:
    """A benchmark may say Multiple and name every capability; a task can do neither."""
    benchmark = BENCHMARK_TAXONOMY_REGISTRY
    multiple = benchmark.term(TaxonomyAxis.DOMAIN, "multiple")
    assert multiple is not None and multiple.label == "Multiple"
    assert multiple.sort_order == len(EXPECTED_LABELS[TaxonomyAxis.DOMAIN])
    assert TAXONOMY_REGISTRY.term(TaxonomyAxis.DOMAIN, "multiple") is None
    assert set(benchmark.terms) == set(TAXONOMY_REGISTRY.terms) | {multiple}
    assert benchmark.version == TAXONOMY_REGISTRY.version
    capability = benchmark.policy_for(TaxonomyAxis.CAPABILITY)
    assert capability.max_selections == len(EXPECTED_LABELS[TaxonomyAxis.CAPABILITY])
    for axis in (TaxonomyAxis.DOMAIN, TaxonomyAxis.ENVIRONMENT):
        assert benchmark.policy_for(axis) == TAXONOMY_REGISTRY.policy_for(axis)


def test_contracts_are_immutable_and_classifier_port_is_structural() -> None:
    evidence = TaxonomyEvidence(
        task_id="task-1",
        benchmark_id="chemistry",
        title="Plan a synthesis",
        instructions="Propose a route for the target compound.",
        source_labels=(("domain", "organic synthesis"),),
    )
    with pytest.raises(FrozenInstanceError):
        evidence.title = "changed"  # type: ignore[misc]

    class Classifier:
        async def classify(self, request: TaxonomyEvidence) -> ClassifierResponse:
            del request
            return _successful_response()

    assert isinstance(Classifier(), TaxonomyClassifier)


def test_resolve_classification_selects_primary_and_thresholded_secondaries() -> None:
    result = resolve_classification(
        _successful_response(
            domain_secondaries=(
                SecondaryScore("engineering", 0.94),
                SecondaryScore("mathematics", 0.84),
            )
        )
    )

    assert result.fallback_reason is None
    assert [assignment.key for assignment in result.assignments] == [
        "natural_sciences",
        "engineering",
        "scientific_experimentation",
        "analysis_reasoning",
        "text_only",
    ]
    assert [
        assignment.key for assignment in result.assignments if assignment.primary
    ] == ["natural_sciences", "scientific_experimentation"]


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (
            ClassifierResponse(error=ClassificationError.TRANSPORT),
            FallbackReason.TRANSPORT_ERROR,
        ),
        (
            ClassifierResponse(error=ClassificationError.SCHEMA),
            FallbackReason.SCHEMA_ERROR,
        ),
        (
            _successful_response(domain_confidence=0.74),
            FallbackReason.LOW_PRIMARY_CONFIDENCE,
        ),
        (
            _successful_response(
                domain_secondaries=(SecondaryScore("engineering", 0.87),)
            ),
            FallbackReason.SECONDARY_NEAR_THRESHOLD,
        ),
        (
            _successful_response(
                domain_secondaries=(
                    SecondaryScore("engineering", 0.99),
                    SecondaryScore("mathematics", 0.98),
                    SecondaryScore("health_medicine", 0.97),
                )
            ),
            FallbackReason.CAPACITY_EXCEEDED,
        ),
    ],
)
def test_resolve_classification_requires_fallback(
    response: ClassifierResponse, reason: FallbackReason
) -> None:
    result = resolve_classification(response)

    assert result.assignments == ()
    assert result.fallback_reason is reason


def test_secondary_threshold_has_a_point_nine_floor() -> None:
    result = resolve_classification(
        _successful_response(domain_secondaries=(SecondaryScore("engineering", 0.86),)),
        secondary_threshold=0.80,
    )

    assert result.fallback_reason is FallbackReason.SECONDARY_NEAR_THRESHOLD


@pytest.mark.parametrize(
    "response",
    [
        ClassifierResponse(
            decisions=(
                AxisDecision(
                    axis=TaxonomyAxis.DOMAIN,
                    primary=PrimaryChoice("unknown", 0.99),
                ),
            )
        ),
        ClassifierResponse(
            decisions=(
                AxisDecision(
                    axis=TaxonomyAxis.DOMAIN,
                    primary=PrimaryChoice("natural_sciences", 0.99),
                ),
                AxisDecision(
                    axis=TaxonomyAxis.DOMAIN,
                    primary=PrimaryChoice("mathematics", 0.99),
                ),
            )
        ),
        ClassifierResponse(
            decisions=(
                AxisDecision(axis=TaxonomyAxis.DOMAIN, primary=None),
                AxisDecision(
                    axis=TaxonomyAxis.CAPABILITY,
                    primary=PrimaryChoice("analysis_reasoning", 0.99),
                ),
                AxisDecision(axis=TaxonomyAxis.ENVIRONMENT),
            )
        ),
    ],
)
def test_invalid_or_incomplete_decisions_are_schema_failures(
    response: ClassifierResponse,
) -> None:
    result = resolve_classification(response)

    assert result.assignments == ()
    assert result.fallback_reason is FallbackReason.SCHEMA_ERROR


def test_materialized_assignments_enforce_confidence_and_axis_capacity() -> None:
    valid = (
        TaxonomyAssignment(TaxonomyAxis.DOMAIN, "natural_sciences", 0.98, True),
        TaxonomyAssignment(TaxonomyAxis.CAPABILITY, "analysis_reasoning", 0.97, True),
        TaxonomyAssignment(TaxonomyAxis.ENVIRONMENT, "text_only", 0.96, False),
    )

    assert assignments_are_valid(valid)
    assert not assignments_are_valid(
        (*valid, TaxonomyAssignment(TaxonomyAxis.DOMAIN, "engineering", 0.89, False))
    )
    assert not assignments_are_valid(
        (
            *valid,
            TaxonomyAssignment(TaxonomyAxis.DOMAIN, "engineering", 0.99, False),
            TaxonomyAssignment(TaxonomyAxis.DOMAIN, "mathematics", 0.98, False),
            TaxonomyAssignment(TaxonomyAxis.DOMAIN, "health_medicine", 0.97, False),
        )
    )


def _decisions(domain: float, secondary: float = 0.95) -> ClassifierResponse:
    return ClassifierResponse(
        decisions=(
            AxisDecision(
                TaxonomyAxis.DOMAIN,
                primary=PrimaryChoice("natural_sciences", domain),
                secondary=(SecondaryScore("engineering", secondary),),
            ),
            AxisDecision(
                TaxonomyAxis.CAPABILITY,
                primary=PrimaryChoice("analysis_reasoning", 0.97),
            ),
            AxisDecision(
                TaxonomyAxis.ENVIRONMENT,
                secondary=(SecondaryScore("text_only", 0.96),),
            ),
        )
    )


def test_best_guess_keeps_primaries_and_only_confident_secondaries() -> None:
    weak = _decisions(0.51, secondary=0.70)

    assert resolve_classification(weak).requires_fallback
    guess = best_guess_classification((weak,))

    assert guess is not None
    index, assignments = guess
    assert index == 0
    assert assignments_are_valid(assignments, allow_low_confidence_primary=True)
    assert not assignments_are_valid(assignments)
    assert {(item.key, item.primary) for item in assignments} == {
        ("natural_sciences", True),
        ("analysis_reasoning", True),
        ("text_only", False),
    }


def test_best_guess_prefers_the_response_with_the_strongest_weakest_primary() -> None:
    responses = (_decisions(0.40), ClassifierResponse(error=ClassificationError.SCHEMA))
    assert best_guess_classification(responses) is not None
    assert best_guess_classification(responses[1:]) is None
    stronger = (_decisions(0.40), _decisions(0.80), _decisions(0.80))
    index, _ = best_guess_classification(stronger) or (-1, ())
    assert index == 1


def test_best_guess_rejects_structurally_invalid_decisions() -> None:
    missing_primary = ClassifierResponse(
        decisions=(
            AxisDecision(TaxonomyAxis.DOMAIN),
            AxisDecision(TaxonomyAxis.CAPABILITY),
            AxisDecision(TaxonomyAxis.ENVIRONMENT),
        )
    )

    assert best_guess_classification((missing_primary,)) is None


def test_primary_bar_is_point_seven_five() -> None:
    assert TAXONOMY_CONFIDENCE_BAR == 0.75
    assert resolve_classification(
        _successful_response(domain_confidence=0.80)
    ).assignments
    assert (
        resolve_classification(
            _successful_response(domain_confidence=0.70)
        ).fallback_reason
        is FallbackReason.LOW_PRIMARY_CONFIDENCE
    )
    assert (
        resolve_classification(
            _successful_response(domain_confidence=0.72), primary_threshold=0.60
        ).fallback_reason
        is FallbackReason.LOW_PRIMARY_CONFIDENCE
    )


def test_secondaries_keep_the_point_nine_bar() -> None:
    result = resolve_classification(
        _successful_response(
            domain_secondaries=(
                SecondaryScore("engineering", 0.82),
                SecondaryScore("mathematics", 0.80),
                SecondaryScore("health_medicine", 0.78),
            )
        )
    )

    assert result.fallback_reason is None
    assert [
        item.key for item in result.assignments if item.axis is TaxonomyAxis.DOMAIN
    ] == ["natural_sciences"]


def test_validator_takes_a_point_eight_primary_and_marks_only_below_the_bar() -> None:
    def rows(domain: float) -> tuple[TaxonomyAssignment, ...]:
        return (
            TaxonomyAssignment(TaxonomyAxis.DOMAIN, "natural_sciences", domain, True),
            TaxonomyAssignment(
                TaxonomyAxis.CAPABILITY, "analysis_reasoning", 0.97, True
            ),
        )

    assert assignments_are_valid(rows(0.80))
    assert not assignments_are_valid(rows(0.74))
    assert assignments_are_valid(rows(0.74), allow_low_confidence_primary=True)
    assert not assignments_are_valid(rows(0.74), minimum_confidence=0.60)
    assert not assignments_are_valid(
        (
            *rows(0.80),
            TaxonomyAssignment(TaxonomyAxis.DOMAIN, "engineering", 0.80, False),
        ),
        allow_low_confidence_primary=True,
    )
