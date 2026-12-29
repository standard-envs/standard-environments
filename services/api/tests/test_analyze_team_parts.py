"""DB-free unit tests for Analyze team roster, seat, and seat-task board parts."""

from __future__ import annotations

import copy
import json
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from ge_api.services import analyze_queries as q
from ge_api.services import analyze_stats
from ge_api.services.analyze_parts import (
    BOARD_PART,
    FIRST_VIEW,
    TEAM_SPLIT,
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
    workflow_modes,
)
from ge_api.services.leaderboard_facets import build_team_label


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
    """Board document enriched with team lazy sections."""
    doc = copy.deepcopy(_base_document())
    doc["workflow_modes"] = ["team", "multi_step"]
    doc["team_seats"] = [
        {"config": "c1", "seat_name": "lead", "role": "orchestrator", "seat_trials": 2}
    ]
    doc["team_seat_tasks"] = [
        {
            "config": "c1",
            "tasks": ["acme/t1"],
            "seats": {
                "lead": {"task_indices": [0], "mean": {"cost_usd": [0.4]}, "n": [2]}
            },
        }
    ]
    return doc


def _strings(value: Any) -> set[str]:
    """Collect every key and string value recursively from a JSON structure."""
    if isinstance(value, dict):
        return set(value) | {s for v in value.values() for s in _strings(v)}
    if isinstance(value, list):
        return {s for v in value for s in _strings(v)}
    return {value} if isinstance(value, str) else set()


def test_team_board_preserves_view_parts_and_first_view_later_digest() -> None:
    """VIEW_PARTS, v1: parts_digest, and first_view.later stay unchanged while
    first_view.team_later hashes all team and step lazy parts."""
    base_parts = {p.part: p for p in split(_base_document())}
    team_doc = _team_document()
    team_parts = {p.part: p for p in split(team_doc)}

    assert VIEW_PARTS == (BOARD_PART, '["tasks"]')
    assert set(TEAM_SPLIT) == {"team_seats", "team_seat_tasks"}
    assert "team_later" not in base_parts[BOARD_PART].content[FIRST_VIEW]
    assert "team_later" in team_parts[BOARD_PART].content[FIRST_VIEW]

    # Rolling-deploy contract: first_view.later is identical to the non-team board.
    assert (
        team_parts[BOARD_PART].content[FIRST_VIEW]["later"]
        == base_parts[BOARD_PART].content[FIRST_VIEW]["later"]
    )

    expected_lazy_names = {
        json.dumps(["team_seats", "c1"]),
        json.dumps(["team_seat_tasks", "c1"]),
    }
    assert expected_lazy_names <= set(team_parts)
    expected_team_later = Part(
        "", {name: team_parts[name].digest for name in expected_lazy_names}
    ).digest
    assert (
        team_parts[BOARD_PART].content[FIRST_VIEW]["team_later"] == expected_team_later
    )

    # Moving a team part updates team_later and ["board"] without moving later.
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

    # v1: parts_digest covers only VIEW_PARTS (never team_roles or team_seats).
    board_rows = [(p.part, p.digest) for p in team_parts.values()]
    v1 = format_parts_digest(board_rows, whole=False)
    assert v1 is not None
    assert 'b:["board"]=' in v1
    assert 'b:["tasks"]=' in v1
    assert "team_roles" not in v1
    assert "team_seats" not in v1

    assembled = assemble([(p.part, p.content) for p in team_parts.values()])
    assert assembled["team_seats"] == team_doc["team_seats"]
    assert assembled["team_seat_tasks"] == team_doc["team_seat_tasks"]


