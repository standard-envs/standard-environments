"""Pure team roster and per-seat rollups."""

from __future__ import annotations

import math
from collections.abc import Collection, Mapping, Sequence
from decimal import Decimal
from typing import Any

from ge_api.schemas import WorkflowMode
from ge_api.services.analyze_queries import MAX_BOARD_SEAT_TASK_SEATS
from ge_api.services.leaderboard_facets import lineup_labels
from ge_api.services.leaderboard_workflows import safe_team_labels, safe_team_text
from ge_api.services.trace_tool_metrics import TOOL_CLASS_NAMES
from ge_cli_core.team import TEAM_HARNESS

#: Private seat fields that must never enter any Analyze board part (ADR-0111).
FORBIDDEN_SEAT_FIELDS = frozenset({"startup_error", "trajectory_path", "trace_digest"})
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
)


def _num(value: Any, digits: int | None = None) -> float | int | None:
    """Convert numeric/Decimal values to finite JSON numbers, optionally rounded."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        value = float(value)
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    if digits is None:
        return value
    return int(round(value)) if digits == 0 else round(float(value), digits)


def _int(value: Any) -> int:
    """Convert a count aggregate to an int, defaulting None to 0."""
    return 0 if value is None else int(value)


_clean_labels = safe_team_labels
_text = safe_team_text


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
    cfg_dict = {
        "harness": cfg.harness,
        "model_provider": cfg.model_provider,
        "agent_options": options,
    }
    if raw_originals and included_digests is not None:
        is_team = any(_is_team_config_dict(item) for item in originals)
    else:
        is_team = _is_team_config_dict(cfg_dict) or any(
            _is_team_config_dict(item) for item in originals
        )
    if not is_team:
        return None
    raw_seats = options.get("seats")
    launcher = _text(options.get("launcher"))
    outer_harness = _text(options.get("outer_harness"))
    lineup_digest = _text(options.get("lineup_digest"))
    if (
        lineup_digest is None
        and isinstance(cfg.model_name, str)
        and cfg.model_name.startswith("sha256:")
    ):
        lineup_digest = cfg.model_name
    if launcher is None:
        if cfg.harness == TEAM_HARNESS:
            launcher = "hosted"
        elif raw_seats == "Mixed":
            launcher = "mixed"
        elif outer_harness is not None or (
            isinstance(raw_seats, Mapping) and raw_seats
        ):
            launcher = "package"
    return {
        "lineup_digest": None if raw_seats == "Mixed" else lineup_digest,
        "launcher": launcher,
        "outer_harness": outer_harness,
        "mixed_lineups": raw_seats == "Mixed",
        "seats": dict(raw_seats) if isinstance(raw_seats, Mapping) else {},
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


#: Numeric metric specs shared across seats, roles, and workflow steps.
_ACTOR_NUM_SPECS: tuple[tuple[str, int], ...] = (
    ("turns_mean", 2),
    ("llm_calls_mean", 2),
    ("truncated_turns_mean", 3),
    ("input_tokens_mean", 0),
    ("cached_tokens_mean", 0),
    ("cache_write_tokens_mean", 0),
    ("output_tokens_mean", 0),
    ("reasoning_tokens_mean", 0),
    ("cost_usd_mean", 6),
    ("cost_usd_total", 6),
    ("estimated_cost_usd_mean", 6),
    ("estimated_cost_usd_total", 6),
    ("known_cost_usd_total", 6),
    ("wall_seconds_mean", 3),
    ("wall_seconds_median", 3),
    ("agent_seconds_mean", 3),
    ("agent_seconds_median", 3),
    ("output_tokens_per_second_mean", 2),
    ("ttft_p50_ms_median", 2),
    ("ttft_p50_ms_mean", 2),
    ("ttft_p90_ms_median", 2),
    ("ttft_p90_ms_mean", 2),
    ("tool_calls_mean", 2),
    ("tool_errors_mean", 3),
    ("tool_error_rate", 4),
    ("read_edit_ratio", 3),
    ("commands_mean", 2),
    ("skill_calls_mean", 3),
    ("mcp_calls_mean", 3),
    ("priced_calls", 0),
    ("total_calls", 0),
    ("tool_errors_total", 0),
)
#: Extra numeric metric specs present on seat and role rollups.
_SEAT_EXTRA_NUM_SPECS: tuple[tuple[str, int], ...] = (
    ("assignment_count_mean", 3),
    ("n_steps_mean", 2),
    ("uncached_input_tokens_mean", 0),
    ("cache_hit_rate", 4),
    ("thinking_share", 4),
    ("effective_cost_usd_mean", 6),
    ("effective_cost_usd_total", 6),
    ("skills_used_mean", 3),
    ("mcp_servers_used_mean", 3),
    ("team_reward_mean", 6),
    ("unpriced_requests_total", 0),
)
_ACTOR_INT_KEYS = ("ttft_trials",)


def _actor_fields(
    row: Mapping[str, Any],
    trial_count: int,
    extra_nums: Sequence[tuple[str, int]] = (),
    extra_ints: Sequence[str] = (),
) -> dict[str, Any]:
    """Extract shared numeric, count, cost-coverage, and tool-mix fields."""
    cost_priced_trials = _int(row.get("cost_priced_trials"))
    known_cost_trials = (
        _int(row["known_cost_trials"])
        if "known_cost_trials" in row
        else max(cost_priced_trials, _int(row.get("estimated_cost_trials")))
    )
    unmeasured_call_trials = _int(row.get("unmeasured_call_trials"))
    return {
        "cost_priced_trials": cost_priced_trials,
        "cost_coverage": _coverage(
            row.get("priced_calls"),
            row.get("total_calls"),
            known_cost_trials,
            trial_count,
            unmeasured_call_trials,
        ),
        "tool_mix": _tool_mix(row),
        **{key: _int(row.get(key)) for key in (*_ACTOR_INT_KEYS, *extra_ints)},
        **{key: _num(row.get(key), d) for key, d in (*_ACTOR_NUM_SPECS, *extra_nums)},
    }


def _shared_metrics(row: Mapping[str, Any]) -> dict[str, Any]:
    """Format direct seat metrics for `team_seats`."""
    seat_trials = _int(row.get("seat_trials"))
    scored_trials = _int(row.get("scored_trials"))
    assigned_trials = _int(row.get("assigned_trials"))
    return {
        "seat_trials": seat_trials,
        "scored_trials": scored_trials,
        "lifecycle": {
            status: _int(row.get(status))
            for status in (
                "completed",
                "unassigned",
                "startup_failed",
                "errored",
                "timed_out",
                "unknown",
            )
        },
        "assigned_trials": assigned_trials,
        "assignment_rate": (
            round(assigned_trials / seat_trials, 4) if seat_trials else None
        ),
        **_actor_fields(
            row,
            scored_trials,
            _SEAT_EXTRA_NUM_SPECS,
            ("estimated_cost_trials",),
        ),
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

    drafts: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    for cfg in configs_meta:
        key = str(cfg["key"])
        opt = team_options.get(key)
        own_rows = rows_by_config.get(key, [])
        if opt is None and not own_rows:
            continue
        opt = opt or {}
        raw_opt_seats: Mapping[str, Any] = opt.get("seats") or {}
        opt_seats = {
            safe_name: val
            for raw_name, val in raw_opt_seats.items()
            if (safe_name := _text(raw_name)) is not None
        }
        by_seat = {
            safe_name: r
            for r in own_rows
            if (safe_name := _text(r.get("seat_name"))) is not None
        }
        seat_names = sorted({*opt_seats.keys(), *by_seat.keys()})
        seats: dict[str, dict[str, Any]] = {}
        label_seats: list[dict[str, Any]] = []
        for seat_name in seat_names:
            raw_opt = opt_seats.get(seat_name)
            opt_map = raw_opt if isinstance(raw_opt, Mapping) else {}
            row = by_seat.get(seat_name, {})
            cli = (
                _text(opt_map.get("cli"))
                or _text(row.get("planned_cli"))
                or (
                    None
                    if row.get("has_planned_cli")
                    else _text(row.get("observed_cli"))
                )
            )
            model = (
                _text(opt_map.get("model"))
                or _text(row.get("planned_model"))
                or (
                    None
                    if row.get("has_planned_model")
                    else _text(row.get("observed_model"))
                )
            )
            reasoning = (
                _text(opt_map.get("reasoning"))
                or _text(row.get("planned_reasoning"))
                or (
                    None
                    if row.get("has_planned_reasoning")
                    else _text(row.get("observed_reasoning"))
                )
            )
            role = _text(row.get("role"))
            labels = _clean_labels(row.get("labels"))
            harness_version = _text(opt_map.get("harness_version")) or _text(
                row.get("observed_version")
            )
            drifted = bool(row.get("drifted"))
            seats[seat_name] = {
                "role": role,
                "labels": labels,
                "cli": cli,
                "model": model,
                "reasoning": reasoning,
                **(
                    {"harness_version": harness_version}
                    if harness_version is not None
                    else {}
                ),
                "drifted": drifted,
            }
            label_seats.append(
                {
                    "name": seat_name,
                    "cli": cli,
                    "model": model,
                    "role": role,
                    "reasoning": reasoning,
                    "harness_version": harness_version,
                }
            )
        launcher = _text(opt.get("launcher"))
        outer_harness = _text(opt.get("outer_harness"))
        entry: dict[str, Any] = {
            "lineup_digest": _text(opt.get("lineup_digest")),
            "lineup_label": "",
            "launcher": launcher,
            **({"outer_harness": outer_harness} if outer_harness else {}),
            **({"mixed_lineups": True} if opt.get("mixed_lineups") else {}),
            "n_seats": len(seats),
            "seats": seats,
        }
        drafts.append((key, entry, {"launcher": launcher, "seats": label_seats}))

    computed = lineup_labels([team_input for _, _, team_input in drafts])
    result: dict[str, dict[str, Any]] = {}
    for (key, entry, _), label in zip(drafts, computed, strict=True):
        entry["lineup_label"] = label or entry.get("lineup_digest") or key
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
    modes: list[WorkflowMode] = []
    if has_single:
        modes.append("single")
    if has_team:
        modes.append("team")
    if has_multi_step:
        modes.append("multi_step")
    if has_team and has_single:
        modes.append("mixed")
    return modes


def format_team_seats(
    seat_rows: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Format per-config seat rollups with cost share."""
    safe_rows = [
        (str(row["config"]), seat_name, row)
        for row in seat_rows
        if (seat_name := _text(row.get("seat_name"))) is not None
    ]
    config_cost_totals: dict[str, float] = {}
    for cfg, _, row in safe_rows:
        eff = _num(row.get("effective_cost_usd_total"))
        if eff is not None and eff > 0:
            config_cost_totals[cfg] = config_cost_totals.get(cfg, 0.0) + float(eff)

    formatted: list[dict[str, Any]] = []
    for cfg, seat_name, row in safe_rows:
        eff_total = _num(row.get("effective_cost_usd_total"))
        cfg_total = config_cost_totals.get(cfg, 0.0)
        cost_share = (
            round(float(eff_total) / cfg_total, 4)
            if eff_total is not None and cfg_total > 0
            else None
        )
        entry: dict[str, Any] = {
            "config": cfg,
            "seat_name": seat_name,
            "role": _text(row.get("role")),
            "labels": _clean_labels(row.get("labels")),
            "planned_cli": _text(row.get("planned_cli")),
            "planned_model": _text(row.get("planned_model")),
            "planned_reasoning": _text(row.get("planned_reasoning")),
            "observed_cli": _text(row.get("observed_cli")),
            "observed_model": _text(row.get("observed_model")),
            "observed_reasoning": _text(row.get("observed_reasoning")),
            "drifted": bool(row.get("drifted")),
            **_shared_metrics(row),
            "cost_share": cost_share,
            "team_reward_when_assigned": _num(row.get("team_reward_when_assigned"), 6),
            "assigned_scored_trials": _int(row.get("assigned_scored_trials")),
            "team_reward_when_unassigned": _num(
                row.get("team_reward_when_unassigned"), 6
            ),
            "unassigned_scored_trials": _int(row.get("unassigned_scored_trials")),
        }
        formatted.append(
            _strip_none(
                entry,
                keep=frozenset({"config", "seat_name", "role", "labels", "drifted"}),
            )
        )
    return formatted


