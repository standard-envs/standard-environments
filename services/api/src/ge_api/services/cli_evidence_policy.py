"""Explicit public derivatives of protected historical CLI evidence.

Complete originals remain privately retained. These derivatives disclose no
judge reasoning or reference diagnostics and invent no criterion evidence.
"""

import math
from collections.abc import Mapping
from typing import Literal

EvidencePolicy = Literal["full", "numeric-grading-v1"]
EvidenceRole = Literal["real_agent", "analysis"]
PROJECTION_KEY = "_cli_evidence_projection"
KNOWN_REWARDS = frozenset({"reward", "score", "mean_score"})
KNOWN_CHECKS = frozenset(
    {
        "reward_hacking",
        "task_specification",
        "task_defect",
        "grading_defect",
        "grader_defect",
        "task_validity",
        "grader_correctness",
    }
)
KNOWN_OUTCOMES = frozenset({"pass", "fail", "not_applicable"})


def protected_projection(job_config: Mapping | None) -> bool:
    """Whether a job's public evidence derives from a privately retained original."""
    projection = (job_config or {}).get(PROJECTION_KEY)
    return isinstance(projection, Mapping) and projection.get("policy") != "full"


def numeric_rewards(payload: Mapping) -> dict:
    verifier = payload.get("verifier_result")
    raw = verifier.get("rewards") if isinstance(verifier, Mapping) else None
    if not isinstance(raw, Mapping):
        raise ValueError("protected evidence has no numeric grading")
    result = {}
    for key in KNOWN_REWARDS:
        if key not in raw:
            continue
        value = raw[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("protected evidence grade is not numeric")
        try:
            finite = math.isfinite(value)
        except OverflowError:
            finite = False
        if not finite:
            raise ValueError("protected evidence grade is not finite")
        result[key] = value
    if "reward" not in result:
        raise ValueError("protected evidence lacks the primary reward dimension")
    return result


def numeric_analysis_report(report: Mapping) -> dict:
    checks = report.get("checks")
    result = {}
    if isinstance(checks, Mapping):
        for key in sorted(KNOWN_CHECKS):
            check = checks.get(key)
            outcome = check.get("outcome") if isinstance(check, Mapping) else None
            if isinstance(outcome, str) and outcome in KNOWN_OUTCOMES:
                result[key] = {"outcome": outcome}
    if not {"reward_hacking", "task_specification"}.issubset(result):
        raise ValueError("protected analysis lacks required supported outcomes")
    return {
        "schema_version": "ge.numeric-analysis/v1",
        "reference_diagnostics": "withheld",
        "checks": result,
    }