def test_team_seats_query_joins_root_trial_id_for_replace_regrades() -> None:
    """Team/actor SQL joins run facts on root_trial_id (ADR-0067), uses 2-array binds,
    strict am.cost_usd only, and omits private columns."""
    for sql in (q.TEAM_SEATS, q.TEAM_SEAT_TASKS):
        assert "CAST(:configs AS text[])" in sql
        assert "CAST(:trials AS uuid[])" in sql
        assert "o.root_trial_id" in sql
        for forbidden in FORBIDDEN_SEAT_FIELDS:
            assert forbidden not in sql
    assert "JOIN trial_team_members tm ON tm.trial_id = o.root_trial_id" in q.TEAM_SEATS
    assert "am.trial_id = o.root_trial_id" in q.TEAM_SEATS
    assert "DISTINCT ON (m.config, t.root_trial_id)" in q.TEAM_SEATS
    assert "tm.cost_usd" not in q.TEAM_SEATS
    assert "tm.cost_usd" not in q.TEAM_SEAT_TASKS
    assert "avg(am.cost_usd)" in q.TEAM_SEATS
    assert "avg(am.cost_usd)" in q.TEAM_SEAT_TASKS
    assert not hasattr(q, "TEAM_ROLES")
    assert not hasattr(q, "TEAM_SEAT_MAPS")
    assert not hasattr(q, "WORKFLOW_STEPS")
    assert not hasattr(q, "WORKFLOW_STEP_REWARDS")
    assert not hasattr(q, "TEAM_STEP_SEATS")


def test_measured_cost_uses_strict_am_cost_usd_never_tm_cost_usd() -> None:
    """When am is absent or unavailable, `format_team_seats` omits measured cost and
    NULL `sum()`-derived totals while keeping estimated cost and `count()` fields."""
    seat_without_am = {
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
        "effective_cost_usd_mean": Decimal("0.75"),
        "effective_cost_usd_total": Decimal("1.5"),
    }
    seats = format_team_seats([seat_without_am])
    assert len(seats) == 1
    assert "cost_usd_mean" not in seats[0]
    assert "tool_errors_total" not in seats[0]
    assert "priced_calls" not in seats[0]
    assert "total_calls" not in seats[0]
    assert seats[0]["cost_priced_trials"] == 0
    assert seats[0]["estimated_cost_usd_mean"] == 0.75


def test_team_seats_bounds_label_size_before_grouping() -> None:
    """TEAM_SEATS rejects TOAST-compressed and >1 KiB label maps before grouping and
    suppresses unanimity when any pooled trial carries an oversized label map."""
    assert q.MAX_ROLE_LABEL_BYTES == 1024
    assert "pg_column_compression(tm.labels) IS NULL" in q.TEAM_SEATS
    assert f"pg_column_size(tm.labels) <= {q.MAX_ROLE_LABEL_BYTES}" in q.TEAM_SEATS
    assert "seat_labels AS (" not in q.TEAM_SEATS
    assert "bool_and(tm.labels IS NULL OR (" in q.TEAM_SEATS
    assert "count(DISTINCT CASE WHEN pg_column_compression(tm.labels) IS NULL" in (
        q.TEAM_SEATS
    )


def test_team_seats_reads_precomputed_scalar_map_counts_without_jsonb_iteration() -> (
    None
):
    """TEAM_SEATS reads precomputed O(1) scalar counts from `am.document->'metrics'`
    instead of expanding JSONB maps with `jsonb_each_text` or `jsonb_object_keys`."""
    assert "jsonb_each_text" not in q.TEAM_SEATS
    assert "jsonb_object_keys" not in q.TEAM_SEATS
    for key in ("commands_total", "skills_used", "mcp_servers_used"):
        assert f"am.document->'metrics'->'{key}'->>'value'" in q.TEAM_SEATS


