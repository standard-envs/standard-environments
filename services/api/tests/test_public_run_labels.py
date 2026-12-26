"""The public site's graded-run labels give the web's answers: the web's table test
reads the same fixture, so a change to either side fails until both agree."""

import json
from pathlib import Path

import pytest

from ge_api.schemas import RunRead, RunTrialSummaryRead
from ge_api.services.public_run_labels import (
    cost_label,
    harness_label,
    model_label,
    reasoning_label,
    tokens_label,
)
from ge_cli_core.team import TEAM_HARNESS
from ge_core.harbor.provider_support import credentialless_harnesses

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


def test_a_case_covers_each_harness_with_no_effort_of_its_own() -> None:
    """The web lists them by name, so a new control needs its case to fail there."""
    covered = {
        configuration["harness"]
        for case in CASES
        for configuration in case["run"]["evaluation_configurations"]
    }
    assert credentialless_harnesses() | {TEAM_HARNESS} <= covered


def _bare_usage(**changes: object) -> RunTrialSummaryRead:
    """A trial's usage with no token count, cost or retained metrics, then *changes*."""
    summary = next(iter(CASES[0]["run"]["trial_summaries"].values()))
    nothing = dict.fromkeys(
        ("n_input_tokens", "n_cache_tokens", "n_output_tokens", "cost_usd")
    ) | {"retained_metrics": None}
    return RunTrialSummaryRead.model_validate(summary | nothing | changes)


def test_a_trial_that_recorded_no_token_count_shows_a_dash() -> None:
    """With no input, output or cached count there is no total; one count is enough."""
    assert tokens_label(_bare_usage()) == "—"
    assert tokens_label(_bare_usage(n_cache_tokens=5)) == "Total not recorded"


def test_a_trial_with_no_cost_or_estimate_reads_not_recorded() -> None:
    """With no recorded cost, estimate or partial total the cell says so."""
    assert cost_label(_bare_usage()) == "Not recorded"
