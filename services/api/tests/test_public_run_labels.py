"""The public site's graded-run labels give the web's answers: the web's table test
reads the same fixture, so a change to either side fails until both agree."""

import json
from pathlib import Path

import pytest

from ge_api.schemas import RunRead
from ge_api.services.public_run_labels import (
    cost_label,
    harness_label,
    model_label,
    reasoning_label,
    tokens_label,
)

CASES = json.loads(
    (Path(__file__).parent / "fixtures" / "public_run_labels.json").read_text()
)


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["name"])
def test_each_label_matches_the_web(case) -> None:
    """Every label of one run row, from the run and its best trial's evidence."""
    run = RunRead.model_validate(case["run"])
    evidence = next(iter(run.trial_summaries.values()), None)
    assert {
        "model": model_label(run),
        "harness": harness_label(run),
        "reasoning": reasoning_label(run),
        "tokens": tokens_label(evidence),
        "cost": cost_label(evidence),
    } == case["expected"]
