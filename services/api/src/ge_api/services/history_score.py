"""Read Harbor verifier points without adding diagnostic metrics to a grade."""

import math
from typing import Any, NamedTuple

from ge_cli_core.harbor.seat_scores import team_rewards


class Points(NamedTuple):
    """Earned points and the maximum on the executed rubric."""

    earned: float
    available: float


def _unit(value: object) -> bool:
    """A measured fraction, including an explicit zero."""
    return (
        type(value) in (int, float)
        and isinstance(value, (int, float))
        and 0 <= value <= 1
    )


def _rows(detail: dict[str, Any]) -> list[dict[str, Any]]:
    """Read both judge criteria and nested programmatic criteria."""
    if "components" in detail:
        return [row for part in detail["components"] for row in _rows(part["detail"])]
    return list(detail.get("criteria", ()))


def history_score(
    values: dict[str, Any],
    details: dict[str, Any],
    criteria: list[dict[str, Any]] | None,
) -> Points | None:
    """Keep authored totals and verify weighted points where a full breakdown exists."""
    values = dict(team_rewards(values))
    if "reward" in values:
        total = values["reward"]
        if not _unit(total):
            return None
        objects = [d for d in details.values() if isinstance(d, dict)]
        if criteria is None and any("components" in d for d in objects):
            criteria = [row for d in objects for row in _rows(d)]
        if not criteria:
            return Points(total, 1)
        try:
            if not all(
                _unit(row.get("value"))
                and type(row.get("weight")) in (int, float)
                and math.isfinite(row["weight"])
                and row["weight"] > 0
                for row in criteria
            ):
                return None
            available = math.fsum(row["weight"] for row in criteria)
            earned = math.fsum(row["weight"] * row["value"] for row in criteria)
        except OverflowError:
            return None
        if not math.isclose(earned / available, total, abs_tol=0.0001):
            return None
        return Points(earned, available)
    if not values or values.keys() != details.keys() or criteria:
        return None
    if any(
        not _unit(value)
        or not isinstance(details[key], dict)
        or not _unit(details[key].get("score"))
        or not math.isclose(details[key]["score"], value)
        or "components" in details[key]
        for key, value in values.items()
    ):
        return None
    return Points(math.fsum(values.values()), len(values))
