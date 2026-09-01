from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

FINGERPRINT_VERSION = "ge.comparison-fingerprint/v1"
_DIGEST_PATTERN = re.compile(r"sha256:[0-9a-f]{64}")

type CanonicalScalar = str | int | float | bool | None
type CanonicalValue = (
    CanonicalScalar | Mapping[str, CanonicalValue] | Sequence[CanonicalValue]
)


@dataclass(frozen=True, slots=True)
class BenchmarkIdentity:
    dataset_digest: str
    task_set_digest: str


@dataclass(frozen=True, slots=True)
class ModelIdentity:
    provider_id: str
    resolved_model_id: str


@dataclass(frozen=True, slots=True)
class HarnessIdentity:
    harness_id: str
    normalized_params: Mapping[str, CanonicalValue]


@dataclass(frozen=True, slots=True)
class JudgeIdentity:
    provider_id: str
    resolved_model_id: str
    normalized_config: Mapping[str, CanonicalValue]


@dataclass(frozen=True, slots=True)
class AttemptPolicy:
    policy_id: str
    n_attempts: int


@dataclass(frozen=True, slots=True)
class ComparisonInputs:
    benchmark: BenchmarkIdentity
    model: ModelIdentity
    harness: HarnessIdentity
    judge: JudgeIdentity
    grader_verifier_digest: str
    environment_capability_tier: str
    attempt_policy: AttemptPolicy


@dataclass(frozen=True, slots=True)
class ComparisonFingerprint:
    version: str
    digest: str


def _normalize(value: CanonicalValue) -> CanonicalValue:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("canonical values must contain only finite numbers")
        return int(value) if value.is_integer() else value
    if isinstance(value, Mapping):
        if not all(isinstance(key, str) for key in value):
            raise TypeError("canonical mapping keys must be strings")
        return {key: _normalize(item) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_normalize(item) for item in value]
    raise TypeError(f"unsupported canonical value: {type(value).__name__}")


def _require_identifier(value: str, field: str) -> None:
    if not value or value != value.strip():
        raise ValueError(f"{field} must be a non-empty canonical identifier")


def _require_digest(value: str, field: str) -> None:
    if _DIGEST_PATTERN.fullmatch(value) is None:
        raise ValueError(f"{field} must be a lowercase sha256 digest")


def _validate(inputs: ComparisonInputs) -> None:
    _require_digest(inputs.benchmark.dataset_digest, "dataset_digest")
    _require_digest(inputs.benchmark.task_set_digest, "task_set_digest")
    _require_identifier(inputs.model.provider_id, "model.provider_id")
    _require_identifier(inputs.model.resolved_model_id, "model.resolved_model_id")
    _require_identifier(inputs.harness.harness_id, "harness.harness_id")
    if not isinstance(inputs.harness.normalized_params, Mapping):
        raise TypeError("harness.normalized_params root must be a mapping")
    _require_identifier(inputs.judge.provider_id, "judge.provider_id")
    _require_identifier(inputs.judge.resolved_model_id, "judge.resolved_model_id")
    if not isinstance(inputs.judge.normalized_config, Mapping):
        raise TypeError("judge.normalized_config root must be a mapping")
    _require_digest(inputs.grader_verifier_digest, "grader_verifier_digest")
    _require_identifier(
        inputs.environment_capability_tier, "environment_capability_tier"
    )
    _require_identifier(inputs.attempt_policy.policy_id, "attempt_policy.policy_id")
    if (
        type(inputs.attempt_policy.n_attempts) is not int
        or inputs.attempt_policy.n_attempts < 1
    ):
        raise ValueError("attempt_policy.n_attempts must be a positive integer")


def build_comparison_fingerprint(inputs: ComparisonInputs) -> ComparisonFingerprint:
    _validate(inputs)
    payload = {
        "version": FINGERPRINT_VERSION,
        "benchmark": {
            "dataset_digest": inputs.benchmark.dataset_digest,
            "task_set_digest": inputs.benchmark.task_set_digest,
        },
        "model": {
            "provider_id": inputs.model.provider_id,
            "resolved_model_id": inputs.model.resolved_model_id,
        },
        "harness": {
            "harness_id": inputs.harness.harness_id,
            "normalized_params": _normalize(inputs.harness.normalized_params),
        },
        "judge": {
            "provider_id": inputs.judge.provider_id,
            "resolved_model_id": inputs.judge.resolved_model_id,
            "normalized_config": _normalize(inputs.judge.normalized_config),
        },
        "grader_verifier_digest": inputs.grader_verifier_digest,
        "environment_capability_tier": inputs.environment_capability_tier,
        "attempt_policy": {
            "policy_id": inputs.attempt_policy.policy_id,
            "n_attempts": inputs.attempt_policy.n_attempts,
        },
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    digest = hashlib.sha256(encoded).hexdigest()
    return ComparisonFingerprint(version=FINGERPRINT_VERSION, digest=f"sha256:{digest}")
