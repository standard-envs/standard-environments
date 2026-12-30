"""DB-free unit tests for Analyze team parts, SQL contracts, and pure rollups."""

from __future__ import annotations

import copy
import json
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from ge_api.services import analyze_queries as q
from ge_api.services.analyze_parts import (
    BOARD_PART,
    FIRST_VIEW,
    TEAM_APART,
    VIEW_PARTS,
    Part,
    assemble,
    format_parts_digest,
    split,
)
from ge_api.services.analyze_team import (
    FORBIDDEN_SEAT_FIELDS,
    build_config_team_meta,
    build_team_seat_tasks,
    build_team_sections,
    extract_team_option,
    format_team_seats,
    select_seat_task_budget,
    workflow_modes,
)


def _base_document() -> dict[str, Any]:
    """Minimal single-agent board document with cells, task_field, tool_names, tasks."""
    return {
        "cells": [
            {
                "config": "c1",
                "task": "acme/t1",
                "key": "reward",
                "mean": 0.75,
                "n": 2,
                "lo": 0.5,
                "hi": 1.0,
                "sd": 0.35,
            },
            {
                "config": "c1",
                "task": "acme/t1",
                "key": "cost_usd",
                "mean": 1.2,
                "n": 2,
                "lo": 1.0,
                "hi": 1.4,
                "sd": 0.28,
            },
        ],
        "task_field": [{"task": "acme/t1", "key": "reward", "median": 0.75}],
        "tool_names": [{"config": "c1", "name": "bash", "calls": 4}],
        "tasks": [{"task": "acme/t1", "org": "acme", "name": "t1", "case": None}],
        "configs": [{"config": "c1", "key": "reward", "value": 0.75}],
    }


def _team_document() -> dict[str, Any]:
    """Board document enriched with multi-config team lazy sections."""
    doc = copy.deepcopy(_base_document())
    doc["workflow_modes"] = ["team", "multi_step"]
    doc["team_seats"] = [
        {"config": "c1", "seat_name": "lead", "role": "orchestrator", "seat_trials": 2},
        {"config": "c2", "seat_name": "dev", "role": "worker", "seat_trials": 3},
    ]
    doc["team_seat_tasks"] = [
        {
            "config": "c1",
            "tasks": ["acme/t1"],
            "seats": {
                "lead": {"task_indices": [0], "mean": {"cost_usd": [0.4]}, "n": [2]}
            },
        },
        {
            "config": "c2",
            "tasks": ["acme/t1"],
            "seats": {
                "dev": {"task_indices": [0], "mean": {"cost_usd": [0.2]}, "n": [3]}
            },
        },
    ]
    return doc


def _strings(value: Any) -> set[str]:
    """Collect every key and string value recursively from a JSON structure."""
    if isinstance(value, dict):
        return set(value) | {s for v in value.values() for s in _strings(v)}
    if isinstance(value, list):
        return {s for v in value for s in _strings(v)}
    return {value} if isinstance(value, str) else set()


