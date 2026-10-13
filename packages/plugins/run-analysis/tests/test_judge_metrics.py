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


@pytest.mark.parametrize("case", [case for case in CASES if "details" in case], ids=lambda c: c["name"])
@pytest.mark.parametrize("wrapped", [False, True])
def test_retained_component_lists_match_indexed_browser_metrics(case, wrapped):
    """RewardKit component arrays retain the same identities as the indexed projection."""
    details = {"rubric": case["details"]} if wrapped else case["details"]
    result = ra_judge_metrics.from_artifacts({"recall": case["recall"], "findings": case["submitted"]}, details)
    assert result == ra_judge_metrics.calculate(case["recall"], case["submitted"], case["criteria"])


@pytest.mark.parametrize("component", [None, "bad", {}, {"criteria": {}}, {"criteria": [None]}])
def test_malformed_component_does_not_turn_partial_matches_into_precision(component):
    """An invalid sibling component keeps match-derived rates unknown."""
    details = {"recall": [{"criteria": [{"id": "bug", "value": 1}]}, component]}
    result = ra_judge_metrics.from_artifacts({"recall": 0.5, "findings": 2}, details)
    assert result["weighted_recall"] == 0.5
    assert result["submitted_findings"] == 2
    assert result["known_bugs"] is None
    assert result["key_precision"] is None
    assert result["key_f1"] is None


def test_team_validator_recall_block_supplies_known_bug_counts():
    """Team tasks nest the validator's recall rubric beside per-reviewer dimensions without recall."""
    case = CASES[0]
    details = {
        "architecture": {"findings": {"criteria": [{"id": "count", "value": 4}]}},
        "validator": {"recall": {"criteria": case["criteria"]}},
    }
    result = ra_judge_metrics.from_artifacts({"recall": case["recall"], "findings": case["submitted"]}, details)
    assert result == ra_judge_metrics.calculate(case["recall"], case["submitted"], case["criteria"])
