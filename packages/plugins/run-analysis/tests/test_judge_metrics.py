"""The browser and retained-artifact extractor share numeric contract fixtures."""

import json
from pathlib import Path

import pytest
import ra_judge_metrics

CASES = json.loads((Path(__file__).parent / "fixtures/judge_metrics.json").read_text())


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["name"])
def test_judge_metric_contract(case):
    """Weighted and count recall remain distinct, and undefined rates stay absent."""
    result = ra_judge_metrics.calculate(case["recall"], case["submitted"], case["criteria"])
    for key, value in case["expected"].items():
        assert result[key] == (pytest.approx(value) if value is not None else None)


def test_rewardkit_nested_rubric_and_standalone_dimension_share_the_contract():
    """Retained RewardKit wrappers do not affect known-bug counts."""
    case = CASES[0]
    reward = {"recall": case["recall"], "findings": case["submitted"]}
    dimension = {"recall": {"criteria": case["criteria"]}}
    assert ra_judge_metrics.from_artifacts(reward, dimension) == ra_judge_metrics.from_artifacts(
        reward, {"rubric": dimension}
    )


def test_malformed_criterion_name_keeps_match_metrics_unknown():
    """Malformed identifiers cannot establish unique known bugs."""
    result = ra_judge_metrics.calculate(0.5, 2, [{"name": {"id": "bug"}, "value": 1}])
    assert result["weighted_recall"] == 0.5
    assert result["key_precision"] is None
