"""DB-free mocked-session tests for Analyze `_document` and `_selection` team wiring."""

from __future__ import annotations

import json
from decimal import Decimal
from statistics import fmean
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
import sqlglot
from sqlglot import exp
from sqlglot.executor import execute

from ge_api.leaderboard_serialization import public_configuration
from ge_api.schemas import DatasetLeaderboardConfigurationRead
from ge_api.services import analyze_queries as q
from ge_api.services import analyze_stats
from ge_api.services.analyze_parts import BOARD_PART, FIRST_VIEW, split
from ge_api.services.analyze_statistics import TrialValue
from ge_api.services.analyze_team import _matched_substitutions
from ge_api.services.evaluation_config import team_lineup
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
    cfg = DatasetLeaderboardConfigurationRead(
        digest=config_id,
        judges=[],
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
    assert "team_comparisons" not in doc
    assert "team_seat_scores" not in doc
    assert "team_analytics" in analyze_stats.BOARD_SECTIONS
    assert not any(
        "trial_team_members" in s or "trial_actor_metric_projections" in s
        for s in session.sqls
    )
    assert "workflow_modes" not in doc
    assert "step_rollups" not in doc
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
    assert doc["team_comparisons"] is True
    assert doc["team_seat_scores"] is True
    assert doc["step_rollups"] is True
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
    assert single_doc["step_rollups"] is True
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


def _trial_team(model: str, version: str = "1.0") -> dict[str, Any]:
    """A scored team's private record with one fixed seat and one variable seat."""
    lineup = team_lineup(
        {
            "lead": {"cli": "codex", "model": "fixed"},
            "worker": {"cli": "codex", "model": model},
        }
    )
    assert lineup is not None
    seats, digest = lineup
    return {
        "model_provider": "team-harness",
        "model_name": digest,
        "harness": "team-harness",
        "harness_version": version,
        "reasoning_effort": "high",
        "agent_options": {"seats": seats, "lineup_digest": digest},
        "environment": {"type": "team", "source_build": False},
        "credential_source": "platform",
        "judge": {"backend": "task_default", "model": "judge", "effort": "high"},
    }


async def _comparison_board(
    monkeypatch: pytest.MonkeyPatch,
    records: list[dict[str, Any]],
    *,
    session_type: type[_RecordingSession] = _RecordingSession,
    skewed: bool = False,
) -> dict[str, Any]:
    """Run the board builder with scored trials and task means from a stub session."""

    _patch_document_deps(monkeypatch)
    seats: list[SimpleNamespace] = []
    items, inputs, cells, values = [], [], [], []
    for index, record in enumerate(records):
        letter = "abcdef"[index]
        item = _leaderboard_row(
            config_id="sha256:" + letter * 64,
            harness=record["harness"],
            model_name=record["model_name"],
            provider=record["model_provider"],
            trial_id=uuid4(),
        )
        versions = [1, 2]
        if skewed:
            versions.extend([index + 1] * 2)
        trials = {str(uuid4()): version for version in versions}
        other = str(uuid4())
        item.configuration = public_configuration(
            record,
            [{"judge": record["judge"], "trial_count": len(trials) + 1}],
            levels=(),
        )
        items.append(item)
        key = "c" + letter * 8
        seats.extend(
            _row_ns({"config": key, "seat_name": name, "role": name})
            for name in ("lead", "worker")
        )
        inputs.append(
            _row_ns(
                {
                    "config": key,
                    "evaluation_config": record,
                    "task_versions": [["org/a", 1], ["org/a", 2], ["org/b", index + 1]],
                    "trial_versions": {**trials, other: index + 1},
                }
            )
        )
        for task, measure, value in [
            ("org/a", "reward", 0.25 * (index + 1)),
            ("org/a", "cost_usd", 5 - index),
            ("org/a", "wall_seconds", 20 + index),
            ("org/b", "reward", 1 - 0.25 * index),
        ]:
            samples = []
            for trial, version in (
                trials if task == "org/a" else {other: index + 1}
            ).items():
                sample = value
                if skewed and task == "org/a":
                    if measure == "cost_usd" and index == 1 and version == 2:
                        continue
                    sample = (version - 1) * {
                        "reward": 1,
                        "cost_usd": 6,
                        "wall_seconds": 10,
                    }[measure]
                samples.append(sample)
                values.append(
                    SimpleNamespace(
                        config=key, task=task, key=measure, value=sample, trial=trial
                    )
                )
            cells.append(
                _row_ns(
                    dict(
                        config=key,
                        task=task,
                        key=measure,
                        mean=fmean(samples),
                        n=len(samples),
                        lo=min(samples),
                        hi=max(samples),
                        sd=None,
                    )
                )
            )
    session = session_type(
        {
            q.CELLS: cells,
            q.TRIALS: values,
            "AS team_reward_when_assigned": seats,
            "AS seat_instances": [_row_ns({"role": "worker", "lineups": len(items)})],
            "AS task_versions": inputs,
            "AS has_team_tag": [
                ("org/a", "org", "a", None, False, True),
                ("org/b", "org", "b", None, False, True),
            ],
        }
    )
    source = analyze_stats.BoardSource(
        scope=cast(Any, None), runs=False, counted=sa.true()
    )
    _, _, doc, _ = await analyze_stats._document(cast(Any, session), source, items, {})
    assert doc is not None
    return doc


@pytest.mark.asyncio
async def test_substitutions_reject_other_harness_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The third lineup changes the outer harness too, leaving one legitimate pair."""
    doc = await _comparison_board(
        monkeypatch,
        [_trial_team("one"), _trial_team("two"), _trial_team("three", "2.0")],
    )
    matches = doc["team_roles"]["matched_substitutions"]
    assert [(m["config_a"], m["config_b"]) for m in matches] == [
        ("caaaaaaaa", "cbbbbbbbb")
    ]


@pytest.mark.asyncio
async def test_substitution_deltas_use_shared_scored_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the two-version task and exclude the other task with mismatched versions."""
    doc = await _comparison_board(monkeypatch, [_trial_team("one"), _trial_team("two")])
    matches = doc["team_roles"]["matched_substitutions"]
    assert len(matches) == 1
    assert matches[0]["seat_name"] == "worker"
    assert matches[0]["fixed_seats"] == 1
    assert matches[0]["metrics"] == {
        "reward": {"shared_tasks": 1, "mean_a": 0.25, "mean_b": 0.5, "delta": 0.25},
        "cost_usd": {"shared_tasks": 1, "mean_a": 5, "mean_b": 4, "delta": -1},
        "wall_seconds": {"shared_tasks": 1, "mean_a": 20, "mean_b": 21, "delta": 1},
    }
    payload = json.dumps([p.content for p in split(doc)])
    for field in ("environment", "credential_source", "evaluation_config", "judge"):
        assert f'"{field}":' not in payload


@pytest.mark.asyncio
async def test_substitutions_weight_scored_versions_equally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Opposite repeat counts on the same versions cannot create a seat effect."""
    doc = await _comparison_board(
        monkeypatch, [_trial_team("one"), _trial_team("two")], skewed=True
    )
    (pair,) = doc["team_roles"]["matched_substitutions"]
    assert pair["metrics"] == {
        "reward": {"shared_tasks": 1, "mean_a": 0.5, "mean_b": 0.5, "delta": 0},
        "wall_seconds": {"shared_tasks": 1, "mean_a": 5, "mean_b": 5, "delta": 0},
    }


def test_seat_maps_bound_each_trace_before_grouping_names() -> None:
    """Only a trace's most frequent names can enter the cross-trial candidate pool."""
    query = sqlglot.parse_one(q.TEAM_SEAT_MAPS, read="postgres")
    picks = [
        select
        for lateral in query.find_all(exp.Lateral)
        if (select := lateral.find(exp.Select)) is not None
        and "JSONB_EACH_TEXT" in select.sql()
        and select.args.get("limit")
    ]
    assert len(picks) == 1
    # Substitute the trace entries for PostgreSQL's JSON iterator.
    local = picks[0].from_("entries AS e", copy=True)
    for collation in local.find_all(exp.Collate):
        collation.replace(collation.this)
    entries = [{"name": f"n{i:04}", "n": str(i // 2 + 1)} for i in range(1024, 0, -1)]
    top = execute(local, tables={"entries": entries})
    assert list(top.rows) == [
        (f"n{i:04}", i // 2 + 1)
        for i in (
            1024,
            1022,
            1023,
            1020,
            1021,
            1018,
            1019,
            1016,
            1017,
            1014,
            1015,
            1012,
            1013,
            1010,
            1011,
        )
    ]


@pytest.mark.asyncio
async def test_seat_maps_fold_high_cardinality_per_seat_and_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run the SQL overflow grouping on ranked rows for two seats and both kinds."""

    class MapSession(_RecordingSession):
        """Evaluate the final grouping against plain Python rows."""

        async def execute(self, statement: Any, _params: Any = None) -> _Result:
            """Supply ranked counts after JSON expansion and ranking."""
            if str(statement) != q.TEAM_SEAT_MAPS:
                return await super().execute(statement, _params)
            query = sqlglot.parse_one(str(statement), read="postgres")
            shortlist = next(
                cte.this for cte in query.find_all(exp.CTE) if cte.alias == "shortlist"
            )
            query.set("with_", None)
            ranked = [
                {
                    "config": cfg,
                    "seat_name": seat,
                    "kind": kind,
                    "name": f"n{i:03}",
                    "calls": scale * (101 - i) * multiplier,
                    "rn": i,
                }
                for cfg, seat, scale in [
                    ("caaaaaaaa", "lead", 1),
                    ("caaaaaaaa", "worker", 2),
                    ("cbbbbbbbb", "lead", 3),
                ]
                for kind, multiplier in (("skill", 1), ("server", 4))
                for i in range(1, 101)
            ]
            picks = execute(shortlist, tables={"ranked": ranked})
            chosen = {(cfg, seat, kind): names for cfg, seat, kind, names in picks.rows}
            recounted = []
            for item in ranked:
                names = chosen[item["config"], item["seat_name"], item["kind"]]
                name = item["name"] if item["name"] in names else None
                recounted.append({**item, "name": name, "names": 1})
            result = execute(query, tables={"recounted": recounted})
            assert len(result.rows) == 96
            return _Result(
                [
                    _row_ns(dict(zip(result.columns, row, strict=True)))
                    for row in result.rows
                ]
            )

    doc = await _comparison_board(
        monkeypatch, [_trial_team("one"), _trial_team("two")], session_type=MapSession
    )
    lead, worker, other, empty = doc["team_seats"]
    for row, scale in [(lead, 1), (worker, 2), (other, 3)]:
        for field, multiplier in (("skill_names", 1), ("mcp_servers", 4)):
            assert row.get(field) == {
                f"n{i:03}": scale * multiplier * (101 - i) for i in range(1, 16)
            }
            assert row[field + "_other"] == {
                "other_count": 85,
                "other_calls": 3655 * scale * multiplier,
            }
    assert "skill_names" not in empty and "mcp_servers" not in empty


@pytest.mark.parametrize(("left", "right"), [((2,), (3,)), ((2, 1), (1, 2))])
def test_substitutions_ignore_judge_sample_counts(
    left: tuple[int, ...], right: tuple[int, ...]
) -> None:
    """The same public judges can have different counts and appear in reverse order."""
    options = {}
    rows = []
    values: list[TrialValue] = []
    for key, counts in (("a", left), ("b", right)):
        record = _trial_team(key)
        shares = [
            {"judge": {**record["judge"], "model": model}, "trial_count": count}
            for model, count in zip(("judge", "second"), counts, strict=False)
        ]
        options[key] = {
            "configuration": public_configuration(record, shares, levels=()).model_dump(
                mode="json", exclude={"digest"}
            )
        }
        trials = {str(uuid4()): 1 for _ in range(counts[0])}
        rows.append(
            {
                "config": key,
                "trial_versions": trials,
                "evaluation_config": record,
                "task_versions": [["org/t", 1]],
            }
        )
        values.extend(
            TrialValue(key, "org/t", "reward", 0.5, trial) for trial in trials
        )

    matches = _matched_substitutions(options, rows, values)
    assert [match["seat_name"] for match in matches] == ["worker"]
    options["b"]["configuration"]["judges"][0]["effort"] = "low"
    assert not _matched_substitutions(options, rows, values)


def test_pairing_checks_public_and_private_configuration_and_every_seat() -> None:
    """A public summary can hide different settings across the scored trials."""
    left, right = _trial_team("one"), _trial_team("two")
    options = {
        key: {
            "configuration": public_configuration(
                record, [{"judge": record["judge"], "trial_count": 1}], levels=()
            ).model_dump(mode="json", exclude={"digest"})
        }
        for key, record in (("a", left), ("b", right))
    }
    trials = {"a": str(uuid4()), "b": str(uuid4())}
    rows: list[dict[str, Any]] = [
        {
            "config": key,
            "evaluation_config": record,
            "task_versions": [["org/t", 1]],
            "trial_versions": {trials[key]: 1},
        }
        for key, record in (("a", left), ("b", right))
    ]
    values = [
        TrialValue(key, "org/t", "reward", score, trials[key])
        for key, score in (("a", 0.25), ("b", 0.75))
    ]
    assert len(_matched_substitutions(options, rows, values)) == 1
    updates: list[dict[str, Any]] = [
        {"environment": {"type": "docker", "source_build": True}},
        {"judge": {**right["judge"], "model": "other"}},
        {"agent_options": {**right["agent_options"], "skill_overlay": "different"}},
    ]
    for update in updates:
        changed = {**rows[1], "evaluation_config": {**right, **update}}
        assert not _matched_substitutions(options, [rows[0], changed], values)
        assert not _matched_substitutions(options, [*rows, changed], values)
    assert not _matched_substitutions(
        options, [rows[0], rows[1] | {"evaluation_config": None}], values
    )
    missing = [r | {"task_versions": []} for r in rows]
    assert not _matched_substitutions(options, missing, values)
    assert not _matched_substitutions(options, [rows[0], missing[1]], values)
    assert not _matched_substitutions(options, [missing[0], rows[1]], values)

    public = options["b"]["configuration"]
    public["judges"][0]["model"] = "new-judge"
    assert not _matched_substitutions(options, rows, values)
    public["judges"][0]["model"] = "judge"
    for settings in (right["agent_options"], public["agent_options"]):
        settings["seats"]["lead"]["model_parameters"] = {"temperature": 0.25}
    assert not _matched_substitutions(options, rows, values)
    for settings in (right["agent_options"], public["agent_options"]):
        settings["seats"]["reviewer"] = settings["seats"].pop("lead")
    assert not _matched_substitutions(options, rows, values)


@pytest.mark.asyncio
async def test_substitutions_do_not_reveal_a_hidden_seat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A changed seat hidden from the roster stays out of the public comparisons."""
    records = [_trial_team("one"), _trial_team("two")]
    for record in records:
        seats = record["agent_options"]["seats"]
        seats["/private/data/worker"] = seats.pop("worker")
    doc = await _comparison_board(monkeypatch, records)
    assert doc["team_roles"]["matched_substitutions"] == []


@pytest.mark.asyncio
async def test_match_inputs_keep_whole_configs_in_key_order() -> None:
    """Keep every trial of the first 200 planned teams without cutting other rollups."""
    items = []
    for i in reversed(range(201)):
        rec = _trial_team(str(i))
        item = _leaderboard_row(
            config_id=f"sha256:{i:08x}" + "0" * 56,
            harness=rec["harness"],
            model_name=rec["model_name"],
            provider=rec["model_provider"],
            trial_id=UUID(int=i + 1),
            agent_options=rec["agent_options"],
        )
        items.append(item)
    extra = SimpleNamespace(**vars(items[-1].evidence[0]))
    extra.trial_id = uuid4()
    items[-1].evidence.append(extra)
    chosen = analyze_stats._selection(items)
    rows = [_row_ns({"config": "c000000c8", "seat_name": "worker"})]
    session = _RecordingSession({q.TEAM_SEATS: rows})
    sections = await analyze_stats._team_sections(
        cast(Any, session), chosen, values=[], has_team_tag=True, has_steps=False
    )
    assert sections and sections["team_seats"][0]["config"] == "c000000c8"
    assert len(sections["team_meta"]) == 201
    inputs = session.params[session.sqls.index(q.TEAM_MATCH_INPUTS)]
    expected = [(f"c{i:08x}", str(UUID(int=i + 1))) for i in reversed(range(200))]
    assert list(zip(inputs["configs"], inputs["trials"], strict=True)) == [
        *expected,
        ("c00000000", str(extra.trial_id)),
    ]
    assert "configuration" not in chosen["team_options"]["c000000c8"]


@pytest.mark.asyncio
@pytest.mark.parametrize("team", [False, True])
async def test_workflow_rollups_follow_the_config_and_seat(
    monkeypatch: pytest.MonkeyPatch, team: bool
) -> None:
    """Keep every reward dimension on the phase and separate its usage from a seat's."""
    _patch_document_deps(monkeypatch)
    digest = "sha256:" + "c" * 64
    item = _leaderboard_row(
        config_id=digest,
        harness="team-harness" if team else "codex",
        model_name=digest if team else "model",
        provider="team-harness" if team else "openai",
        trial_id=uuid4(),
    )
    key = analyze_stats.config_keys([digest])[digest]
    dims = {f"check/{i}": {"mean": 0.12345678, "n": 1} for i in range(59)}
    dims.update(reward={"mean": 0.75, "n": 2}, findings={"mean": 0, "n": 2})
    phase = {
        "config": key,
        "step": "plan",
        "seat_name": None,
        "trials": 2,
        "metric_trials": 2,
        "dimensions": dims,
        "oversized_reward_records": 3,
        "ttft_p90_ms_median": 81.25,
        "commands_mean": 3,
        "skills_used_mean": 2,
        "mcp_servers_used_mean": 1,
        "estimated_cost_usd_total": 3.25,
        "cost_usd_total": None,
        "estimated_cost_trials": 1,
        "known_cost_trials": 1,
        "unmeasured_call_trials": 1,
    }
    overflow = {
        "config": key,
        "step": "",
        "seat_name": None,
        "trials": 2,
        "metric_trials": 2,
        "cost_usd_total": 20,
        "cost_priced_trials": 2,
        "known_cost_trials": 2,
        "unmeasured_call_trials": 1,
        "total_calls": 4,
        "priced_calls": 4,
        "output_tokens_mean": Decimal("55.5"),
        "oversized_reward_records": 3,
        "dimensions": {"reward": {"mean": 0.625, "n": 2}},
    }
    rows: list[dict[str, Any]] = [phase, overflow]
    if team:
        rows.extend(
            {
                "config": key,
                "step": "",
                "seat_name": seat,
                "trials": 2,
                "metric_trials": 2,
                "ttft_p50_ms_median": time,
                "cost_priced_trials": 1,
                "estimated_cost_trials": 1,
                "known_cost_trials": 2,
                "unmeasured_call_trials": 2,
            }
            for seat, time in [("lead", 42), ("writer", 75)]
        )
    session = _RecordingSession(
        {
            "bool_or(COALESCE(t.runtime_has_explicit_steps": [
                ("acme/t1", "acme", "t1", None, True, team)
            ],
            "AS team_reward_when_assigned": [
                _row_ns({"config": key, "seat_name": seat, "seat_trials": 2})
                for seat in ("lead", "writer")
            ],
            "top_steps AS": [_row_ns(row) for row in rows],
        }
    )
    source = analyze_stats.BoardSource(
        scope=cast(Any, None), runs=False, counted=sa.true()
    )
    _, _, doc, _ = await analyze_stats._document(
        cast(Any, session),
        source,
        [item],
        {"id": "g", "name": "G", "partition_id": "", "revision": None},
    )
    assert doc is not None and "workflow_steps" in doc
    plan, rest = doc["workflow_steps"]
    assert (plan["config"], plan["step"], plan["trials"]) == (key, "plan", 2)
    assert len(plan["dimensions"]) == 61
    assert plan["dimensions"]["check/58"] == {"mean": 0.123457, "n": 1}
    assert (plan["reward_mean"], plan["reward_trials"], plan["findings_mean"]) == (
        0.75,
        2,
        0,
    )
    assert doc["configurations"][0]["oversized_reward_records"] == 3
    assert plan["cost_coverage"] == 0.5
    assert "cost_coverage" not in rest
    assert plan["ttft_p90_ms_median"] == 81.25
    assert plan["estimated_cost_usd_total"] == 3.25 and "cost_usd_total" not in plan
    assert (
        plan["commands_mean"],
        plan["skills_used_mean"],
        plan["mcp_servers_used_mean"],
    ) == (3, 2, 1)
    assert (rest["step"], rest["trials"], rest["cost_usd_total"]) == (
        "__other__",
        2,
        20,
    )
    assert rest["is_other"] is True
    assert (rest["reward_mean"], rest["reward_trials"]) == (0.625, 2)
    assert rest["output_tokens_mean"] == 55.5
    if team:
        lead, writer = doc["team_seats"]
        assert lead["steps"][0]["cost_coverage"] == 1.0
        assert lead["steps"][0]["step"] == "__other__"
        assert lead["steps"][0]["ttft_p50_ms_median"] == 42
        assert writer["steps"][0]["ttft_p50_ms_median"] == 75
        assert "reward_mean" not in lead["steps"][0]
    else:
        assert "team_seats" not in doc
        assert not any("trial_team_members" in sql for sql in session.sqls)
