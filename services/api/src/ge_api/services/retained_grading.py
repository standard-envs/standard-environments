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
    bounded_reward_text,
    merge_reward_detail_document,
)
from ge_core.harbor.verifier_details import (
    VERIFIER_DETAIL_FORMATS,
    InvalidVerifierDetails,
    companion_path,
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
    companion_errors: Mapping[str, str] | None = None,
    report_limits: Mapping[str, int] | None = None,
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
            artifact = read_artifact(
                resolved,
                name,
                max_bytes=report_limits.get(name) if report_limits else None,
            )
            if artifact is None or artifact.truncated:
                result.errors.append(
                    f"Could not read the complete grading report: {name}"
                )
                break
            parts = PurePosixPath(directory).parts
            step = parts[1] if len(parts) == 3 and parts[0] == "steps" else None
            path = companion_path(row.companion, step) if row.companion else ""
            try:
                companion = companions.get(path)
                document = row.convert(json.loads(artifact.text), companion)
                json.dumps(document, allow_nan=False)
                for value in document.values():
                    components = value if isinstance(value, list) else [value]
                    for component in components:
                        if not isinstance(component, dict):
                            continue
                        criteria = component.get("criteria")
                        if not isinstance(criteria, list):
                            continue
                        for criterion in criteria:
                            if not isinstance(criterion, dict):
                                continue
                            for field in (
                                "name",
                                "raw",
                                "reasoning",
                                "description",
                                "error",
                            ):
                                if field in criterion:
                                    criterion[field] = bounded_reward_text(
                                        criterion[field]
                                    )
                            error = criterion.get("error")
                            if error is not None and not error.strip():
                                criterion["error"] = None
                merge_reward_detail_document(details, document, step)
            except (
                RecursionError,
                ValueError,
                TypeError,
                InvalidVerifierDetails,
                InvalidRewardDetails,
            ):
                result.errors.append(f"Could not interpret grading report: {name}")
                break
            if companion_errors and path in companion_errors:
                result.errors.append(companion_errors[path])
            break
    result.details = details or None
    result.status = (
        "incomplete" if result.errors else "available" if details else "not_recorded"
    )
    return result
