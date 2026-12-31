"""Pure team roster, seat and role rollups."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from decimal import Decimal
from heapq import nsmallest
from itertools import combinations
from statistics import fmean
from typing import Any

from ge_api.leaderboard_serialization import public_judge
from ge_api.schemas import WorkflowMode
from ge_api.services.analyze_queries import (
    MAX_BOARD_SEAT_TASK_SEATS,
    MAX_CONFIG_SEATS,
    MAX_ROLE_LABEL_BYTES,
    MAX_TEAM_TEXT_BYTES,
)
from ge_api.services.analyze_statistics import TrialValue
from ge_api.services.evaluation_config import team_lineup
from ge_api.services.leaderboard_facets import lineup_labels
from ge_api.services.leaderboard_workflows import safe_team_labels, safe_team_text
from ge_api.services.trace_tool_metrics import TOOL_CLASS_NAMES
from ge_cli_core.team import TEAM_HARNESS, canonical_team_bytes

#: Private seat fields that must never enter any Analyze board part (ADR-0111).
FORBIDDEN_SEAT_FIELDS = frozenset({"startup_error", "trajectory_path", "trace_digest"})
#: Board-wide seat-metadata cap in `["board"]` (2026-12-30: 32x1,024 planned seats
#: serialized 8.36 MB; 1,000 covers 20x11 boards 4.5x over while staying ~180 KiB).
MAX_BOARD_META_SEATS = 1_000
#: 2026-12-30: 500 lineups produced 124,750 pairs and a 20.4 MB role part.
#: Bound candidate work before pairing and stored matches across setup groups.
MAX_MATCH_CONFIGS = 200
MAX_MATCHED_SUBSTITUTIONS = 200
#: Max characters per `configurations[*].team.lineup_label` (2026-12-30: bounds
#: full-roster labels in `["board"]` across multi-config launches).
MAX_LINEUP_LABEL_CHARS = 256
#: Core per-task seat measures stored in compact `["team_seat_tasks"]` parts.
SEAT_TASK_MEASURES: tuple[tuple[str, int], ...] = (
    ("cost_usd", 6),
    ("estimated_cost_usd", 6),
    ("input_tokens", 0),
    ("output_tokens", 0),
    ("agent_seconds", 3),
    ("ttft_p50_ms", 2),
    ("tool_calls", 2),
    ("assigned_rate", 4),
    ("seat_score", 6),
)
_SEAT_SCORE_COUNT_KEYS: tuple[tuple[str, str], ...] = (
    ("scored", "seat_scored_count"),
    ("used_ungraded", "seat_used_ungraded_count"),
    ("not_used", "seat_not_used_count"),
    ("unknown", "seat_unknown_count"),
    ("conflict", "seat_conflict_count"),
)


def _num(value: Any, digits: int | None = None) -> float | int | None:
    """Convert numeric/Decimal values to finite JSON numbers, optionally rounded."""
    if isinstance(value, Decimal):
        value = float(value)
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
    ):
        return None
    if digits is None:
        return value
    return int(round(value)) if digits == 0 else round(float(value), digits)


def _int(value: Any) -> int:
    """Convert a count aggregate to an int, defaulting None to 0."""
    return 0 if value is None else int(value)


def _text(value: object) -> str | None:
    """Public-safe stripped text bounded to `MAX_TEAM_TEXT_BYTES` UTF-8 bytes."""
    cleaned = safe_team_text(value)
    if cleaned is None or len(cleaned.encode("utf-8")) > MAX_TEAM_TEXT_BYTES:
        return None
    return cleaned


def _clean_labels(value: object) -> dict[str, str]:
    """Flat string labels bounded to `MAX_ROLE_LABEL_BYTES` JSON bytes."""
    out: dict[str, str] = {}
    used = 2
    for key, text in safe_team_labels(value).items():
        piece = len(key.encode("utf-8")) + len(text.encode("utf-8")) + 6
        if used + piece > MAX_ROLE_LABEL_BYTES:
            break
        out[key] = text
        used += piece
    return out


def _is_team_config_dict(entry: Mapping[str, Any]) -> bool:
    """Whether one configuration mapping represents a team lineup."""
    harness = entry.get("harness")
    provider = entry.get("model_provider")
    options = entry.get("agent_options")
    if harness == TEAM_HARNESS:
        return True
    if isinstance(provider, str) and provider.endswith(TEAM_HARNESS):
        return True
    if isinstance(options, Mapping):
        seats = options.get("seats")
        if isinstance(seats, Mapping) and seats:
            return True
        if seats == "Mixed" or _text(options.get("lineup_digest")):
            return True
    return False


def _bounded_planned_seats(raw_seats: Any) -> dict[str, dict[str, str | None]]:
    """Copy at most `MAX_CONFIG_SEATS` sanitized planned seat hints, sorted."""
    if not isinstance(raw_seats, Mapping):
        return {}
    by_safe: dict[str, Any] = {}
    for raw_key, raw_val in raw_seats.items():
        if (safe := _text(raw_key)) is not None:
            by_safe.setdefault(safe, raw_val)
    fields = ("cli", "model", "reasoning", "harness_version")
    return {
        safe: (
            {f: _text(val.get(f)) for f in fields} if isinstance(val, Mapping) else {}
        )
        for safe in sorted(by_safe)[:MAX_CONFIG_SEATS]
        for val in (by_safe[safe],)
    }


def extract_team_option(
    row: Any, included_digests: Collection[str] | None = None
) -> dict[str, Any] | None:
    """Extract sanitized lineup hints from a leaderboard row, else None."""
    cfg = row.configuration
    options = getattr(cfg, "agent_options", None) or {}
    raw_originals = getattr(row, "original_configurations", None) or []
    originals = [
        item
        for item in raw_originals
        if isinstance(item, Mapping)
        and (
            included_digests is None or item.get("configuration_id") in included_digests
        )
    ]
    is_team = any(_is_team_config_dict(item) for item in originals)
    if not (raw_originals and included_digests is not None):
        is_team = is_team or _is_team_config_dict(
            {
                "harness": cfg.harness,
                "model_provider": cfg.model_provider,
                "agent_options": options,
            }
        )
    if not is_team:
        return None
    raw_seats = options.get("seats")
    launcher = _text(options.get("launcher"))
    outer = _text(options.get("outer_harness"))
    digest = _text(options.get("lineup_digest"))
    if (
        digest is None
        and isinstance(cfg.model_name, str)
        and cfg.model_name.startswith("sha256:")
    ):
        digest = cfg.model_name
    if launcher is None:
        if cfg.harness == TEAM_HARNESS:
            launcher = "hosted"
        elif raw_seats == "Mixed":
            launcher = "mixed"
        elif outer is not None or (isinstance(raw_seats, Mapping) and raw_seats):
            launcher = "package"
    return {
        "lineup_digest": None if raw_seats == "Mixed" else digest,
        "launcher": launcher,
        "outer_harness": outer,
        "mixed_lineups": raw_seats == "Mixed",
        "seats": _bounded_planned_seats(raw_seats),
    }


def _coverage(
    priced_calls: Any,
    total_calls: Any,
    known_cost_trials: int,
    scored_trials: int,
    unmeasured_call_trials: int = 0,
) -> float | None:
    """Fraction of calls (or scored trials when calls are absent) with known cost."""
    tc = _int(total_calls)
    if tc > 0 and priced_calls is not None:
        if unmeasured_call_trials > 0:
            return None
        return round(_int(priced_calls) / tc, 4)
    if scored_trials > 0:
        return round(known_cost_trials / scored_trials, 4)
    return None


def _tool_mix(row: Mapping[str, Any]) -> dict[str, float] | None:
    """Extract non-null tool-class share map matching `TOOL_CLASS_NAMES`."""
    mix = {
        name: round(float(val), 4)
        for name in TOOL_CLASS_NAMES
        if (val := _num(row.get(f"share_{name}"))) is not None
    }
    return mix or None


#: Numeric metrics shared by seats, roles and steps, grouped by decimal precision.
_ACTOR_NUM_SPECS: tuple[tuple[str, int], ...] = tuple(
    (k, d)
    for d, keys in (
        (
            0,
            "input_tokens_mean cached_tokens_mean cache_write_tokens_mean"
            " output_tokens_mean reasoning_tokens_mean priced_calls total_calls"
            " tool_errors_total uncached_input_tokens_mean",
        ),
        (
            2,
            "turns_mean llm_calls_mean output_tokens_per_second_mean"
            " ttft_p50_ms_median ttft_p50_ms_mean ttft_p90_ms_median"
            " ttft_p90_ms_mean tool_calls_mean commands_mean",
        ),
        (
            3,
            "truncated_turns_mean wall_seconds_mean wall_seconds_median"
            " agent_seconds_mean agent_seconds_median tool_errors_mean"
            " read_edit_ratio skill_calls_mean mcp_calls_mean"
            " skills_used_mean mcp_servers_used_mean",
        ),
        (4, "tool_error_rate cache_hit_rate thinking_share"),
        (
            6,
            "cost_usd_mean cost_usd_total estimated_cost_usd_mean"
            " estimated_cost_usd_total known_cost_usd_total"
            " effective_cost_usd_mean effective_cost_usd_total",
        ),
    )
    for k in keys.split()
)
_ACTOR_INT_KEYS = ("ttft_trials", "estimated_cost_trials")


def _plan_field(
    opt: Mapping[str, Any], row: Mapping[str, Any], name: str
) -> str | None:
    """Prefer planned metadata, falling back to observed only when no plan existed."""
    planned = _text(opt.get(name)) or _text(row.get(f"planned_{name}"))
    if planned is not None or row.get(f"has_planned_{name}"):
        return planned
    return _text(row.get(f"observed_{name}"))


def _drifted_flag(row: Mapping[str, Any]) -> bool | None:
    """Preserve tri-state SQL `drifted` (None when oversized comparison is unknown)."""
    return (
        None
        if "drifted" in row and row["drifted"] is None
        else bool(row.get("drifted"))
    )


_LIFECYCLE = (
    "completed",
    "unassigned",
    "startup_failed",
    "errored",
    "timed_out",
    "unknown",
)
_SEAT_ID_FIELDS = (
    "role",
    "planned_cli",
    "planned_model",
    "planned_reasoning",
    "observed_cli",
    "observed_model",
    "observed_reasoning",
)


def _actor_fields(
    row: Mapping[str, Any], scored: int, *, step: bool = False
) -> dict[str, Any]:
    """Format usage metrics shared by seats, roles and steps."""
    priced = _int(row.get("cost_priced_trials"))
    known = (
        _int(row["known_cost_trials"])
        if "known_cost_trials" in row
        else max(priced, _int(row.get("estimated_cost_trials")))
    )
    return {
        "cost_priced_trials": priced,
        "cost_coverage": _coverage(
            row.get("priced_calls"),
            row.get("total_calls"),
            known,
            scored,
            _int(row.get("unmeasured_call_trials")),
        ),
        "tool_mix": _tool_mix(row),
        **{key: _int(row.get(key)) for key in _ACTOR_INT_KEYS},
        **{
            key: _num(
                row.get(key), None if step and d == 0 and key.endswith("_mean") else d
            )
            for key, d in _ACTOR_NUM_SPECS
        },
    }


def _seat_score_metrics(row: Mapping[str, Any]) -> dict[str, Any]:
    """Extract optional individual seat-score mean and coverage counts from a row."""
    keys = ("seat_score_mean", *(col for _, col in _SEAT_SCORE_COUNT_KEYS))
    if not any(key in row for key in keys):
        return {}
    return {
        "seat_score_mean": _num(row.get("seat_score_mean"), 6),
        **{col: _int(row.get(col)) for _, col in _SEAT_SCORE_COUNT_KEYS},
    }


def _shared_metrics(row: Mapping[str, Any]) -> dict[str, Any]:
    """Format direct metrics shared by seats and roles."""
    seat_trials = _int(row.get("seat_trials"))
    scored = _int(row.get("scored_trials"))
    assigned = _int(row.get("assigned_trials"))
    return {
        "seat_trials": seat_trials,
        "scored_trials": scored,
        "lifecycle": {s: _int(row.get(s)) for s in _LIFECYCLE},
        "assigned_trials": assigned,
        "assignment_rate": round(assigned / seat_trials, 4) if seat_trials else None,
        "unpriced_requests_total": _num(row.get("unpriced_requests_total"), 0),
        "n_steps_mean": _num(row.get("n_steps_mean"), 2),
        "assignment_count_mean": _num(row.get("assignment_count_mean"), 3),
        "team_reward_mean": _num(row.get("team_reward_mean"), 6),
        **_seat_score_metrics(row),
        **_actor_fields(row, scored),
    }


def _strip_none(
    entry: dict[str, Any], keep: frozenset[str] = frozenset()
) -> dict[str, Any]:
    """Drop None optional fields and forbidden keys to keep board parts compact."""
    return {
        k: v
        for k, v in entry.items()
        if k not in FORBIDDEN_SEAT_FIELDS and (v is not None or k in keep)
    }


def build_config_team_meta(
    configs_meta: Sequence[Mapping[str, Any]],
    team_options: Mapping[str, Mapping[str, Any]],
    seat_rows: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Build sanitized `configurations[*].team` entries with shared lineup labels."""
    rows_by_config: dict[str, list[Mapping[str, Any]]] = {}
    for row in seat_rows:
        rows_by_config.setdefault(str(row["config"]), []).append(row)

    prepared: list[Any] = []
    for cfg in configs_meta:
        key = str(cfg["key"])
        opt, own_rows = team_options.get(key), rows_by_config.get(key, [])
        if opt is None and not own_rows:
            continue
        opt = opt or {}
        opt_seats = {
            s: v
            for k, v in (opt.get("seats") or {}).items()
            if (s := _text(k)) is not None
        }
        by_seat = {
            s: r for r in own_rows if (s := _text(r.get("seat_name"))) is not None
        }
        candidates = sorted({*opt_seats.keys(), *by_seat.keys()})[:MAX_CONFIG_SEATS]
        prepared.append((key, opt, opt_seats, by_seat, candidates))

    ranked = sorted(
        (rn, key, seat_name)
        for key, _, _, _, candidates in prepared
        for rn, seat_name in enumerate(candidates)
    )
    allowed: dict[str, set[str]] = {}
    for _, key, seat_name in ranked[:MAX_BOARD_META_SEATS]:
        allowed.setdefault(key, set()).add(seat_name)

    drafts: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    for key, opt, opt_seats, by_seat, candidates in prepared:
        seats: dict[str, dict[str, Any]] = {}
        label_seats: list[dict[str, Any]] = []
        for seat_name in (s for s in candidates if s in allowed.get(key, ())):
            opt_map = (
                raw if isinstance(raw := opt_seats.get(seat_name), Mapping) else {}
            )
            row = by_seat.get(seat_name, {})
            cli, model, reasoning = (
                _plan_field(opt_map, row, f) for f in ("cli", "model", "reasoning")
            )
            role, labels = _text(row.get("role")), _clean_labels(row.get("labels"))
            hv = _text(opt_map.get("harness_version")) or _text(
                row.get("observed_version")
            )
            seat_info = {
                "role": role,
                "cli": cli,
                "model": model,
                "reasoning": reasoning,
            }
            seats[seat_name] = {
                **seat_info,
                "labels": labels,
                **({"harness_version": hv} if hv is not None else {}),
                "drifted": _drifted_flag(row),
            }
            label_seats.append({"name": seat_name, **seat_info, "harness_version": hv})
        launcher = _text(opt.get("launcher"))
        outer = _text(opt.get("outer_harness"))
        entry: dict[str, Any] = {
            "lineup_digest": _text(opt.get("lineup_digest")),
            "lineup_label": "",
            "launcher": launcher,
            **({"outer_harness": outer} if outer else {}),
            **({"mixed_lineups": True} if opt.get("mixed_lineups") else {}),
            "n_seats": len(seats),
            "seats": seats,
        }
        drafts.append((key, entry, {"launcher": launcher, "seats": label_seats}))

    computed = lineup_labels([team_input for _, _, team_input in drafts])
    result: dict[str, dict[str, Any]] = {}
    for (key, entry, _), label in zip(drafts, computed, strict=True):
        full = label or entry.get("lineup_digest") or key
        entry["lineup_label"] = (
            full[: MAX_LINEUP_LABEL_CHARS - 3] + "..."
            if len(full) > MAX_LINEUP_LABEL_CHARS
            else full
        )
        result[key] = entry
    return result