def test_team_apart_preserves_view_parts_and_rolling_deploy_assembly() -> None:
    """Unkeyed TEAM_APART parts omit REST placeholders so pre-PR readers assemble
    full multi-config team sections while VIEW_PARTS and first_view.later stay fixed."""
    base_parts = {p.part: p for p in split(_base_document())}
    team_doc = _team_document()
    team_parts = {p.part: p for p in split(team_doc)}

    assert VIEW_PARTS == (BOARD_PART, '["tasks"]')
    assert TEAM_APART == ("team_seats", "team_seat_tasks")
    assert "team_later" not in base_parts[BOARD_PART].content[FIRST_VIEW]
    assert "team_later" in team_parts[BOARD_PART].content[FIRST_VIEW]
    assert "team_seats" not in team_parts[BOARD_PART].content
    assert "team_seat_tasks" not in team_parts[BOARD_PART].content
    assert (
        team_parts[BOARD_PART].content[FIRST_VIEW]["later"]
        == base_parts[BOARD_PART].content[FIRST_VIEW]["later"]
    )

    expected_lazy_names = {json.dumps(["team_seats"]), json.dumps(["team_seat_tasks"])}
    assert expected_lazy_names <= set(team_parts)
    expected_team_later = Part(
        "", {name: team_parts[name].digest for name in expected_lazy_names}
    ).digest
    assert (
        team_parts[BOARD_PART].content[FIRST_VIEW]["team_later"] == expected_team_later
    )

    changed = copy.deepcopy(team_doc)
    changed["team_seats"][0]["seat_trials"] = 5
    changed_parts = {p.part: p for p in split(changed)}
    assert (
        changed_parts[BOARD_PART].content[FIRST_VIEW]["later"]
        == team_parts[BOARD_PART].content[FIRST_VIEW]["later"]
    )
    assert (
        changed_parts[BOARD_PART].content[FIRST_VIEW]["team_later"]
        != team_parts[BOARD_PART].content[FIRST_VIEW]["team_later"]
    )

    board_rows = [(p.part, p.digest) for p in team_parts.values()]
    v1 = format_parts_digest(board_rows, whole=False)
    assert v1 is not None
    assert 'b:["board"]=' in v1
    assert 'b:["tasks"]=' in v1
    assert "team_seats" not in v1

    # Reverse part order (board last) still preserves full multi-config team lists.
    reversed_rows = [(p.part, p.content) for p in reversed(list(team_parts.values()))]
    assembled = assemble(reversed_rows)
    assert assembled["team_seats"] == team_doc["team_seats"]
    assert assembled["team_seat_tasks"] == team_doc["team_seat_tasks"]


def test_team_sql_joins_root_trial_id_and_enforces_board_wide_budget() -> None:
    """Team SQL joins on root_trial_id, enforces strict am.cost_usd, reads precomputed
    scalar counts, uses canonical drift rules, and caps TEAM_SEAT_TASKS board-wide."""
    for sql in (q.TEAM_SEATS, q.TEAM_SEAT_TASKS):
        assert "CAST(:configs AS text[])" in sql
        assert "CAST(:trials AS uuid[])" in sql
        assert "o.root_trial_id" in sql
        for forbidden in FORBIDDEN_SEAT_FIELDS:
            assert forbidden not in sql
    assert "DISTINCT ON (m.config, t.root_trial_id)" in q.TEAM_SEATS
    assert "tm.cost_usd" not in q.TEAM_SEATS
    assert "tm.cost_usd" not in q.TEAM_SEAT_TASKS
    assert "jsonb_each_text" not in q.TEAM_SEATS
    assert "jsonb_object_keys" not in q.TEAM_SEATS
    for key in ("commands_total", "skills_used", "mcp_servers_used"):
        assert f"am.document->'metrics'->'{key}'->>'value'" in q.TEAM_SEATS

    # Canonical seat_drifted SQL equivalence: CLI aliases, model suffix, reasoning set.
    assert "THEN 'claude-code'" in q.TEAM_SEATS
    assert "strpos(" in q.TEAM_SEATS
    assert "string_to_array(" in q.TEAM_SEATS
    assert "@>" in q.TEAM_SEATS
    assert "IS NULL OR" in q.TEAM_SEATS
    assert "WHEN pg_column_compression(tm.planned_model) IS NULL" in q.TEAM_SEATS
    assert "has_planned_cli" in q.TEAM_SEATS
    assert "has_planned_model" in q.TEAM_SEATS
    assert "has_planned_reasoning" in q.TEAM_SEATS
    assert "known_cost_trials" in q.TEAM_SEATS
    assert "WHERE o.outcome_class = 'scored' AND am.total_calls IS NULL" in q.TEAM_SEATS

    # O(1) streaming consensus (no count(DISTINCT ...) on metadata) + inline doc guard.
    assert "count(DISTINCT " not in q.TEAM_SEATS.split("SELECT o.config,", 1)[1]
    assert "min(" in q.TEAM_SEATS and "= max(" in q.TEAM_SEATS
    assert q.MAX_ACTOR_DOCUMENT_BYTES == 2048
    assert "pg_column_compression(am.document) IS NULL" in q.TEAM_SEATS
    assert (
        f"pg_column_size(am.document) <= {q.MAX_ACTOR_DOCUMENT_BYTES}" in q.TEAM_SEATS
    )

    # TASKS workflow flag predicates for multi-step and team-tag detection.
    assert "t.runtime_has_explicit_steps" in q.TASKS
    assert "'multi-step'" in q.TASKS
    assert "'team-harness'" in q.TASKS
    assert "'start-sh'" in q.TASKS

    # Pre-GROUP BY seat scan cap + board-wide TEAM_SEATS / TEAM_SEAT_TASKS budgets.
    assert q.MAX_CONFIG_SEATS == 100
    assert q.MAX_CONFIG_SEAT_SCAN == 4_000
    assert q.MAX_BOARD_SEAT_SCAN == 64_000
    assert q.MAX_BOARD_SEAT_ROWS == 160_000
    assert "CROSS JOIN LATERAL" in q.TEAM_SEATS
    assert "LIMIT cb.max_scan" in q.TEAM_SEATS
    assert "GREATEST(100," not in q.TEAM_SEATS
    assert "sum(c.cfg_trials) OVER (" in q.TEAM_SEATS
    assert f"cum_rows <= {q.MAX_BOARD_SEAT_ROWS}" in q.TEAM_SEATS
    assert "tm.seat_name = ts.seat_name" in q.TEAM_SEATS
    assert q.MAX_BOARD_SEAT_TASK_SEATS == 256
    assert q.MAX_BOARD_SEAT_TASK_CELLS == 32_000
    assert "CAST(:seat_configs AS text[])" in q.TEAM_SEAT_TASKS
    assert "CAST(:seat_names AS text[])" in q.TEAM_SEAT_TASKS
    assert "task_budget AS MATERIALIZED" in q.TEAM_SEAT_TASKS
    assert 'array_agg(task ORDER BY task COLLATE "C") AS tasks' in q.TEAM_SEAT_TASKS
    assert "bool_and(tm.labels IS NULL OR (" in q.TEAM_SEATS
    assert "pg_column_compression(tm.seat_name) IS NULL" in q.TEAM_SEATS
    assert f"pg_column_size(tm.seat_name) <= {q.MAX_TEAM_TEXT_BYTES}" in q.TEAM_SEATS


