"""Pure filter and grouping for leaderboard rows, shared with the TypeScript mirror.

`web/src/lib/leaderboard-facets.ts` implements this contract and both suites assert
the same fixture, so a change here changes that file and the fixture together.
"""

from collections.abc import Mapping, Sequence
from typing import Any

Row = Mapping[str, Any]
SEAT_FIELDS = ("seat", "role", "model", "reasoning", "harness")


def _seats(row: Row) -> list[Mapping[str, Any]]:
    team = row.get("team")
    seats = team.get("seats") if isinstance(team, Mapping) else None
    return [seat for seat in seats if isinstance(seat, Mapping)] if seats else []


def _seat_value(seat: Mapping[str, Any], field: str) -> Any:
    if field == "seat":
        return seat.get("name")
    if field == "reasoning":
        return seat.get("effective_reasoning")
    if field == "harness":
        return seat.get("cli")
    return seat.get(field)


def _matches(seat: Mapping[str, Any], predicate: Mapping[str, Any]) -> bool:
    """Every field of one predicate holds for this one seat; a field's list is OR."""
    for field in SEAT_FIELDS:
        allowed = predicate.get(field)
        if allowed and _seat_value(seat, field) not in allowed:
            return False
    labels = predicate.get("labels") or {}
    seat_labels = seat.get("labels") or {}
    return all(
        seat_labels.get(key) in values for key, values in labels.items() if values
    )


def _assignable(seats: Sequence[Mapping[str, Any]], predicates: Sequence[Any]) -> bool:
    """Each predicate takes a different seat; predicates are AND across seats."""

    def search(index: int, used: set[int]) -> bool:
        if index == len(predicates):
            return True
        for number, seat in enumerate(seats):
            if number in used or not _matches(seat, predicates[index]):
                continue
            used.add(number)
            if search(index + 1, used):
                return True
            used.remove(number)
        return False

    return search(0, set())


def _score(row: Row, step: str | None) -> float | None:
    """The step's own score when one is selected, else the row's mean."""
    if step is None:
        return row.get("mean_score")
    scores = row.get("step_scores") or {}
    return scores.get(step)


def filter_competitors(rows: Sequence[Row], filters: Mapping[str, Any]) -> list[Row]:
    """Rows matching every facet, in their original rank order."""
    kind = filters.get("competitor_kind") or "all"
    step = filters.get("step")
    low, high = filters.get("min_score"), filters.get("max_score")
    bounds = low is not None or high is not None
    predicates = filters.get("seat_filters") or []
    kept = []
    for row in rows:
        if kind != "all" and row.get("competitor_kind") != kind:
            continue
        scored = step is None or step in (row.get("step_scores") or {})
        if not scored and bounds and not filters.get("include_unscored"):
            continue
        score = _score(row, step) if scored else None
        if score is None:
            if bounds and not filters.get("include_unscored"):
                continue
        else:
            if (low is not None and score < low) or (high is not None and score > high):
                continue
        if predicates and not _assignable(_seats(row), predicates):
            continue
        kept.append(row)
    return sorted(kept, key=lambda row: (row.get("rank") is None, row.get("rank")))


def _bucket_values(row: Row, group_by: str) -> list[str]:
    """The distinct bucket keys one row lands in for this grouping."""
    if group_by == "score_bucket":
        return []
    if group_by == "lineup":
        label = build_team_label(_seats(row))
        return [label] if label else []
    field = group_by.removeprefix("label:")
    seen: dict[str, None] = {}
    for seat in _seats(row):
        value = (
            (seat.get("labels") or {}).get(field)
            if group_by.startswith("label:")
            else _seat_value(seat, group_by)
        )
        if isinstance(value, str):
            seen.setdefault(value, None)
    return list(seen)


def group_competitors(
    rows: Sequence[Row], group_by: str, step: str | None = None
) -> list[dict[str, Any]]:
    """One bucket per distinct value, each lineup once, buckets in key order."""
    buckets: dict[str, list[Row]] = {}
    for row in sorted(rows, key=lambda row: (row.get("rank") is None, row.get("rank"))):
        if group_by == "score_bucket":
            score = _score(row, step)
            keys = ["unscored" if score is None else f"{score:.1f}"]
        else:
            keys = _bucket_values(row, group_by)
        for key in keys:
            buckets.setdefault(key, []).append(row)
    ordered = sorted(buckets, key=lambda key: (key == "unscored", key))
    return [
        {"key": key, "rows": buckets[key], "lineups": len(buckets[key])}
        for key in ordered
    ]


def build_team_label(seats: Sequence[Mapping[str, Any]]) -> str:
    """Role and model pairs in seat order, the lineup's short name."""
    parts = [
        " ".join(part for part in (seat.get("model"), seat.get("role")) if part)
        for seat in seats
    ]
    return " + ".join(part for part in parts if part)


def extract_workflow_facets(rows: Sequence[Row]) -> dict[str, Any]:
    """Every role, label, model, reasoning, harness and step the rows carry."""
    roles: set[str] = set()
    labels: dict[str, set[str]] = {}
    models: set[str] = set()
    reasoning: set[str] = set()
    harnesses: set[str] = set()
    steps: set[str] = set()
    kinds: dict[str, int] = {}
    for row in rows:
        kind = str(row.get("competitor_kind"))
        kinds[kind] = kinds.get(kind, 0) + 1
        steps.update((row.get("step_scores") or {}).keys())
        for seat in _seats(row):
            if isinstance(seat.get("role"), str):
                roles.add(seat["role"])
            if isinstance(seat.get("model"), str):
                models.add(seat["model"])
            if isinstance(seat.get("effective_reasoning"), str):
                reasoning.add(seat["effective_reasoning"])
            if isinstance(seat.get("cli"), str):
                harnesses.add(seat["cli"])
            for key, value in (seat.get("labels") or {}).items():
                if isinstance(value, str):
                    labels.setdefault(key, set()).add(value)
    return {
        "roles": sorted(roles),
        "labels": {key: sorted(values) for key, values in sorted(labels.items())},
        "models": sorted(models),
        "reasoning": sorted(reasoning),
        "harnesses": sorted(harnesses),
        "steps": sorted(steps),
        "kinds": dict(sorted(kinds.items())),
    }