def workflow_modes(
    configs_meta: Sequence[Mapping[str, Any]],
    team_configs: Mapping[str, Any],
    has_multi_step: bool,
) -> list[WorkflowMode] | None:
    """Return ordered workflow modes for team/multi-step boards, else None."""
    has_team = bool(team_configs)
    if not has_team and not has_multi_step:
        return None
    has_single = any(str(cfg["key"]) not in team_configs for cfg in configs_meta)
    pairs: tuple[tuple[WorkflowMode, bool], ...] = (
        ("single", has_single),
        ("team", has_team),
        ("multi_step", has_multi_step),
        ("mixed", has_team and has_single),
    )
    return [mode for mode, active in pairs if active]


def format_team_seats(
    seat_rows: Sequence[Mapping[str, Any]],
    map_rows: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Format per-config seat rollups with cost share and named calls."""
    maps: dict[tuple[str, str], dict[str, Any]] = defaultdict(dict)
    for item in map_rows:
        bucket = maps[item["config"], item["seat_name"]]
        field = "skill_names" if item["kind"] == "skill" else "mcp_servers"
        name = item["name"]
        if name is None or _text(name) != name:
            other = bucket.setdefault(
                field + "_other", {"other_count": 0, "other_calls": 0}
            )
            other["other_count"] += int(item["names"])
            other["other_calls"] += int(item["calls"])
        else:
            bucket.setdefault(field, {})[name] = int(item["calls"])
    safe_rows = [
        (str(r["config"]), name, r)
        for r in seat_rows
        if (name := _text(r.get("seat_name"))) is not None
    ]
    cfg_totals: dict[str, float] = {}
    for cfg, _, row in safe_rows:
        if (eff := _num(row.get("effective_cost_usd_total"))) is not None and eff > 0:
            cfg_totals[cfg] = cfg_totals.get(cfg, 0.0) + float(eff)

    keep = frozenset({"config", "seat_name", "role", "labels", "drifted"})
    formatted: list[dict[str, Any]] = []
    for cfg, seat_name, row in safe_rows:
        eff, total = _num(row.get("effective_cost_usd_total")), cfg_totals.get(cfg, 0.0)
        entry: dict[str, Any] = {
            "config": cfg,
            "seat_name": seat_name,
            **{f: _text(row.get(f)) for f in _SEAT_ID_FIELDS},
            "labels": _clean_labels(row.get("labels")),
            "drifted": _drifted_flag(row),
            **_shared_metrics(row),
            **maps.get((cfg, row["seat_name"]), {}),
            "cost_share": round(float(eff) / total, 4)
            if eff is not None and total > 0
            else None,
            "team_reward_when_assigned": _num(row.get("team_reward_when_assigned"), 6),
            "assigned_scored_trials": _int(row.get("assigned_scored_trials")),
            "team_reward_when_unassigned": _num(
                row.get("team_reward_when_unassigned"), 6
            ),
            "unassigned_scored_trials": _int(row.get("unassigned_scored_trials")),
        }
        formatted.append(_strip_none(entry, keep=keep))
    return formatted


def _identity(
    record: Mapping[str, Any] | None, *, public: bool = False
) -> tuple[bytes, dict[str, bytes]] | None:
    """Compare the outer setup separately from the normalized seat runtimes."""
    if not record or not isinstance(options := record.get("agent_options"), Mapping):
        return None
    lineup = team_lineup(options.get("seats"))
    if lineup is None:
        return None
    outer = dict(record)
    if public and "judges" in outer:
        # The leaderboard orders public judges by sample count.
        outer["judges"] = sorted(
            map(public_judge, outer["judges"]), key=canonical_team_bytes
        )
    outer.pop("model_name", None)
    outer["agent_options"] = {
        k: v for k, v in options.items() if k not in ("seats", "lineup_digest")
    }
    return canonical_team_bytes(outer), {
        name: canonical_team_bytes(seat) for name, seat in lineup[0].items()
    }


def _matched_substitutions(
    team_options: Mapping[str, Mapping[str, Any]],
    match_rows: Sequence[Mapping[str, Any]],
    values: Sequence[TrialValue],
) -> list[dict[str, Any]]:
    """Pair single-seat changes on shared tasks with equal scored versions."""
    records: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for record in match_rows:
        records[record["config"]].append(record)

    groups: dict[tuple[bytes, bytes], list[str]] = defaultdict(list)
    seats: dict[str, dict[str, bytes]] = {}
    versions: dict[tuple[str, str], set[int]] = defaultdict(set)
    trial_versions: dict[str, dict[str, int]] = defaultdict(dict)
    for key in nsmallest(MAX_MATCH_CONFIGS, records.keys() & team_options.keys()):
        public = _identity(team_options[key].get("configuration"), public=True)
        if public is None:
            continue
        own = records[key]
        private = _identity(own[0]["evaluation_config"])
        if private is None or private[1] != public[1]:
            continue
        if any(_identity(r["evaluation_config"]) != private for r in own[1:]):
            continue
        groups[public[0], private[0]].append(key)
        seats[key] = public[1]
        for record in own:
            trial_versions[key].update(record["trial_versions"])
            for task, version in record["task_versions"]:
                if version is not None:
                    versions[key, task].add(version)

    measures = ("reward", "cost_usd", "wall_seconds")
    samples: dict[tuple[str, str, str], dict[int, list[float]]] = defaultdict(dict)
    for row in values:
        if row.key not in measures or row.config not in seats:
            continue
        version = trial_versions[row.config].get(row.trial)
        if version is not None and (value := _num(row.value)) is not None:
            samples[row.config, row.key, row.task].setdefault(version, []).append(value)

    # Weight versions equally even when the lineups ran different numbers of trials.
    means: dict[tuple[str, str], dict[str, float]] = defaultdict(dict)
    for (config, measure, task), by_version in samples.items():
        if by_version.keys() == versions.get((config, task)):
            means[config, measure][task] = fmean(fmean(v) for v in by_version.values())

    matches = []
    for group in groups.values():
        for a, b in combinations(group, 2):
            if seats[a].keys() != seats[b].keys():
                continue
            changed = [name for name in seats[a] if seats[a][name] != seats[b][name]]
            if len(changed) != 1 or _text(changed[0]) is None:
                continue
            metrics = {}
            for measure in measures:
                left, right = means[a, measure], means[b, measure]
                shared = sorted(
                    task
                    for task in left.keys() & right.keys()
                    if (va := versions.get((a, task))) is not None
                    and (vb := versions.get((b, task))) is not None
                    and va == vb
                )
                if not shared:
                    continue
                baseline = fmean(left[t] for t in shared)
                other = fmean(right[t] for t in shared)
                metrics[measure] = {
                    "shared_tasks": len(shared),
                    "mean_a": round(baseline, 6),
                    "mean_b": round(other, 6),
                    "delta": round(other - baseline, 6),
                }
            if metrics:
                matches.append(
                    {
                        "config_a": a,
                        "config_b": b,
                        "seat_name": changed[0],
                        "fixed_seats": len(seats[a]) - 1,
                        "metrics": metrics,
                    }
                )
                if len(matches) == MAX_MATCHED_SUBSTITUTIONS:
                    return matches
    return matches


def build_team_roles(
    role_rows: Sequence[Mapping[str, Any]],
    matches: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Describe role appearances separately from paired substitutions."""
    appearances = [
        _strip_none(
            {
                "role": _text(row.get("role")),
                "labels": _clean_labels(row.get("labels")),
                "cli": _text(row.get("cli")),
                "model": _text(row.get("model")),
                "reasoning": _text(row.get("reasoning")),
                "drifted": _drifted_flag(row),
                "lineups": _int(row.get("lineups")),
                "seat_instances": _int(row.get("seat_instances")),
                **_shared_metrics(row),
            },
            keep=frozenset({"role", "labels", "cli", "model", "reasoning", "drifted"}),
        )
        for row in role_rows
    ]
    return {"appearances": appearances, "matched_substitutions": list(matches)}


def select_seat_task_budget(
    seat_rows: Sequence[Mapping[str, Any]],
) -> tuple[list[str], list[str]]:
    """Select up to `MAX_BOARD_SEAT_TASK_SEATS` `(config, seat)` pairs round-robin."""
    by_config: dict[str, list[tuple[int, int, str]]] = {}
    for row in seat_rows:
        if (seat_name := _text(row.get("seat_name"))) is not None:
            by_config.setdefault(str(row["config"]), []).append(
                (
                    -_int(row.get("scored_trials")),
                    -_int(row.get("seat_trials")),
                    seat_name,
                )
            )
    chosen = sorted(
        (rn, cfg, seat_name)
        for cfg, items in by_config.items()
        for rn, (_, _, seat_name) in enumerate(sorted(items))
    )[:MAX_BOARD_SEAT_TASK_SEATS]
    return [cfg for _, cfg, _ in chosen], [seat for _, _, seat in chosen]


def build_team_seat_tasks(
    task_rows: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Pack SQL-collapsed per-seat task arrays into sparse `task_indices` vectors."""
    by_config: dict[str, list[tuple[str, Mapping[str, Any]]]] = {}
    for row in task_rows:
        if (seat_name := _text(row.get("seat_name"))) is not None:
            by_config.setdefault(str(row["config"]), []).append((seat_name, row))

    parts: list[dict[str, Any]] = []
    for cfg in sorted(by_config):
        rows = by_config[cfg]
        tasks = sorted(
            {str(t) for _, r in rows for t in (r.get("tasks") or ()) if t is not None}
        )
        pos = {task: idx for idx, task in enumerate(tasks)}
        seats_out: dict[str, dict[str, Any]] = {}
        for seat, row in sorted(rows, key=lambda item: item[0]):
            means = {
                m: vals
                for m, d in SEAT_TASK_MEASURES
                for vals in ([_num(x, d) for x in (row.get(f"{m}_arr") or ())],)
                if any(v is not None for v in vals)
            }
            seat_entry: dict[str, Any] = {
                "task_indices": [pos[str(t)] for t in (row.get("tasks") or ())],
                "mean": means,
                "n": [
                    c if (c := _int(v)) > 0 else None for v in (row.get("n_arr") or ())
                ],
            }
            if any(f"{col}_arr" in row for _, col in _SEAT_SCORE_COUNT_KEYS):
                seat_counts = {
                    short: [_int(v) for v in (row.get(f"{col}_arr") or ())]
                    for short, col in _SEAT_SCORE_COUNT_KEYS
                }
                if any(any(vals) for vals in seat_counts.values()):
                    seat_entry["seat_score"] = seat_counts
            seats_out[seat] = seat_entry
        parts.append({"config": cfg, "tasks": tasks, "seats": seats_out})
    return parts


def _workflow_steps(
    rows: Sequence[Mapping[str, Any]], seats: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Attach step usage to the matching seat and keep grade dimensions on phases."""
    by_seat = {(s["config"], s["seat_name"]): s for s in seats}
    # The client selects by string. A slash cannot occur in a declared step name.
    overflow = "__other__"
    collisions = {r["config"] for r in rows if _text(r["step"]) == overflow}
    phases = []
    for row in rows:
        config, seat = row["config"], row["seat_name"]
        step = _text(row["step"])
        if row["step"] == "":
            step = "Other / overflow" if config in collisions else overflow
        elif step is None:
            continue
        if seat is not None and (seat := _text(seat)) is None:
            continue
        entry: dict[str, Any] = {"step": step, "trials": _int(row["trials"])}
        if row["step"] == "":
            entry["is_other"] = True
        if measured := _int(row["metric_trials"]):
            entry.update(_strip_none(_actor_fields(row, measured, step=True)))
        if seat is not None:
            if (target := by_seat.get((config, seat))) is not None:
                target.setdefault("steps", []).append(entry)
            continue
        entry["config"] = config
        dimensions = {
            name: {"mean": mean, "n": _int(values["n"])}
            for name, values in (row.get("dimensions") or {}).items()
            if (mean := _num(values["mean"], 6)) is not None
        }
        if dimensions:
            entry["dimensions"] = dimensions
        if reward := dimensions.get("reward"):
            entry["reward_mean"] = reward["mean"]
            entry["reward_trials"] = reward["n"]
        if findings := dimensions.get("findings"):
            entry["findings_mean"] = findings["mean"]
        phases.append(entry)
    return phases


def build_team_sections(
    *,
    configs_meta: Sequence[Mapping[str, Any]],
    team_options: Mapping[str, Mapping[str, Any]],
    seat_rows: Sequence[Mapping[str, Any]],
    role_rows: Sequence[Mapping[str, Any]],
    task_rows: Sequence[Mapping[str, Any]],
    values: Sequence[TrialValue] = (),
    map_rows: Sequence[Mapping[str, Any]] = (),
    match_rows: Sequence[Mapping[str, Any]] = (),
    step_rows: Sequence[Mapping[str, Any]] = (),
    has_steps: bool = False,
) -> dict[str, Any]:
    """Assemble the team roster and rollups off the event loop."""
    team_meta = build_config_team_meta(configs_meta, team_options, seat_rows)
    matches = (
        _matched_substitutions(team_options, match_rows, values) if match_rows else []
    )
    team_roles = build_team_roles(role_rows, matches) if role_rows or matches else None
    team_seats = format_team_seats(seat_rows, map_rows)
    return {
        "team_meta": team_meta,
        "workflow_modes": workflow_modes(configs_meta, team_meta, has_steps),
        "team_seats": team_seats,
        "team_roles": team_roles,
        "team_seat_tasks": build_team_seat_tasks(task_rows),
        "workflow_steps": _workflow_steps(step_rows, team_seats),
        "oversized": {
            row["config"]: count
            for row in step_rows
            if (count := _int(row.get("oversized_reward_records")))
        },
    }
