"""Retained estimates preserve complete per-call evidence and its provenance."""

import pytest

from ge_core.harbor.trajectory_metrics import trajectory_metrics


@pytest.mark.parametrize("invalid", [None, -1, True, "0.3", float("nan"), float("inf")])
def test_invalid_sealed_estimate_falls_back_to_complete_calls(invalid: object) -> None:
    """An unusable tagged total cannot hide valid estimated call costs."""
    metrics = trajectory_metrics(
        {
            "final_metrics": {
                "total_cost_usd": invalid,
                "extra": {"cost_source": "litellm_estimate"},
            },
            "steps": [
                {"source": "agent", "metrics": {"cost_usd": 0.125}},
                {"source": "agent", "metrics": {"cost_usd": 0.375}},
                {"source": "user", "metrics": {"cost_usd": 99}},
            ],
        }
    )

    assert metrics["estimated_cost_usd"] == 0.5
    assert "total_cost_usd" not in metrics
    assert metrics["extra"]["cost_source"] == "litellm_estimate"


@pytest.mark.parametrize("sealed", [0, 0.75])
def test_valid_sealed_estimate_precedes_call_costs(sealed: float) -> None:
    """Valid sealed totals, including zero, remain authoritative estimates."""
    metrics = trajectory_metrics(
        {
            "final_metrics": {
                "total_cost_usd": sealed,
                "extra": {"cost_source": "litellm_estimate"},
            },
            "steps": [{"source": "agent", "metrics": {"cost_usd": 99}}],
        }
    )
    assert metrics["estimated_cost_usd"] == sealed
    assert "total_cost_usd" not in metrics


@pytest.mark.parametrize("calls", [[0.125, None], [1e308, 1e308]])
def test_unusable_call_estimate_does_not_claim_complete_cost(calls: list) -> None:
    """Missing or overflowing call totals cannot become a complete estimate."""
    metrics = trajectory_metrics(
        {
            "final_metrics": {"extra": {"cost_source": "litellm_estimate"}},
            "steps": [
                {"source": "agent", "metrics": {"cost_usd": cost}} for cost in calls
            ],
        }
    )
    assert "estimated_cost_usd" not in metrics
    assert "total_cost_usd" not in metrics