def select_seat_task_budget(
    seat_rows: Sequence[Mapping[str, Any]],
) -> tuple[list[str], list[str]]:
    """Select up to `MAX_BOARD_SEAT_TASK_SEATS` `(config, seat)` pairs round-robin."""
    by_config: dict[str, list[tuple[int, int, str]]] = {}
    for row in seat_rows:
        if (seat_name := _text(row.get("seat_name"))) is None:
            continue
        by_config.setdefault(str(row["config"]), []).append(
            (-_int(row.get("scored_trials")), -_int(row.get("seat_trials")), seat_name)
        )
    ranked: list[tuple[int, str, str]] = []
    for cfg, items in by_config.items():
        for rn, (_, _, seat_name) in enumerate(sorted(items)):
            ranked.append((rn, cfg, seat_name))
    ranked.sort()
    chosen = ranked[:MAX_BOARD_SEAT_TASK_SEATS]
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
        pos_by_task = {task: idx for idx, task in enumerate(tasks)}
        seats_out: dict[str, dict[str, Any]] = {}
        for seat, row in sorted(rows, key=lambda item: item[0]):
            seat_tasks = [str(t) for t in (row.get("tasks") or ())]
            indices = [pos_by_task[t] for t in seat_tasks]
            raw_n = row.get("n_arr") or ()
            counts = [count if (count := _int(v)) > 0 else None for v in raw_n]
            means: dict[str, list[float | int | None]] = {}
            for measure, digits in SEAT_TASK_MEASURES:
                raw_vals = row.get(f"{measure}_arr") or ()
                vals = [_num(v, digits) for v in raw_vals]
                if any(v is not None for v in vals):
                    means[measure] = vals
            seats_out[seat] = {"task_indices": indices, "mean": means, "n": counts}
        parts.append({"config": cfg, "tasks": tasks, "seats": seats_out})
    return parts


def build_team_sections(
    *,
    configs_meta: Sequence[Mapping[str, Any]],
    team_options: Mapping[str, Mapping[str, Any]],
    seat_rows: Sequence[Mapping[str, Any]],
    task_rows: Sequence[Mapping[str, Any]],
    has_steps: bool = False,
) -> dict[str, Any]:
    """Assemble team roster, seat, and seat-task board sections off the event loop."""
    team_meta = build_config_team_meta(configs_meta, team_options, seat_rows)
    team_seats = format_team_seats(seat_rows)
    team_seat_tasks = build_team_seat_tasks(task_rows)
    modes = workflow_modes(configs_meta, team_meta, has_steps)
    return {
        "team_meta": team_meta,
        "workflow_modes": modes,
        "team_seats": team_seats,
        "team_seat_tasks": team_seat_tasks,
    }
