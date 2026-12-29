"""Pure filter and grouping for leaderboard rows, mirrored by leaderboard-facets.ts.
Both suites assert one fixture, so a change here changes that file with it.
"""

import math
from collections.abc import Mapping, Sequence
from typing import Any

Row = Mapping[str, Any]
SEAT_FIELDS = ("seat", "role", "model", "reasoning", "harness")


def _seats(row: Row) -> list[Mapping[str, Any]]:
    """The row's seats, or none when it carries no team."""
    team = row.get("team")
    seats = team.get("seats") if isinstance(team, Mapping) else None
    return [seat for seat in seats if isinstance(seat, Mapping)] if seats else []


def _seat_value(seat: Mapping[str, Any], field: str) -> Any:
    """The seat field a predicate names; harness is the cli."""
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


def _predicates_hold(
    seats: Sequence[Mapping[str, Any]], predicates: Sequence[Any]
) -> bool:
    """Every predicate matches some seat; a seat may satisfy more than one."""
    return all(
        any(_matches(seat, predicate) for seat in seats) for predicate in predicates
    )


def _score(row: Row, step: str | None) -> float | None:
    """The step's own score when one is selected, else the row's mean."""
    if step is None:
        return row.get("mean_score")
    scores = row.get("step_scores") or {}
    return scores.get(step)


def filter_competitors(rows: Sequence[Row], filters: Mapping[str, Any]) -> list[Row]:
    """Rows matching every facet, in their original rank order."""
    kind = filters.get("competitor_kind") or "all"
    step = _text(filters.get("step"))
    low, high = filters.get("min_score"), filters.get("max_score")
    bounds = low is not None or high is not None
    predicates = filters.get("seat_filters") or []
    kept = []
    for row in rows:
        if kind != "all" and row.get("competitor_kind") != kind:
            continue
        score = _score(row, step)
        if score is None:
            if bounds and not filters.get("include_unscored"):
                continue
        else:
            if (low is not None and score < low) or (high is not None and score > high):
                continue
        if predicates and not _predicates_hold(_seats(row), predicates):
            continue
        kept.append(row)
    return sorted(kept, key=lambda row: (row.get("rank") is None, row.get("rank")))


def _bucket_values(row: Row, group_by: str) -> list[str]:
    """The distinct bucket keys one row lands in for this grouping."""
    if group_by not in ("role", "model", "reasoning", "harness") and not (
        group_by.startswith("label:")
    ):
        return []
    field = group_by.removeprefix("label:")
    seen: dict[str, None] = {}
    for seat in _seats(row):
        value = (
            (seat.get("labels") or {}).get(field)
            if group_by.startswith("label:")
            else _seat_value(seat, group_by)
        )
        if (text := _text(value)) is not None:
            seen.setdefault(text, None)
    return list(seen)


def group_competitors(
    rows: Sequence[Row], group_by: str, step: str | None = None
) -> list[dict[str, Any]]:
    """One bucket per distinct value, each lineup once, buckets in key order."""
    buckets: dict[str, list[Row]] = {}
    lineups = [_seats(row) for row in rows]
    for row in sorted(rows, key=lambda row: (row.get("rank") is None, row.get("rank"))):
        if group_by == "score_bucket":
            score = _score(row, step)
            keys = ["unscored" if score is None else _bucket(score)]
        elif group_by == "lineup":
            label = build_team_label(_seats(row), lineups)
            keys = [label] if label else []
        else:
            keys = _bucket_values(row, group_by)
        for key in keys:
            buckets.setdefault(key, []).append(row)
    ordered = sorted(buckets, key=lambda key: (key == "unscored", key))
    return [
        {"key": key, "rows": buckets[key], "lineups": len(buckets[key])}
        for key in ordered
    ]


def _text(value: Any) -> str | None:
    """A non-empty string, or none: both languages drop blanks and other types."""
    return value if isinstance(value, str) and value else None


def _same(
    left: Sequence[Mapping[str, Any]], right: Sequence[Mapping[str, Any]]
) -> bool:
    """Two lineups agree when every seat agrees on name, role, model and cli."""
    keys = ("name", "role", "model", "cli")
    return len(left) == len(right) and all(
        tuple(seat.get(key) for key in keys) == tuple(other.get(key) for key in keys)
        for seat, other in zip(left, right, strict=True)
    )


def _pair(seat: Mapping[str, Any]) -> str:
    """One seat's model and role, joined so a space inside either stays visible."""
    model, role = _text(seat.get("model")), _text(seat.get("role"))
    return "/".join(part for part in (model, role) if part)


def _short(seats: Sequence[Mapping[str, Any]]) -> str:
    """Model and role pairs in seat order."""
    return " + ".join(pair for seat in seats if (pair := _pair(seat)))


def _bucket(score: float) -> str:
    """The score floored to one decimal, so both languages bucket .x5 the same way."""
    floored = math.floor(score * 10 + 1e-12) / 10
    return f"{floored:.1f}"


def build_team_label(
    seats: Sequence[Mapping[str, Any]],
    all_lineups: Sequence[Sequence[Mapping[str, Any]]] | None = None,
) -> str:
    """The short label, plus the seat diff when another lineup shares it."""
    label = _short(seats)
    others = [
        lineup
        for lineup in all_lineups or []
        if not _same(lineup, seats) and _short(lineup) == label
    ]
    if not others:
        return label
    diffs = [
        " ".join(
            part
            for part in (_text(seat.get("name")), _text(seat.get("cli")), _pair(seat))
            if part
        )
        for seat, index in ((seat, index) for index, seat in enumerate(seats))
        if any(
            index >= len(lineup)
            or _pair(seat) != _pair(lineup[index])
            or seat.get("cli") != lineup[index].get("cli")
            for lineup in others
        )
    ]
    return f"{label} [{', '.join(diffs)}]" if diffs else label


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
        kind = row.get("competitor_kind") or "unresolved"
        kinds[str(kind)] = kinds.get(str(kind), 0) + 1
        steps.update((row.get("step_scores") or {}).keys())
        for seat in _seats(row):
            if (role := _text(seat.get("role"))) is not None:
                roles.add(role)
            if (model := _text(seat.get("model"))) is not None:
                models.add(model)
            if (level := _text(seat.get("effective_reasoning"))) is not None:
                reasoning.add(level)
            if (cli := _text(seat.get("cli"))) is not None:
                harnesses.add(cli)
            for key, value in (seat.get("labels") or {}).items():
                if (text := _text(value)) is not None:
                    labels.setdefault(key, set()).add(text)
    return {
        "roles": sorted(roles),
        "labels": {key: sorted(values) for key, values in sorted(labels.items())},
        "models": sorted(models),
        "reasoning": sorted(reasoning),
        "harnesses": sorted(harnesses),
        "steps": sorted(steps),
        "kinds": dict(sorted(kinds.items())),
    }
