"""DB-free unit tests for Analyze team parts, SQL contracts, and pure rollups."""

from __future__ import annotations

import copy
import json
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
import sqlalchemy as sa
import sqlglot
from sqlglot import exp
from sqlglot.executor import execute

from ge_api.leaderboard_serialization import public_configuration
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
from ge_api.services.analyze_statistics import TrialValue
from ge_api.services.analyze_team import (
    FORBIDDEN_SEAT_FIELDS,
    _matched_substitutions,
    build_config_team_meta,
    build_team_roles,
    build_team_seat_tasks,
    build_team_sections,
    extract_team_option,
    format_team_seats,
    select_seat_task_budget,
    workflow_modes,
)
from ge_api.services.evaluation_config import team_lineup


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


def test_workflow_steps_move_only_the_team_digest_and_reassemble() -> None:
    """A step edit invalidates lazy team data even without a team roster."""
    document = _base_document()
    document["workflow_steps"] = [
        {"config": "c1", "step": "run", "trials": 2},
        {"config": "c2", "step": "plan", "trials": 1},
    ]
    parts = {p.part: p.content for p in split(document)}
    assert '["workflow_steps"]' in parts
    assert "workflow_steps" not in parts[BOARD_PART]
    assert assemble(parts.items()) == assemble(reversed(parts.items())) == document
    first = parts[BOARD_PART][FIRST_VIEW]
    document["workflow_steps"][0]["trials"] = 3
    updated = next(
        p.content[FIRST_VIEW] for p in split(document) if p.part == BOARD_PART
    )
    assert updated["team_later"] != first["team_later"]
    assert updated["later"] == first["later"]


def test_team_apart_preserves_view_parts_and_rolling_deploy_assembly() -> None:
    """Unkeyed TEAM_APART parts omit REST placeholders so pre-PR readers assemble
    full multi-config team sections while VIEW_PARTS and first_view.later stay fixed."""
    base_parts = {p.part: p for p in split(_base_document())}
    team_doc = _team_document()
    team_parts = {p.part: p for p in split(team_doc)}

    assert VIEW_PARTS == (BOARD_PART, '["tasks"]')
    assert TEAM_APART == (
        "team_seats",
        "team_seat_tasks",
        "team_roles",
        "workflow_steps",
    )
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


def test_role_changes_move_the_team_digest_but_keep_the_first_view_small() -> None:
    """Roles travel separately and a role-only change invalidates the team digest."""
    doc = _team_document()
    doc["team_roles"] = {
        "appearances": [
            {
                "role": "orchestrator",
                "labels": {"rung": "HIGH"},
                "cli": "codex",
                "model": "astra",
                "reasoning": "high",
                "lineups": 1,
                "seat_instances": 1,
                "seat_trials": 2,
            }
        ],
        "matched_substitutions": [],
    }
    parts = {p.part: p for p in split(doc)}
    assert '["team_roles"]' in parts
    assert "team_roles" not in parts[BOARD_PART].content
    assert parts['["team_roles"]'].content == doc["team_roles"]
    assert assemble((p.part, p.content) for p in parts.values()) == doc
    before = parts[BOARD_PART].content[FIRST_VIEW]
    changed = copy.deepcopy(doc)
    changed["team_roles"]["appearances"][0]["role"] = "reviewer"
    after = {p.part: p for p in split(changed)}[BOARD_PART].content[FIRST_VIEW]
    assert before["team_later"] != after["team_later"]
    assert before["later"] == after["later"]
    assert VIEW_PARTS == (BOARD_PART, '["tasks"]')