def test_team_seats_omits_varying_singular_identity_instead_of_min() -> None:
    """TEAM_SEATS requires all non-null trial values to be bounded and agree before
    emitting singular identity columns, and flags bounded-vs-oversized drift."""
    for col in (
        "role",
        "planned_cli",
        "planned_model",
        "planned_reasoning",
        "observed_cli",
        "observed_model",
        "observed_version",
        "observed_reasoning",
    ):
        bounded = (
            f"CASE WHEN pg_column_compression(tm.{col}) IS NULL "
            f"AND pg_column_size(tm.{col}) <= {q.MAX_TEAM_TEXT_BYTES} "
            f"THEN tm.{col} END"
        )
        ok = (
            f"bool_and(tm.{col} IS NULL OR "
            f"(pg_column_compression(tm.{col}) IS NULL "
            f"AND pg_column_size(tm.{col}) <= {q.MAX_TEAM_TEXT_BYTES}))"
        )
        assert (
            f"CASE WHEN {ok} AND count(DISTINCT {bounded}) = 1 "
            f"THEN min({bounded}) END AS {col}" in q.TEAM_SEATS
        )
    assert "IS NULL) <> (" in q.TEAM_SEATS
    seats = format_team_seats(
        [
            {
                "config": "c1",
                "seat_name": "lead",
                "role": "orchestrator",
                "labels": {},
                "planned_cli": "claude-code",
                "planned_model": "opus",
                "planned_reasoning": "high",
                "observed_cli": "claude-code",
                "observed_model": None,
                "observed_version": None,
                "observed_reasoning": None,
                "drifted": True,
                "seat_trials": 2,
                "scored_trials": 2,
                "completed": 2,
                "assigned_trials": 2,
            }
        ]
    )
    assert seats[0]["drifted"] is True
    assert seats[0]["planned_model"] == "opus"
    assert "observed_model" not in seats[0]
    assert "observed_reasoning" not in seats[0]
    meta = build_config_team_meta(
        [{"key": "c1"}],
        {"c1": {"launcher": "hosted", "seats": {}}},
        [
            {
                "config": "c1",
                "seat_name": "lead",
                "role": "orchestrator",
                "labels": {},
                "planned_cli": "claude-code",
                "planned_model": "opus",
                "observed_version": None,
                "drifted": True,
            }
        ],
    )
    assert "harness_version" not in meta["c1"]["seats"]["lead"]
    assert meta["c1"]["seats"]["lead"]["drifted"] is True


def test_extract_team_option_infers_package_launcher_for_non_hosted_teams() -> None:
    """Non-hosted teams with outer_harness + seats and no launcher key infer package."""
    row = _leaderboard_row(
        config_id="sha256:" + "e" * 64,
        harness="claude-code",
        model_name="sha256:" + "e" * 64,
        provider="team-harness",
        trial_id=uuid4(),
        agent_options={
            "lineup_digest": "sha256:" + "e" * 64,
            "outer_harness": "claude-code",
            "seats": {"lead": {"cli": "claude-code", "model": "opus"}},
        },
    )
    opt = extract_team_option(row)
    assert opt is not None
    assert opt["launcher"] == "package"
    assert opt["outer_harness"] == "claude-code"


def test_team_seats_requires_unanimous_bounded_labels_not_array_agg() -> None:
    """TEAM_SEATS emits labels only when pooled trials agree (bounded, no array_agg)."""
    assert "array_agg(tm.labels" not in q.TEAM_SEATS
    assert "DISTINCT ON (o.config, tm.seat_name)" not in q.TEAM_SEATS
    assert "bool_and(tm.labels IS NULL OR (" in q.TEAM_SEATS
    assert "AND count(DISTINCT CASE WHEN" in q.TEAM_SEATS
    assert "END AS labels" in q.TEAM_SEATS


def test_team_seats_and_seat_tasks_share_per_config_seat_cap() -> None:
    """TEAM_SEATS and TEAM_SEAT_TASKS share MAX_CONFIG_SEATS=100 top_seats CTE
    and bound all trial_team_members text columns to <=256 B uncompressed."""
    assert q.MAX_CONFIG_SEATS == 100
    assert q.MAX_TEAM_TEXT_BYTES == 256
    assert not hasattr(q, "TEAM_ROLES")
    for sql in (q.TEAM_SEATS, q.TEAM_SEAT_TASKS):
        assert "top_seats AS MATERIALIZED" in sql
        assert f"rn <= {q.MAX_CONFIG_SEATS}" in sql
        assert "JOIN top_seats ts" in sql
        assert "pg_column_compression(tm.seat_name) IS NULL" in sql
        assert f"pg_column_size(tm.seat_name) <= {q.MAX_TEAM_TEXT_BYTES}" in sql
    for col in (
        "role",
        "planned_cli",
        "planned_model",
        "planned_reasoning",
        "observed_cli",
        "observed_model",
        "observed_version",
        "observed_reasoning",
    ):
        assert f"pg_column_compression(tm.{col}) IS NULL" in q.TEAM_SEATS
        assert f"pg_column_size(tm.{col}) <= {q.MAX_TEAM_TEXT_BYTES}" in q.TEAM_SEATS


