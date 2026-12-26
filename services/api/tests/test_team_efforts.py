"""STA-1591: a team's reasoning is its agents' own, never the harness's default."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import JobSubmission, Trial
from ge_api.schemas import RunRead
from ge_api.services import completed_rounds, results, run_list_rows, runs
from ge_api.services.effective_effort import (
    TEAM_SEATS,
    effective_effort,
    team_effort_label,
    team_levels,
)
from ge_api.services.evaluation_config import (
    PROVIDER_DEFAULT,
    has_own_effort,
    reasoning_effort_kwarg,
)
from ge_cli_core.models.model_providers import MODEL_PROVIDERS, effort_log_field
from ge_cli_core.team import TEAM_HARNESS
from ge_core.harbor.launch_options import user_facing_launch_options
from ge_core.harbor.provider_support import PINNED_HARNESS_PROVIDER_SUPPORT

#: One agent each: its planned harness and effort, then those it ran at.
RAN, PLANNED = ["claude", "xhigh", "claude", "high"], ["codex", "max", None, None]
UNSET, UNKNOWN = ["pi", None, None, None], [None, None, None, None]
SCRIPT = ["script", None, None, None]


@pytest.mark.parametrize(
    ("seats", "levels", "label"),
    [
        ([RAN, PLANNED], ["high", "max"], "Mixed (high, max)"),
        ([PLANNED, PLANNED], ["max"], "max"),
        ([UNSET, UNSET], [PROVIDER_DEFAULT], "default effort"),
        ([UNSET, PLANNED], [PROVIDER_DEFAULT, "max"], "Mixed (default effort, max)"),
        ([[None, None, "codex", "low"]], ["low"], "low"),
        ([["pi", "off", None, None], PLANNED], ["off", "max"], "Mixed (max, off)"),
        ([["pi", None, "pi", "off"], PLANNED], ["off", "max"], "Mixed (max, off)"),
        ([[None, None, "pi", "off"], PLANNED], ["off", "max"], "Mixed (max, off)"),
        ([["pi", "high", None, "off"]], ["off"], "off"),
        ([["codex", "high", "pi", "off"]], ["off"], "off"),
        ([["codex", "off", None, None]], [], None),
        ([UNKNOWN, SCRIPT], [], None),
        ([["codex", "sk-secret", None, None]], [], None),
        ([["codex", "high", "codex", "sk-secret"]], ["high"], "high"),
        ([["codex", None, "codex", "sk-secret"]], [PROVIDER_DEFAULT], "default effort"),
        (
            [["claude", "max", "claude", "high, low"]],
            ["high", "low"],
            "Mixed (high, low)",
        ),
        (None, [], None),
    ],
    ids=[
        "ran before planned",
        "one level",
        "nobody set one",
        "one agent unset",
        "ran with no plan",
        "planned at its own CLI's level",
        "ran at its own CLI's level, with none planned",
        "ran at its own CLI's level, with no plan",
        "ran at its planned CLI's level",
        "ran at the level of another CLI than planned",
        "a level its CLI does not have",
        "no plan, or a script",
        "a value that is no level",
        "ran at a value that is no level",
        "ran at no level, with none planned",
        "ran at two levels",
        "no agents",
    ],
)
def test_a_teams_levels_are_its_agents(
    seats: Any, levels: list[str], label: str | None
) -> None:
    """Each agent counts as it ran, else as planned; only an unset one is a default."""
    assert team_levels(seats, None) == levels
    assert team_effort_label(levels) == label


def _offered() -> list[tuple[str, str]]:
    """Each harness that runs a model, with every level it offers and one all share."""
    return [
        (harness, level)
        for harness in sorted(filter(has_own_effort, PINNED_HARNESS_PROVIDER_SUPPORT))
        for level in sorted(
            {"high"}
            | {
                str(choice)
                for option in user_facing_launch_options(harness)
                if option.name == reasoning_effort_kwarg(harness)
                for choice in option.choices
            }
        )
    ]


@pytest.mark.parametrize(("harness", "level"), _offered())
def test_a_team_of_one_shows_what_its_harness_shows_alone(
    harness: str, level: str
) -> None:
    """Whether the plan, the agent's record or only its logs name the level."""
    agent = {"name": harness, "kwargs": {reasoning_effort_kwarg(harness): level}}
    assert runs.config_reasoning_efforts({"agents": [agent]}) == [level]
    assert team_levels([[harness, level, None, None]], None) == [level]
    assert team_levels([[None, None, harness, level]], None) == [level]
    assert runs._trial_reasoning_efforts(
        harness=TEAM_HARNESS, retained=[level], kwargs=None, seats=None
    ) == (level,)


def _logs() -> list[tuple[str, str]]:
    """Each CLI that states its level in its session log, with every field it uses."""
    return [
        (str(row.harness), field)
        for row in MODEL_PROVIDERS.values()
        for field in row.effort_log_fields
    ]


