from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import MISSING, fields, replace

import pytest

from ge_core.comparison_fingerprint import (
    AttemptPolicy,
    BenchmarkIdentity,
    CanonicalValue,
    ComparisonInputs,
    HarnessIdentity,
    JudgeIdentity,
    ModelIdentity,
    build_comparison_fingerprint,
)


def _inputs(
    *,
    normalized_params: Mapping[str, CanonicalValue] | None = None,
    normalized_config: Mapping[str, CanonicalValue] | None = None,
) -> ComparisonInputs:
    return ComparisonInputs(
        benchmark=BenchmarkIdentity(
            dataset_digest="sha256:" + "a" * 64,
            task_set_digest="sha256:" + "b" * 64,
        ),
        model=ModelIdentity(
            provider_id="openrouter",
            resolved_model_id="openai/gpt-5",
        ),
        harness=HarnessIdentity(
            harness_id="harbor",
            normalized_params=normalized_params
            if normalized_params is not None
            else {"temperature": 0, "tools": ["shell", "patch"]},
        ),
        judge=JudgeIdentity(
            provider_id="openrouter",
            resolved_model_id="openai/gpt-5-mini",
            normalized_config=normalized_config
            if normalized_config is not None
            else {"rubric": "v2", "temperature": 0},
        ),
        grader_verifier_digest="sha256:" + "c" * 64,
        environment_capability_tier="docker-standard-v1",
        attempt_policy=AttemptPolicy(policy_id="harbor-n-attempts", n_attempts=4),
    )


def test_builds_versioned_sha256_fingerprint() -> None:
    inputs = _inputs()

    fingerprint = build_comparison_fingerprint(inputs)

    assert fingerprint.version == "ge.comparison-fingerprint/v1"
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", fingerprint.digest)
    assert (
        fingerprint.digest
        == "sha256:b2278f2452b7e52cd8bf5b7345a5d28834761601e7ed512e549e26bbf48760bd"
    )


def test_mapping_order_does_not_change_fingerprint() -> None:
    first = _inputs(
        normalized_params={"temperature": 0, "nested": {"b": 2, "a": 1}},
        normalized_config={"rubric": "v2", "temperature": 0},
    )
    reordered = _inputs(
        normalized_params={"nested": {"a": 1, "b": 2}, "temperature": 0},
        normalized_config={"temperature": 0, "rubric": "v2"},
    )

    assert build_comparison_fingerprint(first) == build_comparison_fingerprint(
        reordered
    )


def test_canonicalizes_equivalent_parameter_representations() -> None:
    first = _inputs(
        normalized_params={"temperature": 1.0, "stop": ("DONE", "STOP")},
        normalized_config={"weights": {"correctness": 1.0}},
    )
    equivalent = _inputs(
        normalized_params={"temperature": 1, "stop": ["DONE", "STOP"]},
        normalized_config={"weights": {"correctness": 1}},
    )

    assert build_comparison_fingerprint(first) == build_comparison_fingerprint(
        equivalent
    )


def test_identity_named_projection_values_remain_digest_significant() -> None:
    baseline = _inputs(
        normalized_params={"routing": {"user_id": "user-1"}},
        normalized_config={"audit": {"submitted_by": "principal-1"}},
    )
    changed_harness = _inputs(
        normalized_params={"routing": {"user_id": "user-2"}},
        normalized_config={"audit": {"submitted_by": "principal-1"}},
    )
    changed_judge = _inputs(
        normalized_params={"routing": {"user_id": "user-1"}},
        normalized_config={"audit": {"submitted_by": "principal-2"}},
    )
    baseline_fingerprint = build_comparison_fingerprint(baseline)

    assert build_comparison_fingerprint(changed_harness) != baseline_fingerprint
    assert build_comparison_fingerprint(changed_judge) != baseline_fingerprint


def test_every_comparison_axis_changes_the_fingerprint() -> None:
    baseline = _inputs()
    variants = {
        "dataset digest": replace(
            baseline,
            benchmark=replace(baseline.benchmark, dataset_digest="sha256:" + "d" * 64),
        ),
        "task-set digest": replace(
            baseline,
            benchmark=replace(baseline.benchmark, task_set_digest="sha256:" + "d" * 64),
        ),
        "model provider": replace(
            baseline,
            model=replace(baseline.model, provider_id="vertex"),
        ),
        "resolved model": replace(
            baseline,
            model=replace(baseline.model, resolved_model_id="google/gemini-2.5-pro"),
        ),
        "harness": replace(
            baseline,
            harness=replace(baseline.harness, harness_id="codex"),
        ),
        "normalized harness params": replace(
            baseline,
            harness=replace(
                baseline.harness,
                normalized_params={"temperature": 0.5},
            ),
        ),
        "judge provider": replace(
            baseline,
            judge=replace(baseline.judge, provider_id="vertex"),
        ),
        "judge model": replace(
            baseline,
            judge=replace(baseline.judge, resolved_model_id="google/gemini-2.5-flash"),
        ),
        "normalized judge config": replace(
            baseline,
            judge=replace(baseline.judge, normalized_config={"rubric": "v3"}),
        ),
        "grader/verifier digest": replace(
            baseline,
            grader_verifier_digest="sha256:" + "d" * 64,
        ),
        "environment capability tier": replace(
            baseline,
            environment_capability_tier="docker-gpu-v1",
        ),
        "attempt policy": replace(
            baseline,
            attempt_policy=AttemptPolicy(policy_id="fixed-attempts", n_attempts=4),
        ),
        "attempt count": replace(
            baseline,
            attempt_policy=replace(baseline.attempt_policy, n_attempts=8),
        ),
    }
    baseline_fingerprint = build_comparison_fingerprint(baseline)

    for axis, variant in variants.items():
        assert build_comparison_fingerprint(variant) != baseline_fingerprint, axis


