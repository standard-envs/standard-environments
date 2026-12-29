"""Unit tests for dynamic workflow discovery, sanitized team metadata, and the
automatic dataset Analyze source (PR 07b Part 1)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from ge_api.schemas import (
    LeaderboardTeamRead,
    LeaderboardTeamSeatRead,
    LeaderboardWorkflowsRead,
)
from ge_api.services import dataset_groups
from ge_api.services.leaderboard_workflows import (
    RowSpec,
    TaskWorkflowFlag,
    attach_workflows,
    enrich_row_metadata,
    initial_metadata,
    load_task_workflow_flags,
    workflow_descriptor,
)
from ge_core.ports.identity import Principal, Role


def _fixture() -> dict[str, Any]:
    """The shared Python/TS facet fixture."""
    path = Path(__file__).with_name("fixtures") / "team_leaderboard_facets.json"
    return json.loads(path.read_text())


class _Result:
    """A minimal SQLAlchemy Result double returning rows from `.all()`."""

    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        """The scripted rows."""
        return self._rows


class _Session:
    """A session double answering `execute` from a queue and recording statements."""

    def __init__(self, *answers: list[Any]) -> None:
        self.answers = list(answers)
        self.statements: list[Any] = []

    async def execute(self, statement: Any, *_args: object) -> _Result:
        """Record *statement* and return the next queued rows."""
        self.statements.append(statement)
        return _Result(self.answers.pop(0) if self.answers else [])


def _team_config(seats: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """A public team configuration with *seats* under `agent_options`."""
    return {
        "model_provider": "openai",
        "model_name": "gpt-5",
        "harness": "team-harness",
        "harness_version": "1.0.0",
        "reasoning_effort": "high",
        "agent_options": {"seats": seats},
    }


def _single_config() -> dict[str, Any]:
    """An ordinary single-agent public configuration."""
    return {
        "model_provider": "openai",
        "model_name": "gpt-5",
        "harness": "codex",
        "harness_version": "1.0.0",
        "reasoning_effort": "high",
        "agent_options": {},
    }


def test_declared_team_with_zero_trials_returns_team_workflow_capability() -> None:
    """Empty declared team benchmarks advertise team mode from indexed columns only."""
    descriptor = workflow_descriptor([TaskWorkflowFlag(("team-harness",), False)], [])
    assert descriptor.modes == ["team"]
    assert descriptor.counts["team"] == 0
    assert descriptor.roles == []
    assert descriptor.steps == []


def test_declared_multi_step_and_single_modes_and_mixed() -> None:
    """Indexed tags and explicit step flags produce exact modes without bundles."""
    multi = workflow_descriptor([TaskWorkflowFlag(("multi-step",), True)], [])
    assert multi.modes == ["single", "multi_step"]
    single = workflow_descriptor([TaskWorkflowFlag((), False)], [])
    assert single.modes == ["single"]
    mixed = workflow_descriptor(
        [TaskWorkflowFlag(("team-harness",), False), TaskWorkflowFlag((), False)], []
    )
    assert mixed.modes == ["single", "team", "mixed"]


def test_workflow_discovery_reads_only_indexed_task_columns() -> None:
    """Loading task workflow flags opens no bundle and scans no live team members."""
    session = _Session([(("team-harness", "multi-step"), True)])
    flags = __import__("asyncio").run(
        load_task_workflow_flags(cast(Any, session), benchmark_id=uuid4())
    )
    assert flags == [TaskWorkflowFlag(("team-harness", "multi-step"), True)]
    sql = str(session.statements[0].compile(dialect=postgresql.dialect()))
    assert "tasks.tags" in sql
    assert "tasks.runtime_has_explicit_steps" in sql
    assert "trial_team_members" not in sql
    assert "tasks.digest" not in sql


@pytest.mark.asyncio
async def test_enrich_row_metadata_builds_sanitized_team_with_steps_and_drift() -> None:
    """Stored rows get sanitized team metadata, labels, effort, drift and steps."""
    trial = uuid4()
    member_rows = [
        (
            trial,
            "dev",
            "builder",
            {"rung": "HIGH", "api_key": "secret"},
            "cursor",
            "Astra",
            "low",
            "cursor",
            "Astra",
            "2.0",
            "medium",
        ),
        (
            trial,
            "lead",
            "orchestrator",
            {"rung": "HIGH"},
            "claude",
            "Opus",
            "high",
            "claude",
            "Opus",
            "1.0",
            "high",
        ),
    ]
    reward_rows = [
        (trial, "plan/score", 0.2),
        (trial, "plan/reward", 0.5),
        (trial, "build/reward", 0.8),
    ]
    session = _Session([(trial, trial)], member_rows, reward_rows)
    config = _team_config(
        {
            "lead": {"cli": "claude", "model": "Opus", "role": "orchestrator"},
            "dev": {"cli": "cursor", "model": "Astra", "role": "builder"},
        }
    )
    [(kind, team, steps)] = await enrich_row_metadata(
        cast(Any, session), [RowSpec(config, (trial,))]
    )
    assert kind == "team"
    assert team is not None
    assert team.label
    assert [seat.name for seat in team.seats] == ["dev", "lead"]
    dev, lead = team.seats
    assert dev.role == "builder"
    assert dev.labels == {"rung": "HIGH"}
    assert dev.effective_reasoning == "medium"
    assert dev.drifted is True
    assert lead.drifted is False
    assert steps == {"build": 0.8, "plan": 0.5}
    dumped = team.model_dump_json()
    for forbidden in (
        "startup_error",
        "trajectory_path",
        "api_key",
        "secret",
        "prompt",
        "credential",
    ):
        assert forbidden not in dumped


@pytest.mark.asyncio
async def test_twenty_lineup_eleven_seat_team_row_stays_under_three_kib() -> None:
    """A 20-lineup × 11-seat team row adds less than 3 KiB of public metadata."""
    lineup = {
        f"seat-{index:02d}": {
            "cli": "cursor",
            "model": f"model-{index}",
            "role": f"role-{index}",
            "reasoning": "high",
        }
        for index in range(11)
    }
    specs = [RowSpec(_team_config(lineup), ()) for _ in range(20)]
    results = await enrich_row_metadata(cast(Any, _Session()), specs)
    from datetime import UTC, datetime

    from ge_api.leaderboard_serialization import public_configuration
    from ge_api.schemas import DatasetLeaderboardRow

    for kind, team, _steps in results:
        assert kind == "team"
        assert team is not None
        assert len(team.seats) == 11
        public = public_configuration(
            {**_team_config(lineup), "model_name": "sha256:" + "b" * 64},
            [],
            levels=(),
        )
        row = DatasetLeaderboardRow(
            configuration=public,
            contributors=[],
            round_number=1,
            score=0.5,
            completed_at=datetime.now(UTC),
            task_count=1,
            cost_covered_tasks=1,
            runtime_covered_tasks=1,
            attempt_count=1,
            imported_task_count=0,
            older_version_task_count=0,
            competitor_kind=kind,
            team=team,
        )
        encoded = json.dumps(row.model_dump(mode="json", exclude_none=True)).encode()
        assert len(encoded) < 3 * 1024


def test_single_agent_rows_omit_team_metadata_bytes() -> None:
    """Single-agent rows add no `team` key and recover `single` kind."""
    kind, team, steps = initial_metadata(_single_config())
    assert (kind, team, steps) == ("single", None, None)


def test_single_agent_row_serialization_omits_team_and_step_scores() -> None:
    """Ordinary stored rows serialize identical except for the tiny kind marker."""
    from ge_api.schemas import (
        BenchmarkLeaderboardRow,
        DatasetLeaderboardConfigurationRead,
    )

    config = DatasetLeaderboardConfigurationRead.model_validate(
        {
            "model_provider": "openai",
            "model_name": "gpt-5",
            "harness": "codex",
            "harness_version": "1.0.0",
            "reasoning_effort": "high",
            "agent_options": {},
            "digest": "sha256:" + "a" * 64,
            "judges": [],
        }
    )
    row = BenchmarkLeaderboardRow(
        configuration_id="x",
        configuration=config,
        mean_score=None,
        completed_rounds=0,
        task_count=1,
        covered_tasks=0,
        next_round_covered_tasks=0,
        pass_at_k={},
        evidence=[],
        competitor_kind="single",
    )
    dumped = row.model_dump(mode="json", exclude={"evidence_digest"})
    assert "team" not in dumped
    assert "step_scores" not in dumped
    assert dumped["competitor_kind"] == "single"


def test_dataset_without_saved_group_resolves_automatic_analyze_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A team/multi-step dataset with no saved group exposes an automatic default."""
    import asyncio

    dataset_id = uuid4()
    task_id = uuid4()
    task = SimpleNamespace(
        task_id=task_id,
        version=1,
        org="org",
        name="code-review",
        tags=["team-harness", "multi-step"],
        runtime_has_explicit_steps=True,
    )

    async def members(*_args: object, **_kwargs: object) -> list[Any]:
        return [task]

    async def rows(*_args: object, **_kwargs: object) -> list[Any]:
        return []

    async def choices(
        *_args: object, **_kwargs: object
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        return {}, {}

    monkeypatch.setattr(dataset_groups, "_members", members)
    monkeypatch.setattr(dataset_groups, "_rows", rows)
    monkeypatch.setattr(dataset_groups, "observed_harness_choices", choices)

    class _Session:
        """A session with no writes and no queued execute answers."""

        async def execute(self, *_args: object, **_kwargs: object) -> Any:
            return []

        async def scalars(self, *_args: object, **_kwargs: object) -> Any:
            return []

        async def scalar(self, *_args: object, **_kwargs: object) -> Any:
            return None

    read = asyncio.run(
        dataset_groups.read_dataset_groups_to_open(
            cast(Any, _Session()),
            dataset_id,
            Principal(user_id="u", role=Role.CONTRIBUTOR),
        )
    )
    automatic = dataset_groups.automatic_group_id(dataset_id)
    assert read.opens_group_id == automatic
    assert [group.group_id for group in read.groups] == [automatic]
    assert read.groups[0].name == dataset_groups.AUTOMATIC_GROUP_NAME
    assert read.groups[0].task_ids == [task_id]
    assert read.workflows is not None
    assert "multi_step" in read.workflows.modes
    assert "team" in read.workflows.modes


def test_automatic_group_is_not_added_to_single_agent_dataset() -> None:
    """Single-agent datasets keep their existing saved-group behavior."""
    task: Any = SimpleNamespace(
        task_id=uuid4(),
        version=1,
        org="org",
        name="single",
        tags=[],
        runtime_has_explicit_steps=False,
    )
    assert dataset_groups.automatic_group_row(uuid4(), [task]) is None


def test_automatic_exclusion_allows_all_harnesses_when_versions_empty() -> None:
    """The automatic group's empty harness map admits any harness/version/model."""
    import sqlalchemy as sa
    from sqlalchemy.dialects.postgresql import JSONB

    from ge_api.schemas import LeaderboardComparisonGroup
    from ge_api.services.leaderboard_groups import _exclusion

    group = LeaderboardComparisonGroup(
        group_id=uuid4(), name="All runs", task_ids=[uuid4()]
    )
    evidence = sa.table(
        "evidence",
        sa.column("round_pool", sa.Text),
        sa.column("config", JSONB),
        sa.column("executed_version", sa.Text),
    )
    families = sa.table("families", sa.column("alias", sa.Text))
    statement = _exclusion(evidence, families, group, None, automatic=True)
    assert [outcome.value for _, outcome in statement.whens] == [
        "Run group not selected",
        "Task family not selected",
        "Task version outside range",
    ]
    legacy = _exclusion(evidence, families, group, None)
    assert [outcome.value for _, outcome in legacy.whens] == [
        "Run group not selected",
        "Task family not selected",
        "Task version outside range",
        "Harness not allowed",
        "Harness version not allowed",
        "Model not allowed",
    ]


def test_workflow_descriptor_extracts_roles_labels_steps_from_rows() -> None:
    """Stored row facets populate roles, label keys and steps."""
    fixture = _fixture()
    descriptor = workflow_descriptor([], fixture["rows"])
    assert descriptor.roles == ["builder", "orchestrator"]
    assert descriptor.label_keys == ["rung"]
    assert descriptor.steps == ["build", "plan"]
    assert descriptor.counts == {"single": 1, "team": 3, "unresolved": 1}


def test_team_schema_forbids_extra_fields() -> None:
    """The sanitized DTO refuses private extras at validation time."""
    with pytest.raises(ValidationError):
        LeaderboardTeamSeatRead.model_validate(
            {"name": "lead", "startup_error": "secret"}
        )
    assert LeaderboardWorkflowsRead().counts == {}
    assert LeaderboardTeamRead().label == ""


@pytest.mark.asyncio
async def test_attach_workflows_sets_descriptor_once() -> None:
    """A page with a descriptor is not rewritten."""
    from ge_api.schemas import BenchmarkLeaderboardPage

    page = BenchmarkLeaderboardPage(
        items=[],
        total=0,
        limit=50,
        offset=0,
        benchmark_id=uuid4(),
        revision="r",
        revisions=[],
        incomplete=[],
        unresolved_group_ids=[],
    )
    session = _Session([(("team-harness",), False)])
    await attach_workflows(cast(Any, session), page, benchmark_id=page.benchmark_id)
    assert page.workflows is not None
    assert page.workflows.modes == ["team"]
    before = page.workflows
    await attach_workflows(cast(Any, session), page, benchmark_id=page.benchmark_id)
    assert page.workflows is before
    assert len(session.statements) == 1


def test_dataset_workflow_flags_are_read_once_outside_the_page_query() -> None:
    """One single-row query builds flags without array_agg over tag arrays."""
    import asyncio

    from sqlalchemy.dialects import postgresql

    from ge_api.services.stored_dataset_rounds import _stored_workflow_inputs

    class _Capture:
        def __init__(self) -> None:
            self.statements: list[Any] = []

        async def scalar(self, statement: Any) -> Any:
            self.statements.append(statement)
            return {
                "flags": {"team": True, "single": False, "multi": False},
                "rows": [
                    {"competitor_kind": "team", "team": None, "step_scores": None}
                ],
            }

    session = _Capture()
    flags, rows = asyncio.run(
        _stored_workflow_inputs(cast(Any, session), uuid4(), [uuid4()])
    )
    sql = str(session.statements[0].compile(dialect=postgresql.dialect()))
    assert "bool_or(" in sql
    assert "array_agg(DISTINCT tasks.tags)" not in sql
    assert "public_row" in sql
    assert "stored_round_page" not in sql
    assert workflow_descriptor(flags, rows).modes == ["team"]
    assert workflow_descriptor(flags, rows).counts["team"] == 1


def test_safe_text_rejects_windows_paths_and_keeps_plain_text() -> None:
    """The sanitizer filters a normal Windows path but keeps ordinary model text."""
    from ge_api.services.leaderboard_workflows import _safe_text

    assert _safe_text(r"C:\Users\bob\key") is None
    assert _safe_text("gpt-5") == "gpt-5"


@pytest.mark.asyncio
async def test_automatic_group_is_persisted_and_reused_by_the_rebuild(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rebuild stores the automatic group row once for Zero and owner joins."""
    from ge_api.services import analyze_stats

    dataset_id = uuid4()
    task: Any = SimpleNamespace(
        task_id=uuid4(),
        version=1,
        org="org",
        name="team-task",
        tags=["team-harness"],
        runtime_has_explicit_steps=False,
    )

    async def members(*_args: object, **_kwargs: object) -> list[Any]:
        return [task]

    monkeypatch.setattr(dataset_groups, "_members", members)

    class _AutoSession:
        """A session double holding the persisted group rows in memory."""

        def __init__(self) -> None:
            self.rows: list[Any] = []
            self.added: list[Any] = []
            self.flushes = 0

        async def execute(self, _statement: Any) -> None:
            return None

        async def scalars(self, _statement: Any) -> list[Any]:
            return list(self.rows)

        def add(self, row: Any) -> None:
            self.rows.append(row)
            self.added.append(row)

        async def flush(self) -> None:
            self.flushes += 1

        async def delete(self, row: Any) -> None:
            self.rows.remove(row)

    session = _AutoSession()
    first = await analyze_stats._dataset_groups(cast(Any, session), dataset_id)
    assert [row.group_id for row in first] == [
        dataset_groups.automatic_group_id(dataset_id)
    ]
    assert len(session.added) == 1
    assert session.added[0].system_key == dataset_groups.AUTOMATIC_GROUP_KEY
    second = await analyze_stats._dataset_groups(cast(Any, session), dataset_id)
    assert [row.group_id for row in second] == [
        dataset_groups.automatic_group_id(dataset_id)
    ]
    assert len(session.added) == 1


def test_live_initial_metadata_labels_team_from_config_seats() -> None:
    """Live rows without trial scans still carry a deterministic team label."""
    kind, team, steps = initial_metadata(
        _team_config(
            {"lead": {"cli": "claude", "model": "Opus", "role": "orchestrator"}}
        )
    )
    assert kind == "team"
    assert team is not None and team.label == "Opus/orchestrator"
    assert steps is None


def test_workflow_flags_keep_team_and_multi_step_tags() -> None:
    """A team multi-step task must not be reported as single as well."""
    from ge_api.services.stored_dataset_rounds import _workflow_flags

    team_multi = workflow_descriptor(
        _workflow_flags({"team": True, "single": False, "multi": True})
    )
    assert team_multi.modes == ["team", "multi_step"]
    assert workflow_descriptor(
        _workflow_flags({"team": False, "single": True, "multi": True})
    ).modes == ["single", "multi_step"]
    assert workflow_descriptor(
        _workflow_flags({"team": True, "single": False, "multi": False})
    ).modes == ["team"]


def test_read_dataset_groups_replaces_a_stale_persisted_automatic_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stored automatic row is never served after its members change."""
    import asyncio

    dataset_id = uuid4()
    old_task: Any = SimpleNamespace(
        task_id=uuid4(),
        version=1,
        org="org",
        name="old",
        tags=["team-harness"],
        runtime_has_explicit_steps=False,
    )
    new_task: Any = SimpleNamespace(
        task_id=uuid4(),
        version=1,
        org="org",
        name="new",
        tags=["team-harness"],
        runtime_has_explicit_steps=False,
    )
    stale = dataset_groups.automatic_group_row(dataset_id, [old_task])
    assert stale is not None

    async def rows(*_args: object, **_kwargs: object) -> list[Any]:
        return [stale]

    async def members(*_args: object, **_kwargs: object) -> list[Any]:
        return [new_task]

    async def choices(
        *_args: object, **_kwargs: object
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        return {}, {}

    monkeypatch.setattr(dataset_groups, "_rows", rows)
    monkeypatch.setattr(dataset_groups, "_members", members)
    monkeypatch.setattr(dataset_groups, "observed_harness_choices", choices)

    class _Session:
        async def execute(self, *_args: object, **_kwargs: object) -> Any:
            return []

    read = asyncio.run(
        dataset_groups.read_dataset_groups(
            cast(Any, _Session()),
            dataset_id,
            Principal(user_id="u", role=Role.CONTRIBUTOR),
        )
    )
    assert len(read.groups) == 1
    assert read.groups[0].task_ids == [new_task.task_id]
    assert read.groups[0].editable is False


@pytest.mark.asyncio
async def test_keep_page_recomputes_workflows_after_row_enrichment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Enriched stored rows replace the pre-enrichment descriptor with real facets."""
    from sqlalchemy.ext.asyncio import AsyncSession

    from ge_api.db.tables import AnalyzeGroupStats
    from ge_api.leaderboard_serialization import public_configuration
    from ge_api.schemas import (
        BenchmarkLeaderboardPage,
        BenchmarkLeaderboardRow,
        LeaderboardTeamRead,
        LeaderboardTeamSeatRead,
        LeaderboardWorkflowsRead,
    )
    from ge_api.services import analyze_stats, leaderboard_workflows

    async def fake_enrich(_session: Any, specs: list[Any]) -> list[Any]:
        return [
            (
                "team",
                LeaderboardTeamRead(
                    label="Opus/orchestrator",
                    seats=[
                        LeaderboardTeamSeatRead(
                            name="lead",
                            role="orchestrator",
                            cli="claude",
                            model="Opus",
                        )
                    ],
                ),
                {"plan": 0.5},
            )
            for _ in specs
        ]

    async def store_evidence(*_args: object, **_kwargs: object) -> None:
        return None

    async def scores_state(*_args: object, **_kwargs: object) -> tuple[bool, bool]:
        return False, False

    async def marks_of(*_args: object, **_kwargs: object) -> dict[Any, Any]:
        return {}

    class _FakeSession(AsyncSession):
        def __init__(self) -> None:
            pass

        async def execute(self, *_args: object, **_kwargs: object) -> Any:
            return _Result([(["team-harness"], False)])

    config = public_configuration(
        {**_single_config(), "harness": "team-harness"}, [], levels=()
    )
    row = BenchmarkLeaderboardRow(
        configuration_id="c1",
        configuration=config,
        mean_score=0.5,
        completed_rounds=1,
        task_count=1,
        covered_tasks=1,
        next_round_covered_tasks=1,
        pass_at_k={},
        evidence=[],
    )
    page = BenchmarkLeaderboardPage(
        items=[row],
        total=1,
        limit=50,
        offset=0,
        benchmark_id=uuid4(),
        group_id=uuid4(),
        revision="rev-1",
        revisions=[],
        incomplete=[],
        unresolved_group_ids=[],
        workflows=LeaderboardWorkflowsRead(),
    )
    stored = AnalyzeGroupStats(
        benchmark_id=page.benchmark_id,
        group_id=page.group_id,
        partition_id="",
        board_id=uuid4(),
    )
    monkeypatch.setattr(leaderboard_workflows, "enrich_row_metadata", fake_enrich)
    monkeypatch.setattr(analyze_stats, "store_evidence", store_evidence)
    monkeypatch.setattr(analyze_stats, "scores_state", scores_state)
    monkeypatch.setattr(analyze_stats, "marks_of", marks_of)
    await analyze_stats._keep_page(
        _FakeSession(),
        stored,
        page,
        (page.benchmark_id, page.group_id or uuid4(), ""),
        [],
        [],
        [],
        [uuid4()],
    )
    assert stored.page is not None
    assert stored.page["workflows"]["modes"] == ["team", "multi_step"]
    assert stored.page["workflows"]["counts"]["team"] == 1
    assert stored.page["workflows"]["roles"] == ["orchestrator"]
    assert stored.page["workflows"]["steps"] == ["plan"]


@pytest.mark.asyncio
async def test_mark_dataset_boards_locks_groups_before_the_dataset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A group save and a publish take the two dataset locks in the same order."""
    from ge_api.services import analyze_stats

    order: list[str] = []

    async def lock_groups(*_args: object, **_kwargs: object) -> None:
        order.append("groups")

    async def lock_dataset(*_args: object, **_kwargs: object) -> None:
        order.append("dataset")

    class _Session:
        async def get(self, *_args: object, **_kwargs: object) -> None:
            return None

        async def execute(self, *_args: object, **_kwargs: object) -> None:
            return None

    monkeypatch.setattr(dataset_groups, "lock_dataset_groups", lock_groups)
    monkeypatch.setattr(analyze_stats, "_lock_dataset", lock_dataset)
    await analyze_stats.mark_dataset_boards(cast(Any, _Session()), uuid4(), set())
    assert order == ["groups", "dataset"]