def test_measured_cost_and_coverage_handle_estimates_and_unmeasured_calls() -> None:
    """`cost_coverage` counts sealed estimates when calls are absent, and returns None
    when a costed trial lacks `total_calls` while other trials report calls."""
    estimated_only = {
        "config": "c1",
        "seat_name": "lead",
        "role": "orchestrator",
        "labels": {"rung": "HIGH"},
        "seat_trials": 2,
        "scored_trials": 2,
        "completed": 2,
        "assigned_trials": 2,
        "cost_usd_mean": None,
        "cost_usd_total": None,
        "cost_priced_trials": 0,
        "estimated_cost_usd_mean": Decimal("0.75"),
        "estimated_cost_usd_total": Decimal("1.5"),
        "estimated_cost_trials": 2,
        "known_cost_trials": 2,
        "unmeasured_call_trials": 2,
        "effective_cost_usd_mean": Decimal("0.75"),
        "effective_cost_usd_total": Decimal("1.5"),
    }
    mixed_calls = {
        **estimated_only,
        "seat_name": "dev",
        "priced_calls": 4,
        "total_calls": 4,
        "unmeasured_call_trials": 1,
    }
    priced_calls_row = {
        **estimated_only,
        "seat_name": "qa",
        "priced_calls": 3,
        "total_calls": 5,
        "unmeasured_call_trials": 0,
    }
    seats = {
        s["seat_name"]: s
        for s in format_team_seats([estimated_only, mixed_calls, priced_calls_row])
    }
    assert "cost_usd_mean" not in seats["lead"]
    assert "priced_calls" not in seats["lead"]
    assert "total_calls" not in seats["lead"]
    assert seats["lead"]["cost_priced_trials"] == 0
    assert seats["lead"]["cost_coverage"] == 1.0
    assert "cost_coverage" not in seats["dev"]
    assert seats["qa"]["cost_coverage"] == 0.6