def _read(
    root: Path, runner: str, agents: dict[str, tuple[str, str | None, list[Any]]]
) -> Any:
    """Read back a trial that *runner* ran, as ingest does. Each folder's agent has its
    CLI, the level its launcher passed on, and its session log's lines."""
    trial = root / "t1"
    seats = {
        Path(folder).name: {"cli": cli, "exit": 0, "reasoning": passed}
        for folder, (cli, passed, _) in agents.items()
    }
    files: dict[str, Any] = {
        "result.json": {
            "id": str(uuid4()),
            "agent_info": {"name": runner, "version": "1"},
            "verifier_environment_mode": "shared",
            "verifier_result": {"rewards": {"reward": 1}},
        },
        **(
            {"agent/hub/lifecycle.json": {"seats": seats}}
            if "agent" not in agents
            else {}
        ),
    }
    for folder, (cli, _, _) in agents.items():
        files[f"{folder}/trajectory.json"] = {"agent": {"name": cli}, "steps": []}
    for path, document in files.items():
        (trial / path).parent.mkdir(parents=True, exist_ok=True)
        (trial / path).write_text(json.dumps(document))
    for folder, (_, _, lines) in agents.items():
        log = trial / folder / "sessions" / "one.jsonl"
        log.parent.mkdir(parents=True)
        log.write_text("".join(json.dumps(line) + "\n" for line in lines))
    [read] = results._read_trial_results(root).candidates
    return read.evidence


def _stating(field: str, levels: list[str]) -> list[dict[str, Any]]:
    """A log that states each of *levels* in turn, where the registry says it does."""
    kind, path = effort_log_field(field)
    lines = []
    for level in levels:
        line: Any = level
        for key in reversed(path):
            line = {key: line}
        lines.append({"type": kind, **line})
    return lines


@pytest.mark.parametrize("levels", [["high"], ["high", "low"]], ids=["one", "two"])
@pytest.mark.parametrize("planned", [None, "medium"], ids=["unset", "planned"])
@pytest.mark.parametrize(("cli", "field"), _logs())
def test_a_team_of_one_shows_what_its_clis_own_log_shows_alone(
    tmp_path: Path, cli: str, field: str, planned: str | None, levels: list[str]
) -> None:
    """What the log says an agent ran at comes before its plan and what its launcher
    passed on, for every CLI that logs a level."""
    lines = _stating(field, levels)
    alone = _read(tmp_path / "alone", cli, {"agent": (cli, None, lines)})
    shown = runs._trial_reasoning_efforts(
        harness=cli, retained=list(alone.reasoning_efforts), kwargs=None, seats=None
    )
    assert shown == tuple(levels)

    team = _read(tmp_path / "team", TEAM_HARNESS, {"agent/lead": (cli, planned, lines)})
    [lead] = team.team_members
    row = [cli, planned, lead.observed_cli, lead.observed_reasoning]
    retained = list(team.reasoning_efforts)
    assert lead.observed_reasoning == ", ".join(levels)
    assert (
        runs._trial_reasoning_efforts(
            harness=TEAM_HARNESS, retained=retained, kwargs=None, seats=[row]
        )
        == shown
    )
    assert team_effort_label(team_levels([row], retained)) == effective_effort(
        PROVIDER_DEFAULT, shown
    )


def test_each_agent_gets_the_level_of_its_own_log(tmp_path: Path) -> None:
    """One agent's level is never read as another's on its CLI; the trial has all."""
    field = "turn_context:payload.effort"
    team = _read(
        tmp_path,
        TEAM_HARNESS,
        {
            "agent/lowered": ("codex", "xhigh", _stating(field, ["high"])),
            "agent/silent": ("codex", None, [{"type": "turn_context", "payload": {}}]),
            "agent/passed": ("codex", "low", []),
            "agent/raised": ("codex", "high", _stating(field, ["xhigh"])),
        },
    )
    ran = {seat.seat_name: seat.observed_reasoning for seat in team.team_members}
    assert ran == {
        "lowered": "high",
        "passed": "low",
        "raised": "xhigh",
        "silent": None,
    }
    assert team.reasoning_efforts == ("high", "xhigh")


@pytest.mark.parametrize(
    ("harness", "seats", "retained", "shown"),
    [
        (TEAM_HARNESS, [RAN, PLANNED], ["low"], ("high", "max")),
        (TEAM_HARNESS, None, ["low"], ("low",)),
        (TEAM_HARNESS, None, ["off", "high"], ("off", "high")),
        (TEAM_HARNESS, [UNSET, PLANNED], ["max", "medium"], ("max", "medium")),
        (TEAM_HARNESS, [UNSET, PLANNED], ["max"], (PROVIDER_DEFAULT, "max")),
        (TEAM_HARNESS, [UNKNOWN], ["medium"], ("medium",)),
        ("pi", None, ["off"], ("off",)),
        ("codex", None, ["off", "high"], ("high",)),
        (TEAM_HARNESS, [UNKNOWN], None, ()),
        ("nop", None, None, ()),
        ("oracle", None, None, ()),
        ("codex", None, None, (PROVIDER_DEFAULT,)),
        ("codex", None, ["low"], ("low",)),
    ],
)
def test_a_trial_shows_a_default_only_where_one_agent_could_have_named_it(
    harness: str, seats: Any, retained: Any, shown: tuple[str, ...]
) -> None:
    """A team with nothing known and a control run show none. A logged level that no
    agent accounts for is what one ran at whose row, stored earlier, only says unset."""
    assert (
        runs._trial_reasoning_efforts(
            harness=harness, retained=retained, kwargs=None, seats=seats
        )
        == shown
    )


