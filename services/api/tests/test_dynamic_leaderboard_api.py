"""Unit tests for dynamic workflow discovery, sanitized team metadata, and the
automatic dataset Analyze source (PR 07b Part 1)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import CustomBenchmark
from ge_api.schemas import (
    LeaderboardTeamRead,
    LeaderboardTeamSeatRead,
    LeaderboardWorkflowsRead,
)
from ge_api.services import dataset_groups
from ge_api.services.leaderboard_workflows import (
    TaskWorkflowFlag,
    batch_metadata,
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
        """Keep the scripted rows."""
        self._rows = rows

    def all(self) -> list[Any]:
        """The scripted rows."""
        return self._rows


class _Session:
    """A session double answering `execute` from a queue and recording statements."""

    def __init__(self, *answers: list[Any]) -> None:
        """Start with an empty statement log."""
        self.answers = list(answers)
        self.statements: list[Any] = []

    async def execute(self, statement: Any, *_args: object) -> _Result:
        """Record *statement* and return the next queued rows."""
        self.statements.append(statement)
        rows = self.answers.pop(0) if self.answers else []
        return _Result(rows)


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
        load_task_workflow_flags(
            cast(Any, session), CustomBenchmark(benchmark_id=uuid4()), None, [uuid4()]
        )
    )
    assert flags == [TaskWorkflowFlag(("team-harness", "multi-step"), True)]
    sql = str(session.statements[0].compile(dialect=postgresql.dialect()))
    assert "tasks.tags" in sql
    assert "tasks.runtime_has_explicit_steps" in sql
    assert "trial_team_members" not in sql
    assert "tasks.digest" not in sql


def test_configured_seats_expose_public_fields() -> None:
    """Labels and planned effort survive, private and runtime fields stay out."""
    config = _team_config(
        {
            "lead": {"cli": "claude", "model": "Opus", "role": "orchestrator"},
            "dev": {
                "cli": "cursor",
                "model": "Astra",
                "role": "builder",
                "reasoning": "medium",
                "labels": {"rung": "HIGH", "api_key": "secret"},
                "startup_error": "secret",
                "trajectory_path": "/tmp/secret",
                "prompt": "secret",
            },
        }
    )
    [meta] = batch_metadata([config])
    assert meta.competitor_kind == "team"
    team = meta.team
    assert team is not None and team.label
    assert [seat.name for seat in team.seats] == ["dev", "lead"]
    dev, lead = team.seats
    assert dev.role == "builder"
    assert dev.labels == {"rung": "HIGH"}
    assert dev.effective_reasoning == "medium"
    assert lead.drifted is False
    assert meta.step_scores is None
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


def test_twenty_lineup_eleven_seat_team_row_stays_under_three_kib() -> None:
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
    results = batch_metadata(_team_config(lineup) for _ in range(20))
    from datetime import UTC, datetime

    from ge_api.leaderboard_serialization import public_configuration
    from ge_api.schemas import DatasetLeaderboardRow

    for meta in results:
        kind, team = meta.competitor_kind, meta.team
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
    meta = initial_metadata(_single_config())
    assert (meta.competitor_kind, meta.team, meta.step_scores) == ("single", None, None)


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

    monkeypatch.setattr(dataset_groups, "_members", AsyncMock(return_value=[task]))
    monkeypatch.setattr(dataset_groups, "_rows", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        dataset_groups, "observed_harness_choices", AsyncMock(return_value=({}, {}))
    )
    session = MagicMock(
        execute=AsyncMock(return_value=[]),
        scalars=AsyncMock(return_value=[]),
        scalar=AsyncMock(return_value=None),
    )

    read = asyncio.run(
        dataset_groups.read_dataset_groups_to_open(
            session,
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


def test_dataset_workflow_flags_are_read_once_outside_the_page_query() -> None:
    """Single-row projections use the stored part without aggregating public rosters."""
    import sqlalchemy as sa

    from ge_api.services.stored_dataset_rounds import (
        _snapshot_workflows,
        _workflow_columns,
    )

    query = sa.select(*_workflow_columns(uuid4()))
    sql = str(query.compile(dialect=postgresql.dialect()))
    assert "bool_or(" in sql
    assert "array_agg(DISTINCT tasks.tags)" not in sql
    assert "analyze_board_parts" in sql
    assert "stored_dataset_round_rows" not in sql
    assert "stored_round_page" not in sql
    descriptor = _snapshot_workflows(
        {
            "workflow_flags": {"team": True, "single": False, "multi": False},
            "workflows": {"counts": {"team": 1}},
        }
    )
    assert descriptor.modes == ["team"]
    assert descriptor.counts["team"] == 1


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

    monkeypatch.setattr(dataset_groups, "_members", AsyncMock(return_value=[task]))

    class _AutoSession:
        """A session double holding the persisted group rows in memory."""

        def __init__(self) -> None:
            """Start with an empty group store."""
            self.rows: list[Any] = []
            self.added: list[Any] = []
            self.flushes = 0

        async def scalars(self, _statement: Any) -> list[Any]:
            """Read a copy of the stored groups."""
            return list(self.rows)

        def add(self, row: Any) -> None:
            """Keep a new group and record its insertion."""
            self.rows.append(row)
            self.added.append(row)

        async def flush(self) -> None:
            """Count flushed changes."""
            self.flushes += 1

        async def delete(self, row: Any) -> None:
            """Remove the given group."""
            self.rows.remove(row)

    session = _AutoSession()
    first = await analyze_stats._dataset_groups(cast(Any, session), dataset_id)
    assert await dataset_groups.sync_automatic_group(
        cast(Any, session), dataset_id, first
    )
    assert [row.group_id for row in first] == [
        dataset_groups.automatic_group_id(dataset_id)
    ]
    assert len(session.added) == 1
    assert session.added[0].system_key == dataset_groups.AUTOMATIC_GROUP_KEY
    second = await analyze_stats._dataset_groups(cast(Any, session), dataset_id)
    assert not await dataset_groups.sync_automatic_group(
        cast(Any, session), dataset_id, second
    )
    assert [row.group_id for row in second] == [
        dataset_groups.automatic_group_id(dataset_id)
    ]
    assert len(session.added) == 1
    private = SimpleNamespace(kind="custom", system_key=None)
    public = SimpleNamespace(kind="public", system_key=None)
    session.rows.extend([private, public])
    assert await dataset_groups.sync_automatic_group(
        cast(Any, session), dataset_id, list(session.rows)
    )
    assert session.rows == [private, public]
    session.rows.remove(public)
    assert await dataset_groups.sync_automatic_group(
        cast(Any, session), dataset_id, list(session.rows)
    )
    assert session.rows[0] == private
    assert session.rows[1].group_id == first[0].group_id
    assert session.flushes == 3


def test_live_initial_metadata_labels_team_from_config_seats() -> None:
    """Live rows without trial scans still carry a deterministic team label."""
    [meta] = batch_metadata(
        [
            _team_config(
                {"lead": {"cli": "claude", "model": "Opus", "role": "orchestrator"}}
            )
        ]
    )
    assert meta.competitor_kind == "team"
    assert meta.team is not None and meta.team.label == "Opus/orchestrator"
    assert meta.step_scores is None


def test_workflow_modes_match_the_cases_the_page_reads() -> None:
    """`zero-dataset-rounds.test.ts` joins `declared` with the rounds and expects the
    same modes, so the stored page and this descriptor agree."""
    path = Path(__file__).with_name("fixtures") / "workflow_modes.json"
    for case in json.loads(path.read_text()):
        tasks = [SimpleNamespace(**task) for task in case["tasks"]]
        declared = [m for m in workflow_descriptor(tasks).modes if m != "mixed"]
        assert declared == case["declared"], case["name"]
        modes = workflow_descriptor(tasks, case["rounds"]).modes
        assert modes == case["modes"], case["name"]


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

    from selected_reads_support import selected_rows

    monkeypatch.setattr(dataset_groups, "_members", AsyncMock(return_value=[new_task]))
    monkeypatch.setattr(
        dataset_groups, "observed_harness_choices", AsyncMock(return_value=({}, {}))
    )

    class _Session:
        """Return saved groups matching the filter and no additional versions."""

        async def scalars(self, stmt: Any) -> list[Any]:
            """Filter the stale system group as the database would."""
            return [r[0] for r in selected_rows(stmt.order_by(None), [stale])]

        async def execute(self, *_args: object, **_kwargs: object) -> Any:
            """No other task versions are available."""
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
async def test_keep_page_preserves_configured_workflows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stored pages retain the batch label and descriptor computed before slicing."""

    from ge_api.db.tables import AnalyzeGroupStats
    from ge_api.leaderboard_serialization import public_configuration
    from ge_api.schemas import (
        BenchmarkLeaderboardPage,
        BenchmarkLeaderboardRow,
    )
    from ge_api.services import analyze_stats, leaderboard_workflows

    session = MagicMock()
    config = public_configuration(
        _team_config(
            {"lead": {"role": "orchestrator", "cli": "claude", "model": "Opus"}}
        ),
        [],
        levels=(),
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
        workflows=leaderboard_workflows.live_workflows(
            [TaskWorkflowFlag(("team-harness", "multi-step"))], [row]
        ),
    )
    stored = AnalyzeGroupStats(
        benchmark_id=page.benchmark_id,
        group_id=page.group_id,
        partition_id="",
        board_id=uuid4(),
    )
    monkeypatch.setattr(analyze_stats, "store_evidence", AsyncMock())
    monkeypatch.setattr(
        analyze_stats, "scores_state", AsyncMock(return_value=(False, False))
    )
    monkeypatch.setattr(analyze_stats, "marks_of", AsyncMock(return_value={}))
    await analyze_stats._keep_page(
        session,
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
    assert stored.page["workflows"]["steps"] == []
    assert stored.page["items"][0]["team"]["label"] == "Opus/orchestrator"


@pytest.mark.asyncio
async def test_mark_dataset_boards_locks_groups_before_the_dataset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A group save and a publish take the two dataset locks in the same order."""
    from ge_api.services import analyze_stats

    order: list[str] = []

    async def lock_groups(*_args: object, **_kwargs: object) -> None:
        """Record the group lock."""
        order.append("groups")

    async def lock_dataset(*_args: object, **_kwargs: object) -> None:
        """Record the board lock."""
        order.append("dataset")

    session = MagicMock(get=AsyncMock(return_value=None), execute=AsyncMock())

    monkeypatch.setattr(dataset_groups, "lock_dataset_groups", lock_groups)
    monkeypatch.setattr(analyze_stats, "_lock_dataset", lock_dataset)
    await analyze_stats.mark_dataset_boards(session, uuid4(), set())
    assert order == ["groups", "dataset"]


async def test_rebuild_group_read_never_writes_or_locks() -> None:
    """Reading a missing default in a read-only refresh must leave it missing."""
    from custom_benchmarks_unit_support import task
    from selected_reads_support import Reads

    from ge_api.services import analyze_stats

    dataset = uuid4()
    member = task(
        "team", tags=["team-harness"], visibility="benchmark", state="accepted"
    )
    session = Reads({("LeaderboardGroup",): [[]], ("Task",): [[member]]})
    found = await analyze_stats._dataset_groups(cast(Any, session), dataset)
    assert (found, session.added) == ([], [])
    assert ("pg_advisory_xact_lock",) not in session.asked


async def test_public_default_excludes_a_personal_team_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A creator's private member cannot activate a public board."""

    from custom_benchmarks_unit_support import task

    public = task("public", tags=[], visibility="benchmark", state="accepted")
    private = task(
        "private", tags=["team-harness"], visibility="private", state="accepted"
    )

    async def members(
        _session: Any, _dataset: Any, viewer: Principal | None
    ) -> list[Any]:
        """The builder sees just the public member, the creator sees both."""
        return [public] if viewer is None else [public, private]

    monkeypatch.setattr(dataset_groups, "_members", members)
    monkeypatch.setattr(dataset_groups, "_rows", AsyncMock(return_value=[]))
    dataset = uuid4()
    default = await dataset_groups.readable_group(
        cast(Any, _Session()),
        dataset,
        Principal(user_id="owner-1", role=Role.CONTRIBUTOR),
        dataset_groups.automatic_group_id(dataset),
    )
    assert default is None


def test_batch_labels_distinguish_launcher() -> None:
    """Two launchers with identical seats are different competitors."""
    seat = {"cli": "codex", "model": "m", "role": "dev"}
    platform = _team_config({"lead": seat})
    package = _team_config({"lead": seat})
    package["agent_options"]["launcher"] = "package"
    results = batch_metadata([platform, package])
    assert [m.team.label for m in results if m.team] == [
        "m/dev [team]",
        "m/dev [package]",
    ]


def test_long_public_role_and_label_survive_serialization() -> None:
    """Metadata length alone does not indicate a secret."""
    role = "researcher " * 24 + "lead"
    seat = {"cli": "codex", "model": "m", "role": role, "labels": {"discipline": role}}
    team = initial_metadata(_team_config({"lead": seat})).team
    assert team is not None
    assert team.seats[0].role == role
    assert team.seats[0].labels == {"discipline": role}


async def test_custom_group_cannot_claim_automatic_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The public default keeps its identity even before its first rebuild."""

    dataset = uuid4()
    principal = Principal(user_id="u", role=Role.CONTRIBUTOR)
    body = SimpleNamespace(
        kind="custom",
        group=SimpleNamespace(group_id=dataset_groups.automatic_group_id(dataset)),
    )
    session = MagicMock(scalar=AsyncMock(side_effect=[0, None]), flush=AsyncMock())
    for name in ("lock_dataset_groups", "_notify_definition", "_members"):
        monkeypatch.setattr(dataset_groups, name, AsyncMock())
    monkeypatch.setattr(
        dataset_groups,
        "read_dataset_groups",
        AsyncMock(return_value=SimpleNamespace(groups=[], tasks=[])),
    )
    for name in ("_validate", "stored_definition", "_read"):
        monkeypatch.setattr(dataset_groups, name, MagicMock(return_value={}))
    monkeypatch.setattr(
        "ge_api.services.leaderboard_totals.unstore_new_creator", AsyncMock()
    )
    with pytest.raises(dataset_groups.CustomBenchmarkConflict):
        await dataset_groups.create_dataset_group(
            session, dataset, principal, cast(Any, body)
        )


@pytest.mark.parametrize("building", [True, False])
async def test_dataset_group_without_descriptor_omits_workflows(
    monkeypatch: pytest.MonkeyPatch, building: bool
) -> None:
    """Building and older dataset group pages leave discovery to the group list."""
    from custom_benchmarks_unit_support import task

    from ge_api.schemas import BenchmarkLeaderboardPage, LeaderboardComparisonGroup
    from ge_api.services.stored_leaderboard import building_page

    dataset = uuid4()
    member = task("team", tags=["team-harness"])
    other = task("single", tags=[])
    group = LeaderboardComparisonGroup(
        group_id=uuid4(), name="Team", task_ids=[member.task_id]
    )
    stored = building_page(
        BenchmarkLeaderboardPage,
        ("dataset", dataset),
        "missing",
        benchmark_id=dataset,
        group_id=group.group_id,
        limit=10,
        offset=0,
    )
    stored.building = building
    row = SimpleNamespace(kind="public", definition=group.model_dump(mode="json"))
    monkeypatch.setattr(dataset_groups, "readable_group", AsyncMock(return_value=row))
    monkeypatch.setattr(
        dataset_groups, "stored_dataset_page", AsyncMock(return_value=stored)
    )
    monkeypatch.setattr(
        dataset_groups, "_members", AsyncMock(return_value=[member, other])
    )
    page = await dataset_groups.dataset_group_page(
        MagicMock(),
        dataset,
        group.group_id,
        Principal(user_id="u", role=Role.CONTRIBUTOR),
        partition_id=None,
        limit=10,
        offset=0,
    )
    assert page.workflows is None
    assert "workflows" not in page.model_dump()


def test_automatic_group_includes_indexed_versions_below_the_pin() -> None:
    """A task pinned to v4 can contribute earlier runs to All runs."""
    from ge_api.db.tables import Task
    from ge_api.services.leaderboard_groups import saved_groups

    pinned = Task(
        task_id=uuid4(), org="lab", name="review", version=4, tags=["team-harness"]
    )
    row = dataset_groups.automatic_group_row(uuid4(), [pinned])
    assert row is not None
    [group] = saved_groups([row.definition])
    assert (group.task_version_from, group.task_version_to) == (1, 4)


def test_model_workflows_count_each_configured_group_once() -> None:
    """Two version comparisons can share a projected identity, even before any run."""
    from ge_api.db.tables import Task
    from ge_api.leaderboard_model_schemas import (
        LeaderboardModelGroupDefinition,
        LeaderboardModelSettingsWrite,
    )
    from ge_api.services import leaderboard_model_groups as models
    from ge_api.services import leaderboard_workflows

    task = Task(task_id=uuid4(), org="lab", name="review", version=1)
    owner = models.ModelGroupOwner(uuid4(), None, kind="public")
    groups = [
        LeaderboardModelGroupDefinition(
            group_id=uuid4(),
            name=f"Codex {version}",
            model_provider="openai",
            model_name="gpt-5",
            reasoning_effort="high",
            task_version_from=1,
            task_version_to=1,
            harness_versions={"codex": [version]},
        )
        for version in ("1", "2")
    ]
    context = models.ModelGroupContext(owner, MagicMock(), [task], None, groups)
    settings = LeaderboardModelSettingsWrite(
        version="1", task_ids=[task.task_id], groups=groups
    )
    models.validate_model_settings(context, settings)
    rows = models._model_rows(
        groups, [str(task.task_id)], {}, {}, round_group=owner.owner_id
    )
    assert rows[0].configuration_id == rows[1].configuration_id
    assert leaderboard_workflows.live_workflows([task], rows).counts["single"] == 2


@pytest.mark.parametrize("dataset", [False, True], ids=["benchmark", "dataset"])
@pytest.mark.parametrize("rebuilt", [True, False])
async def test_stored_group_keeps_off_page_facets_and_selected_task_modes(
    monkeypatch: pytest.MonkeyPatch, dataset: bool, rebuilt: bool
) -> None:
    """Later windows keep saved facets and leave absent ones unset."""
    from datetime import UTC, datetime

    from custom_benchmarks_unit_support import OWNER, benchmark, task

    from ge_api.db.tables import AnalyzeDatasetStats, AnalyzeGroupStats
    from ge_api.leaderboard_serialization import public_configuration
    from ge_api.schemas import BenchmarkLeaderboardPage, LeaderboardComparisonGroup
    from ge_api.services import custom_benchmark_leaderboard as custom
    from ge_api.services import stored_leaderboard
    from ge_api.services.leaderboard_evidence_parts import split_evidence

    held = benchmark()
    member = task("plan", tags=["multi-step"])
    group = LeaderboardComparisonGroup(
        group_id=uuid4(), name="Plan", task_ids=[member.task_id]
    )
    config = _team_config(
        {"dev": {"role": "builder", "labels": {"rung": "high"}, "model": "m"}}
    )
    rows = [
        dict(
            configuration_id=str(rank),
            configuration=public_configuration(original, [], levels=()),
            rank=rank,
            mean_score=1 / rank,
            completed_rounds=1,
            task_count=1,
            covered_tasks=1,
            next_round_covered_tasks=0,
            pass_at_k={},
            evidence=[],
            **initial_metadata(original).model_dump(),
        )
        for rank, original in enumerate([config, _single_config()], 1)
    ]
    payload = BenchmarkLeaderboardPage.model_validate(
        dict(
            benchmark_id=held.benchmark_id,
            group_id=group.group_id,
            items=rows,
            total=2,
            limit=2,
            offset=0,
            revision="r",
            revisions=[],
            incomplete=[],
            unresolved_group_ids=[],
        )
    ).model_dump(mode="json")
    payload["task_keys"] = [str(member.task_id)]
    if rebuilt:
        payload["workflows"] = workflow_descriptor(
            [member], payload["items"]
        ).model_dump()
    stored = SimpleNamespace(board_id=uuid4(), page_id=uuid4(), page=payload)
    parts = {
        p.part: {"digest": p.digest, "content": p.content}
        for p in split_evidence(payload, stored.page_id)
    }
    current = (payload, datetime.now(UTC), parts)
    session = MagicMock(
        execute=AsyncMock(return_value=MagicMock(one_or_none=lambda: current))
    )
    monkeypatch.setattr(stored_leaderboard, "marks_of", AsyncMock(return_value={}))
    result = await stored_leaderboard.answer_from_store(
        session,
        stored,
        True,
        BenchmarkLeaderboardPage,
        ("dataset" if dataset else "benchmark", held.benchmark_id),
        (False, False),
        sort=(),
        offset=1,
        limit=1,
        table=AnalyzeDatasetStats if dataset else AnalyzeGroupStats,
    )
    if dataset:
        row = SimpleNamespace(kind="public", definition=group.model_dump(mode="json"))
        monkeypatch.setattr(
            dataset_groups, "readable_group", AsyncMock(return_value=row)
        )
        monkeypatch.setattr(
            dataset_groups, "stored_dataset_page", AsyncMock(return_value=result)
        )
        monkeypatch.setattr(
            dataset_groups, "_members", AsyncMock(return_value=[member])
        )
        page = await dataset_groups.dataset_group_page(
            session,
            held.benchmark_id,
            group.group_id,
            OWNER,
            partition_id=None,
            offset=1,
            limit=1,
        )
    else:
        monkeypatch.setattr(
            custom, "stored_leaderboard_page", AsyncMock(return_value=result)
        )
        page = await custom.read_leaderboard(
            cast(Any, _Session([(member.tags, False)])),
            held,
            OWNER,
            revision=None,
            group_id=group.group_id,
            offset=1,
            limit=1,
        )
    assert [row.configuration_id for row in page.items] == ["2"]
    if not rebuilt:
        assert page.workflows is None
        assert "workflows" not in page.model_dump()
        return
    assert page.workflows is not None
    assert page.workflows.counts == {"single": 1, "team": 1, "unresolved": 0}
    assert page.workflows.roles == ["builder"]
    assert page.workflows.label_keys == ["rung"]
    assert page.workflows.modes == ["single", "team", "multi_step", "mixed"]


@pytest.mark.parametrize("marker", ["ghp_" + "a" * 36, "AKIA" + "A" * 16])
def test_team_display_rejects_credential_shapes(marker: str) -> None:
    """A credential embedded in a display field cannot become a public facet."""
    plan = {
        "cli": "codex",
        "model": "m",
        "role": f"lead {marker}",
        "labels": {"rung": "high", marker: "value", "project": marker},
    }
    [meta] = batch_metadata([_team_config({"dev": plan})])
    assert meta.team is not None
    assert marker not in meta.team.model_dump_json()
    assert meta.team.seats[0].labels == {"rung": "high"}


def test_configured_roster_does_not_invent_member_metadata() -> None:
    """Role and label enrichment adds display fields outside the lineup identity."""
    from ge_api.services.evaluation_config import team_lineup
    from ge_api.services.evaluation_config_lineage import team_seat_config_map

    member = SimpleNamespace(
        seat_name="dev",
        cli="codex",
        model="m",
        reasoning="high",
        harness_version="1",
        grant=None,
        is_scripted=False,
        options={},
        role="builder",
        labels={"rung": "high"},
    )
    plan = team_seat_config_map([cast(Any, member)])
    assert "role" not in plan["dev"] and "labels" not in plan["dev"]
    supplied = {"dev": dict(plan["dev"], role=member.role, labels=member.labels)}
    normalized = team_lineup(supplied)
    assert normalized is not None and normalized == team_lineup(plan)
    configured, enriched = batch_metadata(
        [_team_config(normalized[0]), _team_config(supplied)]
    )
    assert configured.team is not None and configured.team.label == "m"
    assert configured.team.seats[0].role is None and not configured.team.seats[0].labels
    assert enriched.team is not None and enriched.team.label == "m/builder"
    assert enriched.team.seats[0].labels == {"rung": "high"}


@pytest.mark.parametrize("reader", [True, False])
@pytest.mark.parametrize("rebuilt", [True, False])
@pytest.mark.parametrize("team_row", [True, False])
async def test_model_page_scopes_stored_modes_to_visible_versions(
    monkeypatch: pytest.MonkeyPatch, reader: bool, rebuilt: bool, team_row: bool
) -> None:
    """An owner's older team task cannot add a mode for an ordinary reader."""
    from custom_benchmarks_unit_support import OWNER, benchmark, task

    from ge_api.leaderboard_model_schemas import LeaderboardModelPage
    from ge_api.services import leaderboard_model_groups as models

    held = benchmark()
    viewer = Principal(user_id="reader", role=Role.CONTRIBUTOR) if reader else OWNER
    current = task("test", version=2, tags=[])
    earlier = task("test", version=1, tags=["team-harness", "multi-step"])
    descriptor = LeaderboardWorkflowsRead(
        modes=["single", "team", "multi_step", "mixed"],
        counts={"single": int(not team_row), "team": int(team_row), "unresolved": 0},
        roles=["lead"] if team_row else [],
        label_keys=["rung"] if team_row else [],
        steps=[] if team_row else ["compile"],
    )
    stored = LeaderboardModelPage(
        benchmark_id=held.benchmark_id,
        items=[],
        incomplete=[],
        total=1,
        limit=1,
        offset=1,
        revision="r",
        revisions=[],
        unresolved_group_ids=[],
        workflows=descriptor.model_copy(deep=True) if rebuilt else None,
    )
    context = models.ModelGroupContext(
        models.ModelGroupOwner(held.benchmark_id, viewer, held),
        MagicMock(),
        [current] if reader else [current, earlier],
        cast(Any, SimpleNamespace(definition={"task_ids": [str(current.task_id)]})),
        [],
    )
    monkeypatch.setattr(models, "_stored_model_page", AsyncMock(return_value=stored))
    page = await models.model_group_page(MagicMock(), context, offset=1, limit=1)
    if reader:
        descriptor.modes = (
            ["single", "team", "mixed"] if team_row else ["single", "multi_step"]
        )
    assert page.workflows == (descriptor if rebuilt else None)