def test_build_config_team_meta_distinguishes_absent_vs_conflicting_plans() -> None:
    """Conflicting pooled plans (`has_planned_*=True`, `planned_*=None`) never fall
    back to `observed_*`, whereas genuinely absent plans do (ADR-0111)."""
    meta = build_config_team_meta(
        [{"key": "c1"}],
        {"c1": {"launcher": "mixed", "mixed_lineups": True, "seats": {}}},
        [
            {
                "config": "c1",
                "seat_name": "conflicting",
                "role": "orchestrator",
                "labels": {},
                "planned_cli": None,
                "planned_model": None,
                "planned_reasoning": None,
                "has_planned_cli": True,
                "has_planned_model": True,
                "has_planned_reasoning": True,
                "observed_cli": "claude-code",
                "observed_model": "haiku",
                "observed_reasoning": "low",
                "drifted": True,
            },
            {
                "config": "c1",
                "seat_name": "unplanned",
                "role": "worker",
                "labels": {},
                "planned_cli": None,
                "planned_model": None,
                "planned_reasoning": None,
                "has_planned_cli": False,
                "has_planned_model": False,
                "has_planned_reasoning": False,
                "observed_cli": "codex",
                "observed_model": "gpt-6-luna",
                "observed_reasoning": "high",
                "drifted": False,
            },
        ],
    )
    seats = meta["c1"]["seats"]
    assert seats["conflicting"]["cli"] is None
    assert seats["conflicting"]["model"] is None
    assert seats["conflicting"]["reasoning"] is None
    assert seats["conflicting"]["drifted"] is True
    assert seats["unplanned"]["cli"] == "codex"
    assert seats["unplanned"]["model"] == "gpt-6-luna"
    assert seats["unplanned"]["reasoning"] == "high"
    assert "haiku" not in meta["c1"]["lineup_label"]


def test_extract_team_option_filters_excluded_originals_and_infers_package() -> None:
    """Excluded team originals do not mark a single-agent group as team, while
    non-hosted teams with outer_harness + seats infer `launcher='package'`."""
    single_row = SimpleNamespace(
        configuration_id="sha256:" + "1" * 64,
        configuration=SimpleNamespace(
            harness="codex",
            model_name="gpt-6",
            model_provider="openai",
            agent_options={"seats": "Mixed"},
        ),
        original_configurations=[
            {"configuration_id": "sha256:" + "1" * 64, "harness": "codex"},
            {
                "configuration_id": "sha256:" + "2" * 64,
                "harness": "team-harness",
                "agent_options": {"seats": {"lead": {"cli": "claude-code"}}},
            },
        ],
    )
    assert extract_team_option(single_row, {"sha256:" + "1" * 64}) is None
    assert extract_team_option(single_row, {"sha256:" + "2" * 64}) is not None

    pkg_row = SimpleNamespace(
        configuration_id="sha256:" + "e" * 64,
        configuration=SimpleNamespace(
            harness="claude-code",
            model_name="sha256:" + "e" * 64,
            model_provider="team-harness",
            agent_options={
                "lineup_digest": "sha256:" + "e" * 64,
                "outer_harness": "claude-code",
                "seats": {"lead": {"cli": "claude-code", "model": "opus"}},
            },
        ),
        original_configurations=[],
    )
    opt = extract_team_option(pkg_row)
    assert opt is not None
    assert opt["launcher"] == "package"
    assert opt["outer_harness"] == "claude-code"


def test_select_seat_task_budget_caps_round_robin_across_configs() -> None:
    """Round-robin budget keeps every config represented within 256 board seats."""
    seat_rows = [
        {
            "config": f"c{c:02d}",
            "seat_name": f"s{s:02d}",
            "scored_trials": 100 - s,
            "seat_trials": 100 - s,
        }
        for c in range(32)
        for s in range(100)
    ]
    cfgs, names = select_seat_task_budget(seat_rows)
    assert len(cfgs) == q.MAX_BOARD_SEAT_TASK_SEATS == 256
    assert len(set(cfgs)) == 32
    assert cfgs[:32] == [f"c{c:02d}" for c in range(32)]
    assert names[:32] == ["s00"] * 32