def test_team_sql_joins_root_trial_id_and_enforces_board_wide_budget() -> None:
    """Team SQL joins on root_trial_id, enforces strict am.cost_usd, reads precomputed
    scalar counts, uses canonical drift rules, and caps TEAM_SEAT_TASKS board-wide."""
    for sql in (q.TEAM_SEATS, q.TEAM_SEAT_TASKS, q.TEAM_ROLES, q.TEAM_SEAT_MAPS):
        assert "CAST(:configs AS text[])" in sql
        assert "CAST(:trials AS uuid[])" in sql
        assert "o.root_trial_id" in sql
        for forbidden in FORBIDDEN_SEAT_FIELDS:
            assert forbidden not in sql
    assert "DISTINCT ON (m.config, t.root_trial_id)" in q.TEAM_SEATS
    assert "am.trial_id = o.root_trial_id" in q.TEAM_SEAT_MAPS
    assert "tm.cost_usd" not in q.TEAM_SEATS
    assert "tm.cost_usd" not in q.TEAM_SEAT_TASKS
    assert "tm.cost_usd" not in q.TEAM_ROLES
    assert "avg(am.cost_usd)" in q.TEAM_ROLES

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

    for name in ("WORKFLOW_STEPS", "TEAM_STEP_SEATS"):
        assert hasattr(q, name)
        statement = getattr(q, name)
        assert q.WORKFLOW_STEP_REWARDS in statement
        assert set(sa.text(statement).compile().params) == {"configs", "trials"}
        assert statement.count("top_steps AS MATERIALIZED") == 1
        assert statement.count("LEFT JOIN top_steps ts") == 3
        assert statement.count("COALESCE(ts.phase, '') AS step") == 3
        ranking = 'PARTITION BY config ORDER BY count(*) DESC, phase COLLATE "C"'
        assert ranking in statement
        assert "WHERE rn <= 50" in statement
        assert "count(DISTINCT o.trial_id) AS metric_trials" in statement
        assert "avg(r.value) AS mean, count(DISTINCT r.trial_id) AS n" in statement
        assert "r.trial_id = o.trial_id" in statement
        assert "count(DISTINCT p.trial_id) AS phase_trials" in statement
        assert "FULL JOIN step_metrics USING (config, step, actor)" in statement
        assert "v.occurrences = 1" in statement and "v.dimensions ?" in statement
        for col in ("am.phase", "r.dimension"):
            assert f"pg_column_compression({col}) IS NULL" in statement
            assert f"pg_column_size({col}) <= 256" in statement
        for field in ("known_cost_trials", "unmeasured_call_trials"):
            before, sep, _ = " ".join(statement.split()).partition(f") AS {field}")
            assert sep
            assert before.rsplit("count(", 1)[-1].startswith("DISTINCT o.trial_id)")
        assert "LIMIT " not in statement.split("rewards AS MATERIALIZED", 1)[1]
        if name == "TEAM_STEP_SEATS":
            assert "LIMIT cb.max_scan" in statement
            assert "WHERE cum_rows <= 160000" in statement
            assert "r.rn <= 100" in statement
        else:
            assert "LIMIT " not in statement
        assert "jsonb_each_text" not in statement
        assert "jsonb_object_keys" not in statement
        assert not any(field in statement for field in FORBIDDEN_SEAT_FIELDS)


def test_step_seats_require_a_roster_entry_on_the_same_root() -> None:
    """A trace can name a seat that belongs to a different trial in the pool."""
    assert "trial_team_members" not in q.WORKFLOW_STEPS
    assert "(o.config, o.root_trial_id," in q.TEAM_STEP_SEATS
    assert "SELECT o.config, tm.trial_id, tm.seat_name" in q.TEAM_STEP_SEATS


def test_seats_and_roles_read_precomputed_counts_without_map_iteration() -> None:
    """Seats and roles read the three counts from the actor's metric values."""
    for query in (q.TEAM_SEATS, q.TEAM_ROLES):
        assert "jsonb_each_text" not in query
        assert "jsonb_object_keys" not in query
        assert "known_cost_trials" in query
        assert "WHERE o.outcome_class = 'scored' AND am.total_calls IS NULL" in query
        assert "unmeasured_call_trials" in query
        for key in ("commands_total", "skills_used", "mcp_servers_used"):
            assert f"am.document->'metrics'->'{key}'->>'value'" in query


