"""Answer-key metrics require recorded binary bug matches and a findings count."""

import math
from typing import Any


def calculate(recall: float | None, submitted: float | None, criteria: list[dict]) -> dict[str, float | None]:
    """Keep weighted recall separate from count recall and their harmonic scores."""
    result = dict.fromkeys(
        (
            "weighted_recall",
            "key_recall",
            "key_precision",
            "key_f1",
            "weighted_key_f1",
            "known_bugs",
            "matched_bugs",
            "submitted_findings",
        )
    )
    if (
        recall is None
        or not math.isfinite(recall)
        or not 0 <= recall <= 1
        or submitted is None
        or not math.isfinite(submitted)
        or submitted < 0
        or int(submitted) != submitted
    ):
        return result
    result.update(weighted_recall=recall, submitted_findings=submitted)
    names = [c.get("id") if c.get("id") is not None else c.get("name") for c in criteria]
    if not criteria or any(not isinstance(name, str) or not name for name in names) or len(set(names)) != len(names):
        return result
    if any(
        type(c.get("value")) not in (int, float)
        or c.get("value") not in (0, 1)
        or c.get("error")
        or c.get("status", "scored") != "scored"
        for c in criteria
    ):
        return result
    matched = sum(c["value"] == 1 for c in criteria)
    result.update(known_bugs=len(criteria), matched_bugs=matched, key_recall=matched / len(criteria))
    if submitted == 0 or matched > submitted:
        return result
    precision = matched / submitted
    result["key_precision"] = precision
    for name, sensitivity in (("key_f1", result["key_recall"]), ("weighted_key_f1", recall)):
        result[name] = 2 * precision * sensitivity / (precision + sensitivity) if precision + sensitivity else 0
    return result


def from_artifacts(reward: Any, details: Any) -> dict[str, float | None]:
    """Read RewardKit's recall dimension, without treating an overall judge score as recall."""
    blocks = []

    def visit(value: Any, depth: int = 0) -> None:
        """Collect recall dimensions through the retained rubric wrapper."""
        if not isinstance(value, dict) or depth > 16:
            return
        for name, child in value.items():
            if name == "recall" and isinstance(child, dict) and "criteria" in child:
                blocks.append(child)
            elif isinstance(child, dict):
                visit(child, depth + 1)

    visit(details)
    reward = reward if isinstance(reward, dict) else {}
    recall, submitted = reward.get("recall"), reward.get("findings")
    if type(recall) not in (int, float) or type(submitted) not in (int, float):
        return calculate(None, None, [])
    criteria = blocks[0].get("criteria", []) if len(blocks) == 1 else []
    if not isinstance(criteria, list) or not all(isinstance(c, dict) for c in criteria):
        criteria = []
    return calculate(recall, submitted, criteria)