def test_team_seat_tasks_unpacks_sql_collapsed_arrays_linearly() -> None:
    """`build_team_seat_tasks` unpacks SQL-collapsed per-seat arrays into sparse
    `task_indices` vectors and omits all-null measure arrays."""
    parts = build_team_seat_tasks(
        [
            {
                "config": "c1",
                "seat_name": "lead",
                "tasks": ["acme/t1", "acme/t2"],
                "n_arr": [1, 2],
                "cost_usd_arr": [None, Decimal("0.5")],
                "estimated_cost_usd_arr": [None, None],
                "input_tokens_arr": [None, Decimal("1000.4")],
                "output_tokens_arr": [None, Decimal("200.6")],
                "agent_seconds_arr": [None, Decimal("12.3456")],
                "ttft_p50_ms_arr": [None, Decimal("400.123")],
                "tool_calls_arr": [None, Decimal("5.0")],
                "assigned_rate_arr": [None, Decimal("1.0")],
            }
        ]
    )
    assert parts == [
        {
            "config": "c1",
            "tasks": ["acme/t1", "acme/t2"],
            "seats": {
                "lead": {
                    "task_indices": [0, 1],
                    "mean": {
                        "cost_usd": [None, 0.5],
                        "input_tokens": [None, 1000],
                        "output_tokens": [None, 201],
                        "agent_seconds": [None, 12.346],
                        "ttft_p50_ms": [None, 400.12],
                        "tool_calls": [None, 5.0],
                        "assigned_rate": [None, 1.0],
                    },
                    "n": [1, 2],
                }
            },
        }
    ]
    assert "estimated_cost_usd" not in parts[0]["seats"]["lead"]["mean"]

    # Task-specific rosters allocate O(rows) index slots, not O(T×S).
    sparse_rows = [
        {
            "config": "c1",
            "seat_name": f"t{t:02d}_seat{s}",
            "tasks": [f"acme/t{t:02d}"],
            "n_arr": [1],
            "cost_usd_arr": [Decimal("0.25")],
        }
        for t in range(50)
        for s in range(2)
    ]
    sparse_parts = build_team_seat_tasks(sparse_rows)
    assert len(sparse_parts[0]["tasks"]) == 50
    assert sum(len(s["task_indices"]) for s in sparse_parts[0]["seats"].values()) == 100


def test_team_parts_strip_forbidden_fields_private_paths_and_secrets() -> None:
    """Private fields, paths, tokens, secret keys, and unsafe seat names are stripped
    across `configurations[*].team`, `team_seats`, and `team_seat_tasks`."""
    secret_err = "secret-startup-traceback"
    secret_path = "agent/lead/trajectory.json"
    secret_digest = "sha256:" + "d" * 64
    sections = build_team_sections(
        configs_meta=[{"key": "c1"}],
        team_options={
            "c1": {
                "lineup_digest": "sha256:" + "a" * 64,
                "launcher": "hosted",
                "seats": {
                    "lead": {
                        "cli": "claude-code",
                        "model": "claude-opus-4-6",
                        "startup_error": secret_err,
                        "trajectory_path": secret_path,
                        "trace_digest": secret_digest,
                    },
                    "/home/user/secret-seat": {
                        "cli": "codex",
                        "model": "sk-secret1234567890",
                    },
                },
            }
        },
        seat_rows=[
            {
                "config": "c1",
                "seat_name": "lead",
                "role": "/home/user/proj",
                "labels": {
                    "rung": "HIGH",
                    "api_key": "123",
                    "path": "/Users/alice/repo",
                    "note": "sk-abcd12345678",
                },
                "planned_cli": "claude-code",
                "planned_model": "claude-opus-4-6",
                "observed_cli": "claude-code",
                "observed_model": "sk-secret1234567890",
                "startup_error": secret_err,
                "trajectory_path": secret_path,
                "trace_digest": secret_digest,
                "drifted": True,
                "seat_trials": 2,
                "scored_trials": 2,
                "completed": 2,
                "assigned_trials": 2,
                "effective_cost_usd_total": Decimal("1.0"),
            },
            {
                "config": "c1",
                "seat_name": "/home/user/secret-seat",
                "role": "worker",
                "labels": {"rung": "LOW"},
                "seat_trials": 1,
                "scored_trials": 1,
                "completed": 1,
                "assigned_trials": 1,
                "effective_cost_usd_total": Decimal("1.0"),
            },
        ],
        task_rows=[
            {
                "config": "c1",
                "seat_name": "lead",
                "tasks": ["acme/t1"],
                "n_arr": [2],
                "cost_usd_arr": [Decimal("0.5")],
            },
            {
                "config": "c1",
                "seat_name": "/home/user/secret-seat",
                "tasks": ["acme/t1"],
                "n_arr": [1],
                "cost_usd_arr": [Decimal("0.5")],
            },
        ],
    )
    meta = sections["team_meta"]["c1"]
    assert list(meta["seats"]) == ["lead"]
    assert meta["n_seats"] == 1
    assert meta["seats"]["lead"]["role"] is None
    assert meta["seats"]["lead"]["labels"] == {"rung": "HIGH"}
    assert "/home/" not in meta["lineup_label"]
    assert "sk-" not in meta["lineup_label"]
    assert [s["seat_name"] for s in sections["team_seats"]] == ["lead"]
    assert sections["team_seats"][0]["cost_share"] == 1.0
    assert list(sections["team_seat_tasks"][0]["seats"]) == ["lead"]
    seen = _strings(sections)
    assert not (FORBIDDEN_SEAT_FIELDS & seen)
    assert not ({secret_err, secret_path, secret_digest} & seen)
    assert workflow_modes([{"key": "c1"}, {"key": "c2"}], {"c1": meta}, False) == [
        "single",
        "team",
        "mixed",
    ]