def test_role_projection_bounds_every_identity_before_grouping() -> None:
    """Evaluate the emitted projection with storage metadata supplied as columns."""
    assert hasattr(q, "TEAM_ROLES")
    statement = sqlglot.parse_one(q.TEAM_ROLES, read="postgres")
    ctes = {cte.alias: cte.this for cte in statement.find_all(exp.CTE)}
    assert "raw_members" in ctes
    raw = ctes["raw_members"]
    keys = ("seat_name", "role", "cli", "model", "reasoning", "labels")
    fields = {e.alias_or_name: e for e in raw.expressions}
    projection = sqlglot.select(*(fields[k] for k in keys)).from_("tm")
    projection.set("where", raw.args.get("where"))
    # The executor lacks PostgreSQL's JSONB cast. Compare the empty map as JSON text.
    for cast_node in projection.find_all(exp.Cast):
        cast_node.replace(cast_node.this)
    for func in projection.find_all(exp.Anonymous):
        name = func.expressions[0].name
        func.replace(exp.column(f"{name}_{func.name}", table="tm"))

    columns = ["seat_name", "role", "labels"]
    for key in ("cli", "model", "reasoning"):
        columns.extend((f"planned_{key}", f"observed_{key}"))
    member: dict[str, Any] = {name: name for name in columns}
    for name in columns:
        member[f"{name}_pg_column_compression"] = None
        member[f"{name}_pg_column_size"] = 1024 if name == "labels" else 256
    expected = [
        "seat_name",
        "role",
        "planned_cli",
        "planned_model",
        "planned_reasoning",
        "labels",
    ]
    inputs, outputs = [member], [tuple(expected)]
    for name in columns:
        key = name.split("_", 1)[-1] if name != "seat_name" else name
        for suffix, value in (
            ("compression", "pglz"),
            ("size", 1025 if key == "labels" else 257),
        ):
            row = member | {f"{name}_pg_column_{suffix}": value}
            if name.startswith("observed_"):
                row[f"planned_{key}"] = None
            inputs.append(row)
            if name != "seat_name":
                result = expected.copy()
                fallback = f"observed_{key}" if name.startswith("planned_") else ""
                result[keys.index(key)] = "{}" if key == "labels" else fallback
                outputs.append(tuple(result))
    assert execute(projection, tables={"tm": inputs}).rows == outputs


def test_role_members_use_board_budgets_without_the_display_limit() -> None:
    """Budget candidate names and joined rows before ranking role identities."""
    sql = " ".join(q.TEAM_ROLES.split())
    before, members = sql.split("raw_members AS MATERIALIZED", 1)
    assert "LEAST(4000, 64000 / GREATEST(count(*)::integer, 1))" in before
    assert "ORDER BY tm.trial_id, tm.seat_name LIMIT cb.max_scan" in before
    assert 'sum(c.cfg_trials) OVER ( ORDER BY r.rn, r.config COLLATE "C"' in before
    assert "WHERE cum_rows <= 160000" in before
    assert "r.rn <= 100" not in before
    assert "r.rn <= 100" in q.TEAM_SEATS
    assert "JOIN top_seats ts ON ts.config = o.config" in members
    assert "tm.trial_id = o.root_trial_id AND tm.seat_name = ts.seat_name" in members


def test_role_drift_preserves_unknown_and_proven_mismatches() -> None:
    """Keep uncertain drift distinct from both a match and a proven mismatch."""
    rows = [
        {"role": "worker", "model": model, "drifted": drift, "seat_trials": 1}
        for model, drift in (("a", None), ("b", False), ("c", True))
    ]
    appearances = build_team_roles(rows)["appearances"]
    assert [r.get("drifted", "missing") for r in appearances] == [None, False, True]
    assert q._DRIFT_PROVEN in q.TEAM_ROLES
    assert q._DRIFT_UNKNOWN in q.TEAM_ROLES
    assert "ELSE false END AS drifted" in q.TEAM_ROLES


def test_roles_rank_complete_identities_and_count_run_metrics_once() -> None:
    """Count overlapping groups separately for coverage and once for run metrics."""
    assert hasattr(q, "TEAM_ROLES")
    sql = " ".join(q.TEAM_ROLES.split())
    assert sql.count("JOIN trial_team_members") == 1
    # With the two storage predicates directly in WHERE, PostgreSQL 18 estimated
    # 7 of 4,000 seats and rescanned the deduplicated roots for every seat.
    assert "WHERE CASE WHEN pg_column_compression(tm.seat_name)" in sql
    assert "THEN tm.seat_name END IS NOT NULL" in sql
    assert "DISTINCT ON (m.config, t.root_trial_id)" in sql
    assert "DISTINCT ON (o.root_trial_id)" in sql
    assert "count(DISTINCT config) AS lineups" in sql
    assert "count(DISTINCT (config, seat_name)) AS seat_instances" in sql
    assert "GROUP BY role, labels, cli, model, reasoning" in sql
    assert 'ORDER BY count(*) DESC, role COLLATE "C"' in sql
    assert 'labels::text COLLATE "C" LIMIT 200 )' in sql
    # Overlapping configurations may retain different seats under the join budget.
    assert "DISTINCT ON (root_trial_id, seat_name) * FROM raw_members" in sql
    assert "FROM o_dedup o JOIN run_members tm USING (root_trial_id)" in sql
    # Filtering after deduplication caused 4,000 grade rescans on PostgreSQL 18.
    members = sql.split("run_members AS (", 1)[1].split("role_metrics AS (", 1)[0]
    assert "JOIN top_groups tg USING (role, labels, cli, model, reasoning)" in members
    assert "ORDER BY root_trial_id, seat_name, config" in members
    assert (
        "am.trial_id = o.root_trial_id AND am.phase = '' AND am.actor = tm.seat_name"
        in sql
    )


