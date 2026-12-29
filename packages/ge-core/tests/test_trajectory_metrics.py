"""Retained estimates preserve complete per-call evidence and its provenance."""

import pytest

from ge_core.harbor.trajectory_metrics import (
    trajectory_metrics,
    with_known_trial_cost,
)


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


def _terminus_document(*writes: int | None) -> dict:
    """An ATIF trajectory whose agent steps carry Harbor's per-call write count."""
    steps = [{"step_id": 1, "source": "user", "message": "task"}]
    for index, written in enumerate(writes, start=2):
        metrics: dict[str, object] = {
            "prompt_tokens": 1000,
            "completion_tokens": 10,
            "cached_tokens": 0,
        }
        if written is not None:
            metrics["extra"] = {"cache_write_input_tokens": written}
        steps.append(
            {"step_id": index, "source": "agent", "message": "ok", "metrics": metrics}
        )
    return {"schema_version": "ATIF-v1.8", "steps": steps}


def _retained_summary(*documents: dict) -> dict:
    """The retained summary as `retained_agent_metadata` stores it on a trial."""
    return {
        "total_trajectories": len(documents),
        "trajectories": [
            {"name": f"agent-{i}", "metrics": trajectory_metrics(document)}
            for i, document in enumerate(documents)
        ],
    }


def test_retained_cache_writes_sums_every_trajectorys_writes() -> None:
    """Every trajectory's write total adds into the trial's count."""
    from ge_core.harbor.trajectory_metrics import retained_cache_writes

    summary = _retained_summary(_terminus_document(2000, 0), _terminus_document(300))

    assert retained_cache_writes(summary) == 2300


@pytest.mark.parametrize(
    "summary",
    [
        None,
        _retained_summary(_terminus_document(2000, None)),
        _retained_summary(_terminus_document(None)),
        {**_retained_summary(_terminus_document(5)), "total_trajectories": 2},
        {
            **_retained_summary(_terminus_document(5)),
            "missing_trajectory_inventory": True,
        },
    ],
)
def test_retained_cache_writes_is_unknown_unless_every_call_reports(summary) -> None:
    """A missing, partial or short inventory leaves the count unknown."""
    from ge_core.harbor.trajectory_metrics import retained_cache_writes

    assert retained_cache_writes(summary) is None


def test_retained_cache_writes_reads_claude_codes_sealed_creation_total() -> None:
    """Claude Code's ATIF seals writes as total_cache_creation_input_tokens, which
    the projection keeps under that name."""
    from ge_core.harbor.trajectory_metrics import retained_cache_writes

    document = {
        "schema_version": "ATIF-v1.8",
        "steps": [],
        "final_metrics": {
            "total_prompt_tokens": 5000,
            "total_cached_tokens": 3000,
            "total_completion_tokens": 40,
            "extra": {"total_cache_creation_input_tokens": 1500},
        },
    }

    assert retained_cache_writes(_retained_summary(document)) == 1500


def test_checked_cache_writes_returns_the_total_when_it_fits_the_input() -> None:
    """Claude Code's sealed creation total is kept when reads plus writes fit."""
    from ge_core.harbor.trajectory_metrics import checked_cache_writes

    document = {
        "schema_version": "ATIF-v1.8",
        "steps": [],
        "final_metrics": {
            "total_prompt_tokens": 5000,
            "total_cached_tokens": 3000,
            "total_completion_tokens": 40,
            "extra": {"total_cache_creation_input_tokens": 1500},
        },
    }

    assert (
        checked_cache_writes(_retained_summary(document), n_input=5000, n_cache=3000)
        == 1500
    )


def test_checked_cache_writes_keeps_a_total_that_exactly_fills_the_input() -> None:
    """Reads plus writes may use the whole input; only a larger total is dropped."""
    from ge_core.harbor.trajectory_metrics import checked_cache_writes

    document = {
        "schema_version": "ATIF-v1.8",
        "steps": [],
        "final_metrics": {
            "total_prompt_tokens": 5000,
            "total_cached_tokens": 3500,
            "total_completion_tokens": 40,
            "extra": {"total_cache_creation_input_tokens": 1500},
        },
    }

    assert (
        checked_cache_writes(_retained_summary(document), n_input=5000, n_cache=3500)
        == 1500
    )