def test_planned_roster_metadata_bounded_and_unknown_drift() -> None:
    """Planned `agent_options.seats` and `lineup_label` are capped per-config and
    board-wide, and SQL `drifted=None` stays None (not False or True)."""
    from types import SimpleNamespace

    from ge_api.services.analyze_queries import MAX_CONFIG_SEATS, TEAM_SEATS
    from ge_api.services.analyze_team import (
        MAX_BOARD_META_SEATS,
        MAX_LINEUP_LABEL_CHARS,
    )

    configs_meta = [{"key": f"cfg_{i:02d}"} for i in range(32)]
    team_options: dict[str, dict[str, Any]] = {}
    for i in range(32):
        raw_seats = {
            f"seat_{j:04d}": {
                "cli": "claude-code",
                "model": "anthropic/claude-opus-4-6",
                "reasoning": "high",
                "extra_blob": "x" * 2048,
            }
            for j in range(1024)
        }
        row = SimpleNamespace(
            configuration=SimpleNamespace(
                harness="team-harness",
                model_provider="team-harness",
                model_name=f"sha256:{i:064x}",
                agent_options={"launcher": "hosted", "seats": raw_seats},
            ),
            original_configurations=[],
        )
        opt = extract_team_option(row)
        assert opt is not None
        assert len(opt["seats"]) == MAX_CONFIG_SEATS
        assert all("extra_blob" not in s for s in opt["seats"].values())
        team_options[f"cfg_{i:02d}"] = opt

    meta = build_config_team_meta(configs_meta, team_options, [])
    assert len(meta) == 32
    total_seats = sum(len(entry["seats"]) for entry in meta.values())
    assert total_seats == MAX_BOARD_META_SEATS
    assert all(entry["n_seats"] == len(entry["seats"]) > 0 for entry in meta.values())
    assert all(
        len(entry["lineup_label"]) <= MAX_LINEUP_LABEL_CHARS for entry in meta.values()
    )
    assert len(json.dumps(meta)) < 300_000

    unknown_row: dict[str, Any] = {
        "config": "c1",
        "seat_name": "big",
        "role": "builder",
        "labels": {},
        "drifted": None,
        "seat_trials": 1,
        "scored_trials": 1,
        "completed": 1,
        "assigned_trials": 1,
    }
    assert format_team_seats([unknown_row])[0]["drifted"] is None
    unknown_meta = build_config_team_meta(
        [{"key": "c1"}], {"c1": {"seats": {"planned_only": {}}}}, [unknown_row]
    )
    assert unknown_meta["c1"]["seats"]["big"]["drifted"] is None
    assert unknown_meta["c1"]["seats"]["planned_only"]["drifted"] is False
    assert "WHERE tm.trial_id = ANY(ct.trial_ids)" in TEAM_SEATS
    assert "ORDER BY tm.trial_id, tm.seat_name" in TEAM_SEATS
    assert "WHEN bool_or(" in TEAM_SEATS and "THEN NULL" in TEAM_SEATS
