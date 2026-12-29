"""Pure filter and grouping for leaderboard rows, mirrored by leaderboard-facets.ts.
Both suites assert one fixture, so a change here changes that file with it.
"""

import json
import math
from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, FiniteFloat, field_validator

from ge_api.schemas import BenchmarkLeaderboardRow, CompetitorKind

Row = Mapping[str, Any]

# 2026-12-29, #5099 review PRRT_kwDOT8sw5c7KDtew reported 1,000 correlated EXISTS
# from a 9 KB query. Each distinct predicate adds one seat scan before paging.
MAX_SEAT_FILTERS = 16
# 2026-12-29 #5099 review PRRT_kwDOT8sw5c7KE9-S. One predicate could still
# supply unbounded label keys and choices for every seat in the count and page.
MAX_SEAT_FILTERS_BYTES = 4096
MAX_SEAT_LABEL_KEYS = 64
MAX_SEAT_CHOICES = 128


def _filter_text(value: str) -> str:
    """PostgreSQL text and JSONB need valid UTF-8 without NUL."""
    value.encode("utf-8")
    if "\0" in value:
        raise ValueError("NUL in leaderboard filter")
    return value


FilterText = Annotated[str, AfterValidator(_filter_text)]


class SeatPredicate(BaseModel):
    """Lists of allowed values, all matched on one seat."""

    model_config = ConfigDict(extra="forbid")

    seat: list[FilterText] = []
    role: list[FilterText] = []
    model: list[FilterText] = []
    reasoning: list[FilterText] = []
    harness: list[FilterText] = []
    labels: dict[FilterText, list[FilterText]] = {}


class FacetFilter(BaseModel):
    """The same parsed filter feeds stored rounds and typed leaderboard pages."""

    seat_filters: list[SeatPredicate] = []
    competitor_kind: CompetitorKind | Literal["all"] = "all"
    step: FilterText = ""
    min_score: FiniteFloat | None = None
    max_score: FiniteFloat | None = None
    include_unscored: bool = False

    @field_validator("seat_filters")
    @classmethod
    def distinct_predicates(
        cls, predicates: list[SeatPredicate]
    ) -> list[SeatPredicate]:
        """Count equivalent choices once before building any per-seat lookups."""
        unique: dict[str, SeatPredicate] = {}
        label_count = choice_count = 0
        for predicate in predicates:
            fields = {
                key: sorted(set(values))
                for key in SEAT_FIELDS
                if (values := getattr(predicate, key))
            }
            labels = {
                key: sorted(set(values))
                for key, values in sorted(predicate.labels.items())
                if values
            }
            if not fields and not labels:
                raise ValueError("Empty seat predicate")
            normalized = SeatPredicate(labels=labels, **fields)
            identity = normalized.model_dump_json()
            if identity in unique:
                continue
            unique[identity] = normalized
            label_count += len(labels)
            choice_count += sum(map(len, fields.values())) + sum(
                map(len, labels.values())
            )
            if len(unique) > MAX_SEAT_FILTERS:
                raise ValueError("Too many distinct seat predicates")
            if label_count > MAX_SEAT_LABEL_KEYS or choice_count > MAX_SEAT_CHOICES:
                raise ValueError("Too many seat filter labels or choices")
        return list(unique.values())


def requires_workflow_enrichment(filters: FacetFilter | None) -> bool:
    """Only kind, seat and bounded step matches need data from the workflow build."""
    return filters is not None and (
        filters.competitor_kind != "all"
        or bool(filters.seat_filters)
        or (
            bool(filters.step)
            and (filters.min_score is not None or filters.max_score is not None)
        )
    )


SEAT_FIELDS = {
    name: {"seat": "name", "reasoning": "effective_reasoning", "harness": "cli"}.get(
        name, name
    )
    for name in SeatPredicate.model_fields
    if name != "labels"
}


def _seats(row: Row) -> list[Mapping[str, Any]]:
    """The row's seats, or none when it carries no team."""
    team = row.get("team")
    seats = team.get("seats") if isinstance(team, Mapping) else None
    return [seat for seat in seats if isinstance(seat, Mapping)] if seats else []


def _seat_value(seat: Mapping[str, Any], field: str) -> Any:
    """The seat field a predicate names; harness is the cli."""
    return seat.get(SEAT_FIELDS[field])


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
    """Use the selected step score, otherwise the mean, round score or score so far."""
    if not step:
        for field in ("mean_score", "score", "score_so_far"):
            if row.get(field) is not None:
                return row[field]
        return None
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