def test_comparison_contract_excludes_operational_and_attribution_metadata() -> None:
    input_types = (
        ComparisonInputs,
        BenchmarkIdentity,
        ModelIdentity,
        HarnessIdentity,
        JudgeIdentity,
        AttemptPolicy,
    )
    contract_fields = {
        field.name for input_type in input_types for field in fields(input_type)
    }

    assert contract_fields.isdisjoint(
        {
            "user_id",
            "owner_id",
            "credential_id",
            "created_at",
            "updated_at",
            "started_at",
            "finished_at",
            "cost",
            "cost_usd",
            "job_id",
            "provider_job_id",
        }
    )


def test_projection_fields_make_the_semantic_boundary_explicit() -> None:
    assert {field.name for field in fields(HarnessIdentity)} == {
        "harness_id",
        "normalized_params",
    }
    assert {field.name for field in fields(JudgeIdentity)} == {
        "provider_id",
        "resolved_model_id",
        "normalized_config",
    }


@pytest.mark.parametrize("invalid_count", [True, 1.0, 1.5])
def test_attempt_count_requires_an_exact_integer(invalid_count: object) -> None:
    baseline = _inputs()
    invalid = replace(
        baseline,
        attempt_policy=replace(
            baseline.attempt_policy,
            n_attempts=invalid_count,  # type: ignore[arg-type]
        ),
    )

    with pytest.raises(ValueError, match="positive integer"):
        build_comparison_fingerprint(invalid)


def test_normalized_projections_require_mapping_roots() -> None:
    baseline = _inputs()
    invalid_inputs = (
        replace(
            baseline,
            harness=replace(
                baseline.harness,
                normalized_params=["temperature", 0],  # type: ignore[arg-type]
            ),
        ),
        replace(
            baseline,
            judge=replace(
                baseline.judge,
                normalized_config=("rubric", "v2"),  # type: ignore[arg-type]
            ),
        ),
    )

    for invalid in invalid_inputs:
        with pytest.raises(TypeError, match="root must be a mapping"):
            build_comparison_fingerprint(invalid)


def test_rejects_non_string_parameter_keys() -> None:
    invalid = _inputs(
        normalized_params={"nested": {1: "value"}},  # type: ignore[dict-item]
    )

    with pytest.raises(TypeError, match="keys must be strings"):
        build_comparison_fingerprint(invalid)


def test_rejects_unsupported_nested_parameter_values() -> None:
    invalid = _inputs(
        normalized_config={
            "nested": [{"unsupported": object()}],  # type: ignore[dict-item]
        },
    )

    with pytest.raises(TypeError, match="unsupported canonical value: object"):
        build_comparison_fingerprint(invalid)


@pytest.mark.parametrize("non_finite", [float("nan"), float("inf"), float("-inf")])
def test_rejects_non_finite_parameters(non_finite: float) -> None:
    invalid = _inputs(normalized_params={"nested": [{"value": non_finite}]})

    with pytest.raises(ValueError, match="finite numbers"):
        build_comparison_fingerprint(invalid)


def test_all_comparison_axes_are_required_and_blank_values_fail_closed() -> None:
    input_types = (
        ComparisonInputs,
        BenchmarkIdentity,
        ModelIdentity,
        HarnessIdentity,
        JudgeIdentity,
        AttemptPolicy,
    )
    assert all(
        field.default is MISSING and field.default_factory is MISSING
        for input_type in input_types
        for field in fields(input_type)
    )

    baseline = _inputs()
    invalid_inputs = (
        replace(baseline, benchmark=replace(baseline.benchmark, dataset_digest="")),
        replace(baseline, benchmark=replace(baseline.benchmark, task_set_digest="")),
        replace(baseline, model=replace(baseline.model, provider_id="")),
        replace(baseline, model=replace(baseline.model, resolved_model_id="")),
        replace(baseline, harness=replace(baseline.harness, harness_id="")),
        replace(baseline, judge=replace(baseline.judge, provider_id="")),
        replace(baseline, judge=replace(baseline.judge, resolved_model_id="")),
        replace(baseline, grader_verifier_digest="not-a-digest"),
        replace(baseline, environment_capability_tier=""),
        replace(
            baseline, attempt_policy=replace(baseline.attempt_policy, policy_id="")
        ),
        replace(
            baseline, attempt_policy=replace(baseline.attempt_policy, n_attempts=0)
        ),
    )

    for invalid in invalid_inputs:
        with pytest.raises(ValueError):
            build_comparison_fingerprint(invalid)
