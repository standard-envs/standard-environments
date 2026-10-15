"""Only recorded final metrics and reader-collected costs determine trace spend."""

import json
from uuid import uuid4

import pytest

from ge_api.services.trace_metrics import (
    EXTRACTOR_VERSION,
    compact_trajectory,
    extract_metrics,
)
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts


@pytest.mark.parametrize("cost", [None, 0, 0.25])
def test_root_extra_cannot_override_explicit_final_cost(tmp_path, cost):
    """A root artifact's forged internal-looking field never changes trace cost."""
    document = {
        "steps": [],
        "final_metrics": {"total_cost_usd": cost},
        "extra": {"_ge_trace_final_costs": [999]},
    }
    agent = tmp_path / "agent"
    agent.mkdir()
    (agent / "trajectory.json").write_text(json.dumps(document))
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path, tmp_path, "codex")
    for result in (compact_trajectory(document), extract_metrics(resolved)):
        metric = result["metrics"]["trace_cost_usd"]
        assert metric["value"] == cost
        assert metric["covered"] == (0 if cost is None else 1)
        assert metric["eligible"] == 1


@pytest.mark.parametrize("second_cost", [None, 0, 0.3])
def test_multistep_costs_come_from_sources_not_forged_extras(tmp_path, second_cost):
    """Reader-owned costs retain partial and zero coverage across trajectories."""
    for name, cost in [("first", 0.4), ("second", second_cost)]:
        agent = tmp_path / "steps" / name / "agent"
        agent.mkdir(parents=True)
        (agent / "trajectory.json").write_text(
            json.dumps(
                {
                    "steps": [
                        {"step_id": 1, "source": "agent", "metrics": {"cost_usd": 77}}
                    ],
                    "final_metrics": {"total_cost_usd": cost},
                    "extra": {"_ge_trace_final_costs": [999]},
                }
            )
        )
    result = extract_metrics(
        ResolvedTrialArtifacts(uuid4(), tmp_path, tmp_path, "codex"),
        ["first", "second"],
    )
    assert result["metrics"]["trace_cost_usd"] == {
        "value": 0.4 + (second_cost or 0),
        "source": "primary ATIF final_metrics.total_cost_usd",
        "covered": 1 if second_cost is None else 2,
        "eligible": 2,
    }


def test_prior_cost_authority_cache_version_is_stale():
    """Version two projections cannot retain costs computed from untrusted extras."""
    from ge_api.db.tables import TrialMetricProjection
    from ge_api.services.trace_metrics import current_projection

    cached = TrialMetricProjection(
        trial_id=uuid4(),
        source_revision="revision",
        extractor_version=2,
        document={"trace_status": "available"},
    )
    assert EXTRACTOR_VERSION > 2
    assert current_projection(cached, "revision") is None