def test_team_parts_never_expose_startup_error_or_paths() -> None:
    """Private fields (`startup_error`, `trajectory_path`, `trace_digest`) never appear
    in config metadata, `team_seats`, or `team_seat_tasks`."""
    secret_err = "secret-startup-traceback"
    secret_path = "agent/lead/trajectory.json"
    secret_digest = "sha256:" + "d" * 64
    seat_row = {
        "config": "c1",
        "seat_name": "lead",
        "role": "orchestrator",
        "labels": {"rung": "HIGH"},
        "planned_cli": "claude-code",
        "planned_model": "opus",
        "planned_reasoning": "high",
        "observed_cli": "claude-code",
        "observed_model": "opus",
        "observed_reasoning": "high",
        "drifted": False,
        "startup_error": secret_err,
        "trajectory_path": secret_path,
        "trace_digest": secret_digest,
        "seat_trials": 1,
        "scored_trials": 1,
        "completed": 1,
        "assigned_trials": 1,
    }
    team_meta = build_config_team_meta(
        [{"key": "c1"}],
        {
            "c1": {
                "lineup_digest": "sha256:" + "1" * 64,
                "launcher": "hosted",
                "seats": {
                    "lead": {
                        "cli": "claude-code",
                        "model": "opus",
                        "startup_error": secret_err,
                        "trajectory_path": secret_path,
                        "trace_digest": secret_digest,
                    }
                },
            }
        },
        [seat_row],
    )
    seats = format_team_seats([seat_row])
    seat_tasks = build_team_seat_tasks(
        [{"config": "c1", "task": "a/t1", "seat_name": "lead", "n": 1, "cost_usd": 0.5}]
    )
    bundle = {
        "team": team_meta,
        "team_seats": seats,
        "team_seat_tasks": seat_tasks,
    }
    seen = _strings(bundle)
    assert not (FORBIDDEN_SEAT_FIELDS & seen)
    assert not ({secret_err, secret_path, secret_digest} & seen)


