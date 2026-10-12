"""Read retained grading reports independently of their admission to score indexes."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel

from ge_api.services.trial_artifacts import ResolvedTrialArtifacts, read_artifact
from ge_core.harbor.reward_details import (
    InvalidRewardDetails,
    merge_reward_detail_document,
)
from ge_core.harbor.verifier_details import (
    VERIFIER_DETAIL_FORMATS,
    InvalidVerifierDetails,
)


class RetainedGradingRead(BaseModel):
    """Recorded report content and read failures, without changing grade authority."""

    details: dict[str, Any] | None = None
    status: Literal["available", "not_recorded", "incomplete"] = "not_recorded"
    sources: list[str] = []
    errors: list[str] = []
    evidence_invalid: bool = False


def normalize_retained_grading(
    resolved: ResolvedTrialArtifacts,
    names: list[str],
    companions: Mapping[str, Mapping[str, Any]],
) -> RetainedGradingRead:
    """Normalize registered reports through the bounded, scrubbed artifact reader."""
    result = RetainedGradingRead()
    details: dict[str, Any] = {}
    directories = sorted({str(PurePosixPath(name).parent) for name in names})
    for directory in directories:
        for row in VERIFIER_DETAIL_FORMATS:
            name = f"{directory}/{row.filename}"
            if name not in names:
                continue
            result.sources.append(name)
            artifact = read_artifact(resolved, name)
            if artifact is None or artifact.truncated:
                result.errors.append(
                    f"Could not read the complete grading report: {name}"
                )
                continue
            parts = PurePosixPath(directory).parts
            step = parts[1] if len(parts) == 3 and parts[0] == "steps" else None
            companion_path = f"steps/{step}/{row.companion}" if step else row.companion
            try:
                companion = companions.get(companion_path or "")
                # A task default is not evidence of the model that judged this attempt.
                if companion is not None:
                    companion = {
                        key: value
                        for key, value in companion.items()
                        if key != "grading_settings"
                    }
                document = row.convert(json.loads(artifact.text), companion)
                merge_reward_detail_document(details, document, step)
            except (
                ValueError,
                TypeError,
                InvalidVerifierDetails,
                InvalidRewardDetails,
            ):
                result.errors.append(f"Could not interpret grading report: {name}")
                continue
            break
    result.details = details or None
    result.status = (
        "incomplete" if result.errors else "available" if details else "not_recorded"
    )
    return result