def test_checked_cache_writes_is_none_when_reads_plus_writes_exceed_input() -> None:
    """Codex's sealed write total is dropped when it cannot fit inside the input."""
    from ge_core.harbor.trajectory_metrics import checked_cache_writes

    document = {
        "schema_version": "ATIF-v1.8",
        "steps": [],
        "final_metrics": {
            "total_prompt_tokens": 5000,
            "total_cached_tokens": 1000,
            "total_completion_tokens": 40,
            "extra": {"total_cache_write_input_tokens": 4500},
        },
    }

    assert (
        checked_cache_writes(_retained_summary(document), n_input=5000, n_cache=1000)
        is None
    )


def test_checked_cache_writes_is_none_when_any_trajectory_is_silent() -> None:
    """One trajectory that reports no writes leaves the trial total unknown."""
    from ge_core.harbor.trajectory_metrics import checked_cache_writes

    summary = _retained_summary(_terminus_document(2000), _terminus_document(None))

    assert checked_cache_writes(summary, n_input=10000, n_cache=0) is None


def test_served_by_calls_reads_a_provider_count_mapping() -> None:
    """A mapping of provider names to call counts reads back as written."""
    from ge_core.harbor.trajectory_metrics import served_by_calls

    assert served_by_calls({"Wafer": 2, "DeepInfra": 0}) == {"Wafer": 2, "DeepInfra": 0}


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        ["Wafer"],
        {"": 1},
        {"Wafer": -1},
        {"Wafer": True},
        {"Wafer": 1.5},
        {"Wafer": "2"},
        {"Wafer": 2, "DeepInfra": None},
    ],
)
def test_served_by_calls_refuses_a_malformed_mapping(invalid: object) -> None:
    """One bad name or count makes the whole mapping unusable, not partly counted."""
    from ge_core.harbor.trajectory_metrics import served_by_calls

    assert served_by_calls(invalid) is None


@pytest.mark.parametrize(
    ("known", "kept"), [(5.0, False), (0.1 + 0.2, True), (0.2, True)]
)
def test_an_estimate_stays_only_when_it_reaches_the_known_cost(
    known: float, kept: bool
) -> None:
    """A lower one goes with its price notes; a rounding difference is not lower."""
    summary = {
        "total_trajectories": 3,
        "cost_usd_covered_trajectories": 1,
        "estimated_cost_usd": 0.3,
        "estimated_trajectories": 2,
        "pricing_basis": "Frozen catalog token rates",
        "pricing_sources": [{"model_name": "m"}],
    }
    result = with_known_trial_cost(summary, known)
    assert result["known_cost_usd"] == known
    assert result["estimated_cost_usd"] == (0.3 if kept else None)
    assert result["estimated_trajectories"] == (2 if kept else 0)
    assert (result["pricing_basis"] is not None) is kept
    assert ("pricing_sources" in result) is kept


def test_hub_subtotal_does_not_keep_unrelated_trace_coverage_count() -> None:
    """A partial hub reading has request coverage, even when some traces were priced."""
    from ge_core.harbor.trajectory_metrics import with_measured_trial_cost

    traces = {
        "total_trajectories": 11,
        "cost_usd_covered_trajectories": 4,
        "known_cost_usd": 1.0849,
    }
    partial = with_known_trial_cost(
        traces, 4.6009, known_cost_source="hub", priced_requests=208, total_requests=451
    )
    assert partial["cost_usd_covered_trajectories"] == 0
    assert partial["known_cost_source"] == "hub"
    assert (partial["priced_requests"], partial["total_requests"]) == (208, 451)
    for replaced in (
        with_measured_trial_cost(partial, 5),
        with_known_trial_cost(partial, 6),
    ):
        assert (
            not {"known_cost_source", "priced_requests", "total_requests"}
            & replaced.keys()
        )