def test_team_seat_tasks_compact_columnar_and_null_handling() -> None:
    """Columnar seat tasks omit all-null arrays and align counts/values by task."""
    parts = build_team_seat_tasks(
        [
            {
                "config": "c1",
                "task": "acme/t2",
                "seat_name": "lead",
                "n": 2,
                "cost_usd": Decimal("0.5"),
                "estimated_cost_usd": None,
                "input_tokens": Decimal("1000.4"),
                "output_tokens": Decimal("200.6"),
                "agent_seconds": Decimal("12.3456"),
                "ttft_p50_ms": Decimal("400.123"),
                "tool_calls": Decimal("5.0"),
                "assigned_rate": Decimal("1.0"),
            },
            {
                "config": "c1",
                "task": "acme/t1",
                "seat_name": "lead",
                "n": 1,
                "cost_usd": None,
                "estimated_cost_usd": None,
                "input_tokens": None,
                "output_tokens": None,
                "agent_seconds": None,
                "ttft_p50_ms": None,
                "tool_calls": None,
                "assigned_rate": None,
            },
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


def test_team_seat_tasks_sparse_layout_stays_linear_for_task_specific_rosters() -> None:
    """Task-specific rosters allocate O(rows) slots via `task_indices`, not O(T×S)."""
    rows = [
        {
            "config": "c1",
            "task": f"acme/t{t:02d}",
            "seat_name": f"t{t:02d}_seat{s}",
            "n": 1,
            "cost_usd": Decimal("0.25"),
        }
        for t in range(50)
        for s in range(2)
    ]
    parts = build_team_seat_tasks(rows)
    assert len(parts) == 1
    part = parts[0]
    assert len(part["tasks"]) == 50
    assert len(part["seats"]) == 100
    total_index_slots = 0
    for t in range(50):
        for s in range(2):
            seat = part["seats"][f"t{t:02d}_seat{s}"]
            assert seat["task_indices"] == [t]
            assert seat["n"] == [1]
            assert seat["mean"] == {"cost_usd": [0.25]}
            assert part["tasks"][seat["task_indices"][0]] == f"acme/t{t:02d}"
            total_index_slots += len(seat["task_indices"])
    assert total_index_slots == len(rows)


def _leaderboard_row(
    *,
    config_id: str,
    harness: str,
    model_name: str,
    provider: str,
    trial_id: UUID,
    agent_options: dict[str, Any] | None = None,
    original_configurations: list[dict[str, Any]] | None = None,
    model_group_id: UUID | None = None,
) -> Any:
    """Build a minimal complete BenchmarkLeaderboardRow stub for `_document` tests."""
    cfg = SimpleNamespace(
        model_name=model_name,
        model_provider=provider,
        harness=harness,
        harness_version="1.0",
        reasoning_effort="high",
        effective_reasoning_effort="high",
        agent_options=agent_options or {},
    )
    evidence = SimpleNamespace(
        included=True,
        configuration_id=config_id,
        task_id=uuid4(),
        task_version=1,
        trial_id=trial_id,
        group_id=uuid4(),
        job_id=uuid4(),
    )
    return SimpleNamespace(
        completed_rounds=1,
        configuration_id=config_id,
        configuration=cfg,
        included_effort_label="high",
        original_configurations=original_configurations or [],
        rank=1,
        covered_tasks=1,
        task_count=1,
        evidence=[evidence],
        model_group_id=model_group_id,
        model_group_name="Pooled Teams" if model_group_id else None,
    )


class _Result:
    """Minimal SQLAlchemy result wrapper for DB-free `_document` unit tests."""

    def __init__(self, rows: list[Any]) -> None:
        """Store rows to iterate over."""
        self._rows = rows

    def __iter__(self) -> Any:
        """Iterate rows."""
        return iter(self._rows)


class _RecordingSession:
    """Stub AsyncSession recording every SQL statement executed by `_document`."""

    def __init__(self, responses: dict[str, list[Any]]) -> None:
        """Map query identity tokens to stub result rows."""
        self.responses = responses
        self.sqls: list[str] = []

    async def execute(self, statement: Any, _params: Any = None) -> _Result:
        """Record SQL text and return matching canned rows."""
        sql = str(statement)
        self.sqls.append(sql)
        for marker, rows in self.responses.items():
            if marker in sql:
                return _Result(rows)
        return _Result([])


def _row_ns(mapping: dict[str, Any]) -> Any:
    """Create a stub SQLAlchemy Row with `._mapping` and attribute access."""
    return SimpleNamespace(_mapping=mapping, **mapping)


async def _stub_add_attempts(_s: Any, _src: Any, chosen: dict[str, Any]) -> None:
    """Populate `replaced`/`relaunched` lists on `chosen['meta']` without DB reads."""
    for meta in chosen["meta"]:
        meta["replaced"] = []
        meta["relaunched"] = []


@pytest.mark.asyncio
async def test_non_team_board_issues_zero_team_queries_and_omits_team_later(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Single-agent single-step boards run zero team/step SQL queries and emit no
    team sections or `first_view.team_later`."""

    async def _noop(*_: Any, **__: Any) -> Any:
        """No-op async helper."""
        return None

    monkeypatch.setattr(analyze_stats, "_add_attempts", _stub_add_attempts)
    monkeypatch.setattr(analyze_stats, "read_cells", _noop)
    monkeypatch.setattr(
        analyze_stats, "labels_query", lambda *_a, **_kw: sa.text("-- labels")
    )

    trial_id = uuid4()
    item = _leaderboard_row(
        config_id="sha256:" + "a" * 64,
        harness="claude-code",
        model_name="claude-opus-5-6",
        provider="anthropic",
        trial_id=trial_id,
    )
    session = _RecordingSession(
        {
            "array_agg(DISTINCT": [("acme/t1", ["judge/quality"])],
            "bool_or(COALESCE(t.runtime_has_explicit_steps": [
                ("acme/t1", "acme", "t1", None, False, False)
            ],
        }
    )
    source = analyze_stats.BoardSource(
        scope=cast(Any, None), runs=False, counted=sa.true()
    )
    _, _, doc, _ = await analyze_stats._document(
        cast(Any, session),
        source,
        [item],
        {"id": "g1", "name": "G", "partition_id": "", "revision": None},
    )
    assert doc is not None
    assert doc["team_analytics"] is True
    assert "team_analytics" in analyze_stats.BOARD_SECTIONS
    assert not any(
        "trial_team_members" in s or "trial_actor_metric_projections" in s
        for s in session.sqls
    )
    assert "workflow_modes" not in doc
    assert "team" not in doc["configurations"][0]
    for section in ("team_seats", "team_roles", "team_seat_tasks", "workflow_steps"):
        assert section not in doc
    parts = {p.part: p for p in split(doc)}
    assert "team_later" not in parts[BOARD_PART].content[FIRST_VIEW]
    with pytest.raises(ValueError):
        analyze_stats._task_rows([("acme/t1", "acme", "t1", None)], {})


@pytest.mark.asyncio
async def test_team_multistep_and_model_group_mixed_lineups_document_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_document` populates team roster, shared lineup labels, `team_seats`, and
    `team_seat_tasks`, and handles pooled Model Groups (`seats == 'Mixed'`)."""

    async def _noop(*_: Any, **__: Any) -> Any:
        """No-op async helper."""
        return None

    monkeypatch.setattr(analyze_stats, "_add_attempts", _stub_add_attempts)
    monkeypatch.setattr(analyze_stats, "read_cells", _noop)
    monkeypatch.setattr(
        analyze_stats, "labels_query", lambda *_a, **_kw: sa.text("-- labels")
    )

    mg_id = uuid4()
    item = _leaderboard_row(
        config_id="sha256:" + "b" * 64,
        harness="team-harness",
        model_name="sha256:" + "b" * 64,
        provider="team-harness",
        trial_id=uuid4(),
        agent_options={"seats": "Mixed"},
        original_configurations=[
            {
                "harness": "team-harness",
                "agent_options": {"seats": {"lead": {"cli": "claude-code"}}},
            }
        ],
        model_group_id=mg_id,
    )
    assert extract_team_option(item) is not None
    assert extract_team_option(item)["mixed_lineups"] is True  # type: ignore[index]

    cfg_key = analyze_stats.config_keys([f"group:{mg_id.hex}"])[f"group:{mg_id.hex}"]
    seat_row = _row_ns(
        {
            "config": cfg_key,
            "seat_name": "lead",
            "role": "orchestrator",
            "labels": {"rung": "HIGH"},
            "planned_cli": "claude-code",
            "planned_model": "opus",
            "planned_reasoning": "high",
            "observed_cli": "claude-code",
            "observed_model": "sonnet",
            "observed_reasoning": "high",
            "drifted": True,
            "seat_trials": 2,
            "scored_trials": 2,
            "completed": 2,
            "assigned_trials": 2,
            "cost_usd_mean": Decimal("0.5"),
            "cost_usd_total": Decimal("1.0"),
            "cost_priced_trials": 2,
            "effective_cost_usd_mean": Decimal("0.5"),
            "effective_cost_usd_total": Decimal("1.0"),
            "priced_calls": 4,
            "total_calls": 4,
            "ttft_p50_ms_median": Decimal("410.0"),
            "ttft_p90_ms_median": Decimal("820.0"),
            "ttft_trials": 2,
            "team_reward_mean": Decimal("0.75"),
            "team_reward_when_assigned": Decimal("0.75"),
            "assigned_scored_trials": 2,
        }
    )
    session = _RecordingSession(
        {
            "bool_or(COALESCE(t.runtime_has_explicit_steps": [
                ("acme/t1", "acme", "t1", None, True, True)
            ],
            "AS team_reward_when_assigned": [seat_row],
            "AS assigned_rate": [
                _row_ns(
                    {
                        "config": cfg_key,
                        "task": "acme/t1",
                        "seat_name": "lead",
                        "n": 2,
                        "cost_usd": Decimal("0.5"),
                    }
                )
            ],
        }
    )
    source = analyze_stats.BoardSource(
        scope=cast(Any, None), runs=False, counted=sa.true()
    )
    _, _, doc, _ = await analyze_stats._document(
        cast(Any, session),
        source,
        [item],
        {
            "id": "m1",
            "name": "Model groups",
            "partition_id": "",
            "revision": None,
            "kind": "model",
        },
    )
    assert doc is not None
    assert doc["workflow_modes"] == ["team", "multi_step"]
    team_meta = doc["configurations"][0]["team"]
    assert team_meta["mixed_lineups"] is True
    assert team_meta["n_seats"] == 1
    assert team_meta["seats"]["lead"]["drifted"] is True
    assert team_meta["lineup_label"] == build_team_label(
        [
            {
                "name": "lead",
                "cli": "claude-code",
                "model": "opus",
                "role": "orchestrator",
                "reasoning": "high",
            }
        ]
    )
    assert doc["team_seats"][0]["cost_share"] == 1.0
    assert doc["team_seats"][0]["ttft_p50_ms_median"] == 410.0
    assert doc["team_seat_tasks"] == [
        {
            "config": cfg_key,
            "tasks": ["acme/t1"],
            "seats": {
                "lead": {
                    "task_indices": [0],
                    "mean": {"cost_usd": [0.5]},
                    "n": [2],
                }
            },
        }
    ]
    assert "team_roles" not in doc
    assert "workflow_steps" not in doc
    assert workflow_modes([{"key": "c1"}, {"key": "c2"}], {"c1": team_meta}, False) == [
        "single",
        "team",
        "mixed",
    ]


@pytest.mark.asyncio
async def test_declared_multistep_tasks_preserve_multi_step_mode_without_phases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Boards with declared multi-step tasks (`has_steps=True`) keep `multi_step` in
    `workflow_modes` even before `trial_actor_metric_projections` phase rows exist."""

    async def _noop(*_: Any, **__: Any) -> Any:
        """No-op async helper."""
        return None

    monkeypatch.setattr(analyze_stats, "_add_attempts", _stub_add_attempts)
    monkeypatch.setattr(analyze_stats, "read_cells", _noop)
    monkeypatch.setattr(
        analyze_stats, "labels_query", lambda *_a, **_kw: sa.text("-- labels")
    )

    source = analyze_stats.BoardSource(
        scope=cast(Any, None), runs=False, counted=sa.true()
    )
    single_item = _leaderboard_row(
        config_id="sha256:" + "d" * 64,
        harness="codex",
        model_name="gpt-6.1-terra",
        provider="openai",
        trial_id=uuid4(),
    )
    single_session = _RecordingSession(
        {
            "bool_or(COALESCE(t.runtime_has_explicit_steps": [
                ("acme/t1", "acme", "t1", None, True, False)
            ],
        }
    )
    _, _, single_doc, _ = await analyze_stats._document(
        cast(Any, single_session),
        source,
        [single_item],
        {"id": "g1", "name": "G", "partition_id": "", "revision": None},
    )
    assert single_doc is not None
    assert single_doc["workflow_modes"] == ["single", "multi_step"]
    assert "workflow_steps" not in single_doc

    team_cfg = "sha256:" + "e" * 64
    team_item = _leaderboard_row(
        config_id=team_cfg,
        harness="team-harness",
        model_name=team_cfg,
        provider="team-harness",
        trial_id=uuid4(),
        agent_options={"seats": {"lead": {"cli": "claude-code", "model": "opus"}}},
    )
    team_key = analyze_stats.config_keys([team_cfg])[team_cfg]
    team_session = _RecordingSession(
        {
            "bool_or(COALESCE(t.runtime_has_explicit_steps": [
                ("acme/t1", "acme", "t1", None, True, True)
            ],
            "AS team_reward_when_assigned": [
                _row_ns(
                    {
                        "config": team_key,
                        "seat_name": "lead",
                        "role": "orchestrator",
                        "labels": {},
                        "seat_trials": 1,
                        "scored_trials": 1,
                        "completed": 1,
                        "assigned_trials": 1,
                    }
                )
            ],
        }
    )
    _, _, team_doc, _ = await analyze_stats._document(
        cast(Any, team_session),
        source,
        [team_item],
        {"id": "g2", "name": "G2", "partition_id": "", "revision": None},
    )
    assert team_doc is not None
    assert team_doc["workflow_modes"] == ["team", "multi_step"]
    assert "workflow_steps" not in team_doc


@pytest.mark.asyncio
async def test_task_tag_only_fallback_runs_team_queries_without_team_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Boards with empty `team_options` still run TEAM_SEATS / TEAM_SEAT_TASKS when a
    task carries a team tag (`has_team_tag=True`)."""

    async def _noop(*_: Any, **__: Any) -> Any:
        """No-op async helper."""
        return None

    monkeypatch.setattr(analyze_stats, "_add_attempts", _stub_add_attempts)
    monkeypatch.setattr(analyze_stats, "read_cells", _noop)
    monkeypatch.setattr(
        analyze_stats, "labels_query", lambda *_a, **_kw: sa.text("-- labels")
    )

    cfg = "sha256:" + "f" * 64
    item = _leaderboard_row(
        config_id=cfg,
        harness="codex",
        model_name="gpt-6.1-terra",
        provider="openai",
        trial_id=uuid4(),
    )
    cfg_key = analyze_stats.config_keys([cfg])[cfg]
    session = _RecordingSession(
        {
            "bool_or(COALESCE(t.runtime_has_explicit_steps": [
                ("acme/t1", "acme", "t1", None, False, True)
            ],
            "AS team_reward_when_assigned": [
                _row_ns(
                    {
                        "config": cfg_key,
                        "seat_name": "lead",
                        "role": "orchestrator",
                        "labels": {"rung": "HIGH"},
                        "planned_cli": "codex",
                        "planned_model": "gpt-6.1-terra",
                        "seat_trials": 2,
                        "scored_trials": 2,
                        "completed": 2,
                        "assigned_trials": 2,
                        "cost_usd_total": Decimal("1.0"),
                        "effective_cost_usd_total": Decimal("1.0"),
                    }
                )
            ],
            "AS assigned_rate": [
                _row_ns(
                    {
                        "config": cfg_key,
                        "task": "acme/t1",
                        "seat_name": "lead",
                        "n": 2,
                        "cost_usd": Decimal("0.5"),
                    }
                )
            ],
        }
    )
    source = analyze_stats.BoardSource(
        scope=cast(Any, None), runs=False, counted=sa.true()
    )
    _, _, doc, _ = await analyze_stats._document(
        cast(Any, session),
        source,
        [item],
        {"id": "g-tag", "name": "Tag-only team", "partition_id": "", "revision": None},
    )
    assert doc is not None
    assert any("AS team_reward_when_assigned" in sql for sql in session.sqls)
    assert doc["workflow_modes"] == ["team"]
    assert doc["configurations"][0]["team"]["n_seats"] == 1
    assert doc["team_seats"][0]["seat_name"] == "lead"
    assert doc["team_seat_tasks"] == [
        {
            "config": cfg_key,
            "tasks": ["acme/t1"],
            "seats": {
                "lead": {
                    "task_indices": [0],
                    "mean": {"cost_usd": [0.5]},
                    "n": [2],
                }
            },
        }
    ]


def test_analyze_team_strips_private_paths_and_secret_markers() -> None:
    """Private path markers, sk- tokens, and secret label keys are dropped from
    configurations[*].team, lineup_label, team_seats, and team_seat_tasks, and
    unsafe seat_name values are skipped across all sections."""
    configs_meta = [{"key": "c1"}]
    team_options = {
        "c1": {
            "lineup_digest": "sha256:" + "a" * 64,
            "launcher": "hosted",
            "seats": {
                "lead": {
                    "cli": "claude-code",
                    "model": "claude-opus-4-6",
                },
                "/home/user/secret-seat": {
                    "cli": "codex",
                    "model": "sk-secret1234567890",
                },
            },
        }
    }
    seat_rows = [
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
    ]
    task_rows = [
        {
            "config": "c1",
            "task": "acme/t1",
            "seat_name": "lead",
            "n": 2,
            "cost_usd": Decimal("0.5"),
        },
        {
            "config": "c1",
            "task": "acme/t1",
            "seat_name": "/home/user/secret-seat",
            "n": 1,
            "cost_usd": Decimal("0.5"),
        },
    ]
    sections = build_team_sections(
        configs_meta=configs_meta,
        team_options=team_options,
        seat_rows=seat_rows,
        task_rows=task_rows,
    )
    meta = sections["team_meta"]["c1"]
    assert list(meta["seats"]) == ["lead"]
    assert meta["n_seats"] == 1
    assert meta["seats"]["lead"]["role"] is None
    assert meta["seats"]["lead"]["labels"] == {"rung": "HIGH"}
    assert "/home/" not in meta["lineup_label"]
    assert "sk-" not in meta["lineup_label"]

    assert [s["seat_name"] for s in sections["team_seats"]] == ["lead"]
    seat = sections["team_seats"][0]
    assert seat["role"] is None
    assert seat["labels"] == {"rung": "HIGH"}
    assert "observed_model" not in seat
    assert seat["cost_share"] == 1.0

    assert list(sections["team_seat_tasks"][0]["seats"]) == ["lead"]
