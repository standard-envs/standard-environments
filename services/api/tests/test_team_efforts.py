"""STA-1591: a team's reasoning is its agents' own, never the harness's default."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import JobSubmission, Trial
from ge_api.schemas import RunRead
from ge_api.services import completed_rounds, run_list_rows, runs
from ge_api.services.effective_effort import (
    TEAM_SEATS,
    team_effort_label,
    team_levels,
)
from ge_api.services.evaluation_config import (
    PROVIDER_DEFAULT,
    has_own_effort,
    reasoning_effort_kwarg,
)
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
        "no agents",
    ],
)
def test_a_teams_levels_are_its_agents(
    seats: Any, levels: list[str], label: str | None
) -> None:
    """Each agent counts as it ran, else as planned; only an unset one is a default."""
    assert team_levels(seats) == levels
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
    assert team_levels([[harness, level, None, None]]) == [level]
    assert team_levels([[None, None, harness, level]]) == [level]
    assert runs._trial_reasoning_efforts(
        harness=TEAM_HARNESS, retained=[level], kwargs=None, seats=None
    ) == (level,)


@pytest.mark.parametrize(
    ("harness", "seats", "retained", "shown"),
    [
        (TEAM_HARNESS, [RAN, PLANNED], ["low"], ("high", "max")),
        (TEAM_HARNESS, None, ["low"], ("low",)),
        (TEAM_HARNESS, None, ["off", "high"], ("off", "high")),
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
    """A team with nothing known and a control run with no model show no level; any
    other harness reads as before."""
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
    ]
    found = SimpleNamespace(tuples=MagicMock(return_value=rows))
    session = AsyncMock()
    session.execute.side_effect = [found, *(AsyncMock() for _ in range(4))]
    stored = AsyncMock(return_value=False)
    monkeypatch.setattr(completed_rounds, "record_observed_efforts", stored)
    monkeypatch.setattr(completed_rounds, "round_identity_digest", lambda _: "new")
    monkeypatch.setattr(completed_rounds, "notify_leaderboard_pages", AsyncMock())
    monkeypatch.setattr(
        completed_rounds, "database_now", AsyncMock(return_value=datetime.now(UTC))
    )
    assert await completed_rounds._rekey_recent_trials(session) == (2, 2)
    moved = [call.args[1:] for call in stored.await_args_list]
    assert moved == [("new", ["high", "max"]), ("new", ["low"])]
