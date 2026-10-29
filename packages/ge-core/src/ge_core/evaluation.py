"""Task evaluation semantics shared by authoring, runners and result readers."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Any, Literal


class EvaluationMode(StrEnum):
    """Whether a verifier measures quality or only prepares outputs for human review."""

    SCORED = "scored"
    HUMAN_PREFERENCE = "human_preference"


EVALUATION_MODE_KEY = "_ge_evaluation_mode"
OUTPUT_INTEGRITY = "output_integrity"
UNAVAILABLE_REVIEW_AUTHORITIES = ("invalid", "absent")

type ReviewStatus = Literal["pending", "ready", "invalid", "unavailable", "failed"]


def task_evaluation_mode(config: Mapping[str, Any]) -> EvaluationMode:
    """Read the supported metadata.ge setting, defaulting only an absent setting."""
    metadata = config.get("metadata", {})
    if not isinstance(metadata, Mapping):
        raise ValueError("metadata must be a table")
    ge = metadata.get("ge", {})
    if not isinstance(ge, Mapping):
        raise ValueError("metadata.ge must be a table")
    value = ge.get("evaluation_mode", EvaluationMode.SCORED)
    try:
        return EvaluationMode(value)
    except (ValueError, TypeError) as exc:
        raise ValueError(
            "metadata.ge.evaluation_mode must be scored or human_preference"
        ) from exc


def review_status(
    mode: EvaluationMode | str,
    rewards: Mapping[str, float | None],
    *,
    finished: bool,
    failed: bool = False,
    errored: bool = False,
    evidence_invalid: bool = False,
) -> ReviewStatus | None:
    """The technical readiness of human-review output, without assigning quality."""
    if mode != EvaluationMode.HUMAN_PREFERENCE:
        return None
    if failed or errored:
        return "failed"
    if not finished:
        return "pending"
    if evidence_invalid:
        return "unavailable"
    integrity = rewards.get(OUTPUT_INTEGRITY)
    if integrity == 1:
        return "ready"
    return "invalid" if integrity == 0 else "unavailable"


def disabled_verification(
    mode: EvaluationMode | str, config: Mapping[str, Any]
) -> bool:
    """Whether this job disabled a verifier that human-preference output requires."""
    verifier = config.get("verifier")
    return (
        mode == EvaluationMode.HUMAN_PREFERENCE
        and isinstance(verifier, Mapping)
        and bool(verifier.get("disable"))
    )
