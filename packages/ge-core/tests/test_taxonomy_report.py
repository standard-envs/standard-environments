"""Report provenance accepts dated revisions of configured classifier models."""

import pytest

from ge_core.task_taxonomy import (
    OPENROUTER_FALLBACK_MODEL,
    OPENROUTER_JEV_MODEL,
    OPENROUTER_TAXONOMY_PROVIDER,
    TAXONOMY_CLASSIFIER_VERSION,
    TAXONOMY_REGISTRY,
    TaxonomyAssignment,
    TaxonomyAxis,
)
from ge_core.taxonomy_report import (
    TaskTaxonomyResult,
    TaxonomyReport,
    TaxonomyReportInvalid,
    taxonomy_report_from_document,
)


def _report(model: str, reason: str | None) -> TaxonomyReport:
    """Build a valid report with the provider's returned model identifier."""
    return TaxonomyReport(
        taxonomy_version=TAXONOMY_REGISTRY.version,
        classifier_version=TAXONOMY_CLASSIFIER_VERSION,
        tasks=(
            TaskTaxonomyResult(
                harbor_name="task",
                source_task_id="source",
                evidence_digest="sha256:" + "1" * 64,
                provider=OPENROUTER_TAXONOMY_PROVIDER,
                requested_model=OPENROUTER_JEV_MODEL,
                resolved_model=model,
                fallback_reason=reason,
                assignments=(
                    TaxonomyAssignment(TaxonomyAxis.DOMAIN, "mathematics", 0.98, True),
                    TaxonomyAssignment(
                        TaxonomyAxis.CAPABILITY, "analysis_reasoning", 0.97, True
                    ),
                ),
            ),
        ),
    )


@pytest.mark.parametrize("suffix", ("", "-20260917", "-2026-09-17"))
@pytest.mark.parametrize(
    ("model", "reason"),
    (
        (OPENROUTER_JEV_MODEL, None),
        (OPENROUTER_FALLBACK_MODEL, "low_primary_confidence"),
        (OPENROUTER_JEV_MODEL, "low_confidence_best_guess"),
    ),
)
def test_provider_revision_survives_report_round_trip(model, reason, suffix) -> None:
    """Stable and dated model identifiers retain their exact provenance."""
    report = _report(model + suffix, reason)
    assert taxonomy_report_from_document(report.document) == report


@pytest.mark.parametrize(
    ("model", "reason"),
    (
        (OPENROUTER_JEV_MODEL + "-other", None),
        (OPENROUTER_JEV_MODEL + "-20260917-extra", None),
        ("other/jev-1.13-20260917", None),
        (OPENROUTER_JEV_MODEL + "-20260917", "low_primary_confidence"),
        (OPENROUTER_FALLBACK_MODEL + "-2026-09-17", None),
    ),
)
def test_revision_support_keeps_model_and_route_constraints(model, reason) -> None:
    """Dated revisions do not admit unrelated models or reverse route markers."""
    with pytest.raises(TaxonomyReportInvalid):
        taxonomy_report_from_document(_report(model, reason).document)