def test_role_appearances_keep_public_metrics_and_remove_private_text() -> None:
    """Filter private identifiers and label entries without losing measured values."""
    row = {
        "role": "/home/worker/run",
        "labels": {"rung": "HIGH", "project": "/tmp/job", "prompt": "internal"},
        "cli": "codex",
        "model": "token=example",
        "reasoning": "high",
        "lineups": 2,
        "seat_instances": 3,
        "seat_trials": 4,
    }
    (item,) = build_team_roles([row])["appearances"]
    assert item["role"] is None
    assert item["model"] is None
    assert item["labels"] == {"rung": "HIGH"}
    assert (item["cli"], item["reasoning"]) == ("codex", "high")
    assert (item["lineups"], item["seat_instances"], item["seat_trials"]) == (2, 3, 4)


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
    role = {
        "role": "worker",
        "labels": {},
        "cli": "codex",
        "model": "astra",
        "reasoning": "high",
        "lineups": 2,
        "seat_instances": 2,
        "seat_trials": 2,
        "scored_trials": 2,
        "cost_priced_trials": 1,
        "estimated_cost_trials": 1,
        "known_cost_trials": 2,
        "unmeasured_call_trials": 2,
    }
    (appearance,) = build_team_roles([role])["appearances"]
    assert appearance["cost_coverage"] == 1.0
    role.update(priced_calls=4, total_calls=4, unmeasured_call_trials=1)
    (partial,) = build_team_roles([role])["appearances"]
    assert "cost_coverage" not in partial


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
        role_rows=[
            {
                "role": "/home/user/proj",
                "labels": {"rung": "HIGH", "api_key": "123"},
                "cli": "claude-code",
                "model": "claude-opus-4-6",
                "reasoning": "",
                "lineups": 1,
                "seat_instances": 1,
                "seat_trials": 2,
            }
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
    (role,) = sections["team_roles"]["appearances"]
    assert role["role"] is None
    assert role["labels"] == {"rung": "HIGH"}
    assert role["model"] == "claude-opus-4-6"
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


def test_seat_maps_apply_storage_guard_before_expanding_names() -> None:
    """Compressed and oversized actor documents cannot supply a map."""
    query = sqlglot.parse_one(q.TEAM_SEAT_MAPS, read="postgres")
    (document,) = (
        field
        for cte in query.find_all(exp.CTE)
        for field in cte.this.expressions
        if field.alias_or_name == "document"
    )
    projection = sqlglot.select(document).from_("am")
    for func in projection.find_all(exp.Anonymous):
        func.replace(exp.column(func.name, table="am"))
    rows = [
        {"document": "inline", "pg_column_size": 2048, "pg_column_compression": None},
        {"document": "large", "pg_column_size": 2049, "pg_column_compression": None},
        {"document": "packed", "pg_column_size": 120, "pg_column_compression": "pglz"},
    ]
    assert execute(projection, tables={"am": rows}).rows == [
        ("inline",),
        (None,),
        (None,),
    ]


def test_seat_maps_use_displayed_seats_before_name_expansion() -> None:
    """Join the sampled display seats on both configuration and seat name."""
    sql = " ".join(q.TEAM_SEAT_MAPS.split())
    assert "LIMIT cb.max_scan" in sql
    assert "WHERE r.rn <= 100" in sql
    assert "WHERE cum_rows <= 160000" in sql
    assert "JOIN top_seats ts ON ts.config = o.config" in sql
    assert "tm.trial_id = o.root_trial_id AND tm.seat_name = ts.seat_name" in sql


def test_seat_maps_keep_private_names_in_overflow() -> None:
    """A private path contributes counts without exposing the path on a board."""
    key = {"config": "a", "seat_name": "worker", "kind": "server"}
    maps: list[dict[str, Any]] = [
        {**key, "name": None, "calls": 4, "names": 2},
        {**key, "name": "/private/data/helper", "calls": 2, "names": 1},
        {**key, "name": "docs", "calls": 3, "names": 1},
    ]
    (seat,) = format_team_seats([key], maps)
    assert seat["mcp_servers"] == {"docs": 3}
    assert seat["mcp_servers_other"] == {"other_calls": 6, "other_count": 3}


@pytest.mark.parametrize("sparse", [False, True])
def test_substitutions_bound_candidates_and_matches_across_groups(sparse: bool) -> None:
    """Cap the dense result across groups and stop sparse boards at the same keys."""
    options = {}
    rows = []
    values = []
    for i in reversed(range(201)):
        key, trial = f"c{i:08x}", str(UUID(int=i + 1))
        lineup = team_lineup({"worker": {"cli": "codex", "model": str(i)}})
        assert lineup is not None
        seats, digest = lineup
        record = {
            "model_provider": "team-harness",
            "model_name": digest,
            "harness": "team-harness",
            "harness_version": str(i // 20 if not sparse and i < 40 else min(i, 199)),
            "reasoning_effort": "high",
            "agent_options": {"seats": seats, "lineup_digest": digest},
        }
        public = public_configuration(record, [], levels=())
        options[key] = {
            "configuration": public.model_dump(mode="json", exclude={"digest"})
        }
        rows.append(
            {
                "config": key,
                "evaluation_config": record,
                "task_versions": [["org/t", 1]],
                "trial_versions": {trial: 1},
            }
        )
        values.append(TrialValue(key, "org/t", "reward", 0.5, trial))

    matches = _matched_substitutions(options, rows, values)
    if sparse:
        # The only compatible pair includes the 201st configuration.
        assert not matches
        return
    assert len(matches) == 200
    assert (matches[0]["config_a"], matches[0]["config_b"]) == (
        "c00000000",
        "c00000001",
    )
    assert (matches[-1]["config_a"], matches[-1]["config_b"]) == (
        "c00000014",
        "c0000001e",
    )


def test_step_names_and_seats_use_public_team_text() -> None:
    """Match a trimmed seat to its roster and omit unsafe names from both step lists."""
    row = {"config": "c1", "step": " plan ", "trials": 1, "metric_trials": 1}
    sections = build_team_sections(
        configs_meta=[{"key": "c1"}],
        team_options={},
        seat_rows=[{"config": "c1", "seat_name": " lead ", "seat_trials": 1}],
        task_rows=[],
        role_rows=[],
        step_rows=[
            row | {"seat_name": None},
            row | {"seat_name": " lead "},
            row | {"seat_name": None, "step": "token=private"},
            row | {"seat_name": "lead", "step": "/workspace/private"},
            row | {"seat_name": "password=private", "step": "run"},
        ],
        has_steps=True,
    )
    assert [r["step"] for r in sections["workflow_steps"]] == ["plan"]
    (lead,) = sections["team_seats"]
    assert lead["seat_name"] == "lead"
    assert [r["step"] for r in lead["steps"]] == ["plan"]


def test_team_sql_joins_counted_seat_grades_and_never_exposes_report_detail() -> None:
    """Seat, role, and seat-task SQL join seat grades strictly on counted trial_id."""
    for sql in (q.TEAM_SEATS, q.TEAM_ROLES, q.TEAM_SEAT_TASKS):
        assert "LEFT JOIN trial_seat_grade_reports sgr" in sql
        assert "sgr.grade_trial_id = o.trial_id" in sql
        assert "sgr.grade_trial_id = o.root_trial_id" not in sql
        assert "LEFT JOIN trial_seat_grades sg" in sql
        assert "sg.grade_trial_id = sgr.grade_trial_id" in sql
        assert "sg.seat_name = tm.seat_name" in sql
        assert "sgr.status = 'ok'" in sql
        assert "sgr.detail" not in sql
        assert "tm.activity_state" in sql
        assert "seat_scored_count" in sql
        assert "seat_used_ungraded_count" in sql
        assert "seat_not_used_count" in sql
        assert "seat_unknown_count" in sql
        assert "seat_conflict_count" in sql
    # Workflow steps never invent step-level seat scores.
    for sql in (q.WORKFLOW_STEPS, q.TEAM_STEP_SEATS):
        assert "trial_seat_grades" not in sql
        assert "seat_score_mean" not in sql


def test_team_rollups_propagate_seat_scores_and_preserve_zero_and_coverage() -> None:
    """Seats, roles, and seat-task payloads carry individual scores and coverage."""
    row = {
        "config": "c1",
        "seat_name": "dev",
        "role": "builder",
        "cli": "codex",
        "model": "gpt-test",
        "reasoning": "high",
        "lineups": 1,
        "seat_instances": 1,
        "seat_trials": 5,
        "scored_trials": 5,
        "team_reward_mean": Decimal("0.8"),
        "seat_score_mean": Decimal("0.0"),
        "seat_scored_count": 1,
        "seat_used_ungraded_count": 1,
        "seat_not_used_count": 1,
        "seat_unknown_count": 1,
        "seat_conflict_count": 1,
    }
    (seat,) = format_team_seats([row])
    (appearance,) = build_team_roles([row])["appearances"]
    for item in (seat, appearance):
        assert item["team_reward_mean"] == 0.8
        assert item["seat_score_mean"] == 0.0
        assert item["seat_scored_count"] == 1
        assert item["seat_used_ungraded_count"] == 1
        assert item["seat_not_used_count"] == 1
        assert item["seat_unknown_count"] == 1
        assert item["seat_conflict_count"] == 1

    parts = build_team_seat_tasks(
        [
            {
                "config": "c1",
                "seat_name": "dev",
                "tasks": ["acme/t1", "acme/t2", "acme/t3"],
                "n_arr": [1, 2, 1],
                "seat_score_arr": [Decimal("0.0"), None, None],
                "seat_scored_count_arr": [1, 0, 0],
                "seat_used_ungraded_count_arr": [0, 0, 1],
                "seat_not_used_count_arr": [0, 2, 0],
                "seat_unknown_count_arr": [0, 0, 0],
                "seat_conflict_count_arr": [0, 0, 0],
            }
        ]
    )
    seat_tasks = parts[0]["seats"]["dev"]
    assert seat_tasks["mean"] == {"seat_score": [0.0, None, None]}
    assert seat_tasks["seat_score"] == {
        "scored": [1, 0, 0],
        "used_ungraded": [0, 0, 1],
        "not_used": [0, 2, 0],
        "unknown": [0, 0, 0],
        "conflict": [0, 0, 0],
    }


def test_sql_seat_score_predicates_match_python_resolution_including_nulls() -> None:
    """Evaluate the SQL predicates via sqlglot and confirm 1:1 parity with Python."""
    from ge_api.services.seat_grade_resolution import (
        aggregate_seat_grades,
        resolve_seat_grade,
    )

    predicates = [
        ("scored", q._SG_SCORED),
        ("used_ungraded", q._SG_USED_UNGRADED),
        ("not_used", q._SG_NOT_USED),
        ("unknown", q._SG_UNKNOWN),
        ("conflict", q._SG_CONFLICT),
    ]
    cases: list[dict[str, Any]] = [
        {
            "activity_state": "used",
            "status": "ok",
            "score": 0.0,
            "grader_not_used": False,
        },
        {
            "activity_state": "used",
            "status": "ok",
            "score": 0.8,
            "grader_not_used": False,
        },
        {
            "activity_state": "used",
            "status": "ok",
            "score": None,
            "grader_not_used": True,
        },
        {
            "activity_state": "used",
            "status": "ok",
            "score": None,
            "grader_not_used": None,
        },
        {
            "activity_state": "used",
            "status": None,
            "score": None,
            "grader_not_used": None,
        },
        {
            "activity_state": "used",
            "status": "malformed",
            "score": None,
            "grader_not_used": None,
        },
        {
            "activity_state": "used",
            "status": "unavailable",
            "score": None,
            "grader_not_used": None,
        },
        {
            "activity_state": "not_used",
            "status": "ok",
            "score": 0.0,
            "grader_not_used": False,
        },
        {
            "activity_state": "not_used",
            "status": "ok",
            "score": None,
            "grader_not_used": True,
        },
        {
            "activity_state": "not_used",
            "status": None,
            "score": None,
            "grader_not_used": None,
        },
        {
            "activity_state": "unknown",
            "status": "ok",
            "score": 0.9,
            "grader_not_used": False,
        },
        {
            "activity_state": None,
            "status": "ok",
            "score": 0.9,
            "grader_not_used": False,
        },
        {
            "activity_state": None,
            "status": None,
            "score": None,
            "grader_not_used": None,
        },
    ]
    # Replace postgres float8 infinity bounds with finite Python floats for sqlglot.
    exprs = [
        sqlglot.parse_one(
            expr.replace("'-Infinity'::float8", "-1e308").replace(
                "'Infinity'::float8", "1e308"
            ),
            read="postgres",
        ).as_(name)
        for name, expr in predicates
    ]
    query = (
        sqlglot.select(*exprs)
        .from_("tm")
        .join("sgr", on="tm.row_id = sgr.row_id")
        .join("sg", on="tm.row_id = sg.row_id")
    )
    tm_rows = [
        {"row_id": i, "activity_state": c["activity_state"]}
        for i, c in enumerate(cases)
    ]
    sgr_rows = [{"row_id": i, "status": c["status"]} for i, c in enumerate(cases)]
    sg_rows = [
        {
            "row_id": i,
            "score": c["score"],
            "grader_not_used": c["grader_not_used"],
        }
        for i, c in enumerate(cases)
    ]
    result = execute(query, tables={"tm": tm_rows, "sgr": sgr_rows, "sg": sg_rows})
    sql_counts = {name: 0 for name, _ in predicates}
    sql_scores: list[float] = []
    for case, row in zip(cases, result.rows, strict=True):
        flags = dict(zip([name for name, _ in predicates], row, strict=True))
        # Every case lands in strictly one bucket (never NULL, never double-counted).
        assert sum(1 for v in flags.values() if v is True) == 1
        assert all(isinstance(v, bool) for v in flags.values())
        for name, active in flags.items():
            if active:
                sql_counts[name] += 1
        if flags["scored"]:
            sql_scores.append(float(case["score"]))

    py_agg = aggregate_seat_grades(
        resolve_seat_grade(
            activity_state=c["activity_state"],
            report_status=c["status"],
            score=c["score"],
            grader_not_used=bool(c["grader_not_used"]),
        )
        for c in cases
    )
    assert sql_counts == {
        "scored": py_agg.seat_scored_count,
        "used_ungraded": py_agg.seat_used_ungraded_count,
        "not_used": py_agg.seat_not_used_count,
        "unknown": py_agg.seat_unknown_count,
        "conflict": py_agg.seat_conflict_count,
    }
    assert sum(sql_scores) / len(sql_scores) == pytest.approx(
        py_agg.seat_score_mean or 0.0
    )


def test_hidden_task_aliasing_preserves_seat_scores_and_redacts_task_keys() -> None:
    """`_alias_edits` aliases hidden task keys in `team_seat_tasks` and keeps scores."""
    from ge_api.services.analyze_stats import _alias_edits

    edit, _ = _alias_edits({"secret/hidden-task": "hidden task 1"}, {}, None)
    seat_tasks_text = json.dumps(
        [
            {
                "config": "c1",
                "tasks": ["public/t1", "secret/hidden-task"],
                "seats": {
                    "dev": {
                        "task_indices": [0, 1],
                        "mean": {"seat_score": [0.0, 0.75]},
                        "n": [1, 2],
                        "seat_score": {
                            "scored": [1, 2],
                            "used_ungraded": [0, 0],
                            "not_used": [0, 0],
                            "unknown": [0, 0],
                            "conflict": [0, 0],
                        },
                    }
                },
            }
        ]
    )
    aliased = edit(["team_seat_tasks"], seat_tasks_text)
    assert aliased is not None
    assert "secret/hidden-task" not in aliased
    decoded = json.loads(aliased)
    assert decoded[0]["tasks"] == ["public/t1", "hidden task 1"]
    assert decoded[0]["seats"]["dev"]["mean"]["seat_score"] == [0.0, 0.75]
    assert decoded[0]["seats"]["dev"]["seat_score"]["scored"] == [1, 2]
