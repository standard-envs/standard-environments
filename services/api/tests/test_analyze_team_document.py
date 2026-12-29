"""DB-free mocked-session tests for Analyze `_document` and `_selection` team wiring."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from ge_api.services import analyze_queries as q
from ge_api.services import analyze_stats
from ge_api.services.analyze_parts import BOARD_PART, FIRST_VIEW, split
from ge_api.services.leaderboard_facets import build_team_label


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
    """Stub AsyncSession recording every SQL statement and bind dict executed."""

    def __init__(self, responses: dict[str, list[Any]]) -> None:
        """Map query identity tokens to stub result rows."""
        self.responses = responses
        self.sqls: list[str] = []
        self.params: list[Any] = []

    async def execute(self, statement: Any, params: Any = None) -> _Result:
        """Record SQL text and binds, returning matching canned rows."""
        sql = str(statement)
        self.sqls.append(sql)
        self.params.append(params)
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


def _patch_document_deps(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub non-team DB helpers so `_document` runs cleanly on `_RecordingSession`."""

    async def _noop(*_: Any, **__: Any) -> Any:
        """No-op async helper."""
        return None

    monkeypatch.setattr(analyze_stats, "_add_attempts", _stub_add_attempts)
    monkeypatch.setattr(analyze_stats, "read_cells", _noop)
    monkeypatch.setattr(
        analyze_stats, "labels_query", lambda *_a, **_kw: sa.text("-- labels")
    )