def filtered_rows[T: BenchmarkLeaderboardRow](
    rows: list[T], filters: FacetFilter | None
) -> list[T]:
    """Match public facets without serializing evidence or replacing row objects."""
    if filters is None:
        return rows
    fields = {"rank", "mean_score", "competitor_kind", "team", "step_scores"}
    candidates = [{"row": row, **row.model_dump(include=fields)} for row in rows]
    return [
        item["row"] for item in filter_competitors(candidates, filters.model_dump())
    ]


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
    ranked = sorted(rows, key=lambda row: (row.get("rank") is None, row.get("rank")))
    labels = (
        lineup_labels([row.get("team") or {} for row in ranked])
        if group_by == "lineup"
        else []
    )
    for index, row in enumerate(ranked):
        if group_by == "score_bucket":
            score = _score(row, step)
            keys = ["unscored" if score is None else _bucket(score)]
        elif group_by == "lineup":
            label = labels[index]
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


def _bucket(score: float) -> str:
    """Floor to a tenth even if multiplication rounded up to the next integer."""
    tenths = math.floor(score * 10)
    if tenths / 10 > score:
        tenths -= 1
    return f"{tenths / 10:.1f}"


type Seat = tuple[str, str, str, str, str, str]


def _seat_tuple(seat: Row) -> Seat:
    """Compare planned display fields independently of punctuation in their values."""
    return (
        _text(seat.get("name")) or "",
        _text(seat.get("cli")) or "",
        _text(seat.get("model")) or "",
        _text(seat.get("role")) or "",
        _text(seat.get("reasoning")) or "",
        _text(seat.get("harness_version")) or "",
    )


def _pair(seat: Seat) -> str:
    """Join the model and role for the compact label."""
    return "/".join(filter(None, seat[2:4]))


def _seat_diff(seat: Seat) -> str:
    """Describe a changed seat with its runtime when its name and CLI are known."""
    name, cli, model, role, effort, version = seat
    if not name or not cli:
        return ""
    pair = _pair(seat)
    if "/" in model or "/" in role:
        pair = f"model={model} role={role}"
    return " ".join(filter(None, (name, cli, pair, effort, version)))


def lineup_labels(teams: Sequence[Row]) -> list[str]:
    """Index short labels, then compare each roster to the shortest in its group."""
    rosters = []
    by_short: dict[str, list[int]] = {}
    for index, team in enumerate(teams):
        seats = [_seat_tuple(seat) for seat in team.get("seats") or []]
        rosters.append((_text(team.get("launcher")) or "", seats))
        if not seats:
            continue
        short = " + ".join(filter(None, map(_pair, seats))) or " + ".join(
            name or cli for name, cli, *_ in seats
        )
        by_short.setdefault(short, []).append(index)

    labels = [""] * len(teams)
    by_label: dict[str, list[int]] = {}
    for short, indices in by_short.items():
        first = min(indices, key=lambda i: len(rosters[i][1]))
        launcher, reference = rosters[first]
        show_launcher = any(rosters[i][0] != launcher for i in indices)
        varying = {
            j
            for i in indices
            for j, seat in enumerate(rosters[i][1])
            if j >= len(reference) or seat != reference[j]
        }
        for i in indices:
            launch, seats = rosters[i]
            diffs = [launch] if show_launcher and launch else []
            diffs.extend(
                diff
                for j, seat in enumerate(seats)
                if j in varying and (diff := _seat_diff(seat))
            )
            label = f"{short} [{', '.join(diffs)}]" if diffs else short
            labels[i] = label
            by_label.setdefault(label, []).append(i)

    # A literal label can match another roster's generated suffix.
    for label, indices in by_label.items():
        if len(indices) < 2:
            continue
        ties: dict[str, list[int]] = {}
        for i in indices:
            key = json.dumps(rosters[i], ensure_ascii=False, separators=(",", ":"))
            ties.setdefault(key, []).append(i)
        if len(ties) > 1:
            number = 0
            for key in sorted(ties):
                number += 1
                while f"{label} #{number}" in by_label:
                    number += 1
                for i in ties[key]:
                    labels[i] = f"{label} #{number}"
    return labels


def build_team_label(
    seats: Sequence[Mapping[str, Any]],
    all_lineups: Sequence[Sequence[Mapping[str, Any]]] | None = None,
) -> str:
    """The short label, plus the seat diff when another lineup shares it."""
    return lineup_labels(
        [{"seats": lineup} for lineup in [seats, *(all_lineups or [])]]
    )[0]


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