@pytest.mark.parametrize(
    ("harness", "shown"),
    [(TEAM_HARNESS, []), ("nop", []), ("codex", [PROVIDER_DEFAULT])],
)
def test_a_run_with_no_trial_yet_claims_no_default_for_a_team(
    harness: str, shown: list[str]
) -> None:
    """The one entry a team's job names is the harness, which has no effort."""
    assert runs.config_reasoning_efforts({"agents": [{"name": harness}]}) == shown


def test_a_run_row_stored_with_the_harness_default_is_asked_again() -> None:
    """Rows of version 10 hold a team's old default, and the read model did not move."""
    stored = run_list_rows.canonical_run_group_digest(
        [
            10,
            run_list_rows.without_prose(RunRead.model_json_schema()),
            run_list_rows.without_prose(runs.RunOwnerPart.model_json_schema()),
        ]
    )
    assert stored != run_list_rows.SHAPE


def test_the_agents_are_read_in_order_by_the_trial_beside_them() -> None:
    """The read names the four columns in the order `team_levels` takes them, and stays
    tied to the outer trial."""
    sql = str(
        sa.select(Trial.trial_id, TEAM_SEATS).compile(dialect=postgresql.dialect())
    )
    built = sql[sql.index("jsonb_build_array(") : sql.index("ORDER BY")]
    columns = ("planned_cli", "planned_reasoning", "observed_cli", "observed_reasoning")
    places = [built.index(f"trial_team_members.{column}") for column in columns]
    assert places == sorted(places)
    assert "trial_team_members.trial_id = trials.trial_id" in sql
    assert sql.count("FROM trials") == 1


async def test_the_runs_list_shows_the_efforts_its_teams_agents_have(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stored team run lists its agents' levels, and none when nothing is known."""
    job_id, known, unknown = uuid4(), uuid4(), uuid4()
    empty = (None,) * 3

    def trial(trial_id: Any, seats: Any) -> tuple[Any, ...]:
        """One trial row as the page's evidence read selects it."""
        head = (job_id, trial_id, None, TEAM_HARNESS, None, None, seats, True, 1, True)
        return (*head, *empty)

    async def shown(row: tuple[Any, ...]) -> Any:
        """The levels the page keeps for the run of this one trial."""
        results = iter([SimpleNamespace(all=MagicMock(return_value=[row])), [], [], []])
        session = SimpleNamespace(
            execute=AsyncMock(side_effect=lambda _statement: next(results)),
            scalars=AsyncMock(
                return_value=SimpleNamespace(all=MagicMock(return_value=[row[1]]))
            ),
        )
        config = {"agents": [{"name": TEAM_HARNESS}]}
        job = JobSubmission(job_id=job_id, harbor_job_config=config, status="succeeded")
        seed = runs.RunRowSeed(
            job=job, stats=None, task=None, dataset=None, best_reward=None
        )
        [read] = await runs._hydrate_run_rows(
            cast(Any, session), [seed], None, all_trials=True
        )
        return read.reasoning_efforts

    for name in (
        "retained_trial_cost_totals",
        "trial_grade_summaries",
        "run_preferences",
    ):
        monkeypatch.setattr(runs, name, AsyncMock(return_value={}))
    assert await shown(trial(known, [RAN, PLANNED])) == ("high", "max")
    assert await shown(trial(unknown, None)) == ()


async def test_a_teams_levels_move_with_its_trials_configuration_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A re-keyed team keeps its agents' levels, and any other harness its log's."""
    rows: list[Any] = [
        (uuid4(), {}, "old", None, [RAN, PLANNED]),
        (uuid4(), {}, "old", ["low"], None),
        (uuid4(), {}, "old", ["max", "medium"], [UNSET, PLANNED]),
        (uuid4(), {}, "old", None, None),
    ]
    found = SimpleNamespace(tuples=MagicMock(return_value=rows))
    session = AsyncMock()
    session.execute.side_effect = [found, *(AsyncMock() for _ in range(8))]
    stored = AsyncMock(return_value=False)
    monkeypatch.setattr(completed_rounds, "record_observed_efforts", stored)
    monkeypatch.setattr(completed_rounds, "round_identity_digest", lambda _: "new")
    monkeypatch.setattr(completed_rounds, "notify_leaderboard_pages", AsyncMock())
    monkeypatch.setattr(
        completed_rounds, "database_now", AsyncMock(return_value=datetime.now(UTC))
    )
    assert await completed_rounds._rekey_recent_trials(session) == (4, 4)
    moved = [call.args[1:] for call in stored.await_args_list]
    assert moved == [
        ("new", ["high", "max"]),
        ("new", ["low"]),
        ("new", ["max", "medium"]),
    ]