@pytest.mark.asyncio
async def test_non_team_board_issues_zero_team_queries_and_omits_team_later(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Single-agent single-step boards run zero team SQL queries and emit no team
    sections or `first_view.team_later`."""
    _patch_document_deps(monkeypatch)
    item = _leaderboard_row(
        config_id="sha256:" + "a" * 64,
        harness="claude-code",
        model_name="claude-opus-5-6",
        provider="anthropic",
        trial_id=uuid4(),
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
    """`_document` populates roster, `team_seats`, and board-bounded `team_seat_tasks`
    for pooled Model Groups (`seats == 'Mixed'`)."""
    _patch_document_deps(monkeypatch)
    mg_id = uuid4()
    cfg_id = "sha256:" + "b" * 64
    item = _leaderboard_row(
        config_id=cfg_id,
        harness="team-harness",
        model_name=cfg_id,
        provider="team-harness",
        trial_id=uuid4(),
        agent_options={"seats": "Mixed"},
        original_configurations=[
            {
                "configuration_id": cfg_id,
                "harness": "team-harness",
                "agent_options": {"seats": {"lead": {"cli": "claude-code"}}},
            }
        ],
        model_group_id=mg_id,
    )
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
            "has_planned_cli": True,
            "has_planned_model": True,
            "has_planned_reasoning": True,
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
            "known_cost_trials": 2,
            "unmeasured_call_trials": 0,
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
            "AS seat_instances": [
                _row_ns(
                    {
                        "role": "orchestrator",
                        "labels": {"rung": "HIGH"},
                        "cli": "claude-code",
                        "model": "opus",
                        "reasoning": "high",
                        "lineups": 1,
                        "seat_instances": 1,
                        "seat_trials": 2,
                        "scored_trials": 2,
                        "completed": 2,
                        "assigned_trials": 2,
                        "known_cost_trials": 2,
                        "estimated_cost_trials": 2,
                        "unmeasured_call_trials": 2,
                        "estimated_cost_usd_mean": Decimal("0.75"),
                        "ttft_p50_ms_median": Decimal("410.0"),
                        "ttft_p90_ms_median": Decimal("820.0"),
                        "ttft_trials": 2,
                        "team_reward_mean": Decimal("0.75"),
                    }
                )
            ],
            "AS assigned_rate_arr": [
                _row_ns(
                    {
                        "config": cfg_key,
                        "seat_name": "lead",
                        "tasks": ["acme/t1"],
                        "n_arr": [2],
                        "cost_usd_arr": [Decimal("0.5")],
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
    assert "team_roles" in doc
    assert doc["team_roles"]["matched_substitutions"] == []
    (role,) = doc["team_roles"]["appearances"]
    assert role["role"] == "orchestrator"
    assert role["labels"] == {"rung": "HIGH"}
    assert (role["cli"], role["model"], role["reasoning"]) == (
        "claude-code",
        "opus",
        "high",
    )
    assert (role["lineups"], role["seat_instances"], role["seat_trials"]) == (1, 1, 2)
    assert role["team_reward_mean"] == 0.75
    assert role["ttft_p50_ms_median"] == 410
    assert role["ttft_p90_ms_median"] == 820
    assert role["estimated_cost_usd_mean"] == 0.75
    assert "cost_usd_mean" not in role
    assert "workflow_steps" not in doc
    assert role["cost_coverage"] == 1.0
    task_binds = [
        p
        for sql, p in zip(session.sqls, session.params, strict=True)
        if "AS assigned_rate_arr" in sql
    ]
    assert task_binds[0]["seat_configs"] == [cfg_key]
    assert task_binds[0]["seat_names"] == ["lead"]


@pytest.mark.asyncio
async def test_declared_multistep_tasks_preserve_multi_step_mode_without_phases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Boards with `has_steps=True` keep `multi_step` in `workflow_modes` without
    phase projections."""
    _patch_document_deps(monkeypatch)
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
    assert single_doc["tasks"][0]["has_steps"] is True
    assert "workflow_steps" not in single_doc
    assert "team_roles" not in single_doc
    assert q.TEAM_ROLES not in single_session.sqls


@pytest.mark.asyncio
async def test_task_tag_only_fallback_runs_team_queries_without_team_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Boards with empty `team_options` run TEAM_SEATS / TEAM_SEAT_TASKS when a task
    carries a team tag (`has_team_tag=True`)."""
    _patch_document_deps(monkeypatch)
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
                        "has_planned_cli": True,
                        "has_planned_model": True,
                        "seat_trials": 2,
                        "scored_trials": 2,
                        "completed": 2,
                        "assigned_trials": 2,
                        "cost_usd_total": Decimal("1.0"),
                        "effective_cost_usd_total": Decimal("1.0"),
                    }
                )
            ],
            "AS assigned_rate_arr": [
                _row_ns(
                    {
                        "config": cfg_key,
                        "seat_name": "lead",
                        "tasks": ["acme/t1"],
                        "n_arr": [2],
                        "cost_usd_arr": [Decimal("0.5")],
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
    assert q.TEAM_ROLES in session.sqls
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


def test_selection_ignores_excluded_team_originals_for_single_model_group() -> None:
    """`_selection` filters `original_configurations` to included digests so an
    excluded team original never marks a single-agent Model Group as team."""
    included_id = "sha256:" + "1" * 64
    excluded_id = "sha256:" + "2" * 64
    item = _leaderboard_row(
        config_id=included_id,
        harness="codex",
        model_name="gpt-6",
        provider="openai",
        trial_id=uuid4(),
        original_configurations=[
            {"configuration_id": included_id, "harness": "codex"},
            {
                "configuration_id": excluded_id,
                "harness": "team-harness",
                "agent_options": {"seats": {"lead": {"cli": "claude-code"}}},
            },
        ],
        model_group_id=uuid4(),
    )
    chosen = analyze_stats._selection([item], None)
    assert chosen["team_options"] == {}


@pytest.mark.asyncio
async def test_team_options_preserve_roster_when_team_seats_query_is_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Configured team rosters keep `configurations[*].team` and `workflow_modes`
    even when `TEAM_SEATS` returns no rows."""
    _patch_document_deps(monkeypatch)
    cfg = "sha256:" + "9" * 64
    item = _leaderboard_row(
        config_id=cfg,
        harness="team-harness",
        model_name=cfg,
        provider="team-harness",
        trial_id=uuid4(),
        agent_options={
            "lineup_digest": cfg,
            "seats": {"lead": {"cli": "claude-code", "model": "opus"}},
        },
    )
    session = _RecordingSession(
        {
            "bool_or(COALESCE(t.runtime_has_explicit_steps": [
                ("acme/t1", "acme", "t1", None, False, False)
            ],
            "AS team_reward_when_assigned": [],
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
            "id": "g-empty-seats",
            "name": "Empty seats",
            "partition_id": "",
            "revision": None,
        },
    )
    assert doc is not None
    assert doc["workflow_modes"] == ["team"]
    team_meta = doc["configurations"][0]["team"]
    assert team_meta["n_seats"] == 1
    assert team_meta["seats"]["lead"]["model"] == "opus"
    assert "team_seats" not in doc
    assert "team_seat_tasks" not in doc
