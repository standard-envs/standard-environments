"""The seats of a run's steps, and what its hub logs and sessions say of them
(STA-1839-C)."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from actor_metrics_support import (
    COST,
    DEV_BUILD,
    DEV_CHECK,
    FINISHED,
    LEAD,
    LISTED,
    SavedRun,
    _clock,
    _extract,
    _hub_call,
    _limit,
    _one_seat,
    _picked,
    _sealed,
    _steps,
    _team_files,
    _tokens,
    _trace,
    _turn,
    _usage,
    _write,
)
from actor_metrics_support import no_bundled_prices as no_bundled_prices
from actor_metrics_support import prepare as prepare
from actor_metrics_support import read as read
from test_session_ttft import ANTIGRAVITY, CODEX, GROK, _codex, _grok, _stored

from ge_api.db.tables import (
    JobGatewayRoute,
)
from ge_api.services import (
    actor_metrics,
    trace_metrics,
)
from ge_api.services.actor_metrics import ActorPass
from ge_api.services.actor_parts import actor_rows
from ge_api.services.retained_metrics import estimate_retained_cost
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts, StoredTree
from ge_core.harbor.team_evidence import step_records
from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY


def _span(start: int, end: int) -> dict[str, str]:
    """A Harbor `TimingInfo`."""
    return {"started_at": _clock(start), "finished_at": _clock(end)}


def _payload() -> dict[str, Any]:
    """Harbor's result of a two-step team run."""
    return {
        "step_results": [
            {
                "step_name": "build",
                "agent_execution": _span(0, 80),
                "verifier": _span(81, 90),
                "agent_result": {
                    "n_input_tokens": 3400,
                    "n_cache_tokens": 1400,
                    "n_output_tokens": 140,
                    "cost_usd": 0.78,
                },
            },
            {
                "step_name": "check",
                "agent_execution": _span(95, 125),
                "agent_result": {},
            },
        ]
    }


def _two_step_files() -> dict[str, Any]:
    """Two seats that both worked in each of the two steps of `_payload`."""
    return {
        "steps/build/agent/lead/trajectory.json": LEAD,
        "steps/build/agent/dev/trajectory.json": DEV_BUILD,
        "steps/check/agent/lead/trajectory.json": _trace(
            "claude-code", "claude-haiku-5-5", _turn(96, metrics=_usage(50, 5))
        ),
        "steps/check/agent/dev/trajectory.json": DEV_CHECK,
    }


async def test_a_seat_over_two_steps_is_the_sum_of_its_steps(
    prepare: Callable[..., Any], read: Counter[str], tmp_path: Path
) -> None:
    """A team of several steps keeps a row for each step, each seat of a step and each
    seat of the trial, from one read of every trace."""
    _write(tmp_path / "trial", _two_step_files())
    run = SavedRun(_payload(), seats=("dev", "lead"))
    await prepare(run)
    rows = run.actor_rows
    assert {key: row["kind"] for key, row in rows.items()} == {
        ("build", ""): "phase",
        ("check", ""): "phase",
        ("build", "dev"): "step_seat",
        ("build", "lead"): "step_seat",
        ("check", "dev"): "step_seat",
        ("check", "lead"): "step_seat",
        ("", "dev"): "seat",
        ("", "lead"): "seat",
    }
    assert {row["status"] for row in rows.values()} == {"available"}

    shown = ("turns", "n_input_tokens", "n_output_tokens", "agent_seconds")
    assert _picked(rows[("build", "dev")], *shown) == (2, 400, 40, 30)
    assert _picked(rows[("check", "dev")], *shown) == (1, 700, 7, None)
    # One turn has no length, so the working time of both steps is not known.
    assert _picked(rows[("", "dev")], *shown) == (3, 1100, 47, None)
    # 700 x $2 + 7 x $10, each per million, beside the 0.75 that the CLI recorded.
    checked = pytest.approx(0.00147)
    assert _picked(rows[("build", "dev")], *COST) == (0.75, None, 2, 2)
    assert _picked(rows[("check", "dev")], *COST) == (None, checked, 1, 1)
    both = pytest.approx(0.75147)
    assert _picked(rows[("", "dev")], *COST) == (None, both, 3, 3)
    assert rows[("", "dev")]["cost_source"] == "measured+openrouter"

    merged = rows[("", "dev")]["document"]
    assert merged["tool_classes"]["run"] == rows[("", "dev")]["tool_calls"] == 1
    assert not any("trace_steps" in row["document"] for row in rows.values())

    # Harbor's own figures of a step, else its seats'.
    build, check = rows[("build", "")], rows[("check", "")]
    assert _picked(build, "n_input_tokens", *COST) == (3400, 0.78, None, 4, 4)
    assert _picked(build, "agent_seconds", "wall_seconds") == (80, 90)
    assert _picked(check, "turns", "n_input_tokens") == (2, 750)
    assert max(read.values()) == 1


async def test_a_seat_with_an_unreadable_step_has_no_total(
    prepare: Callable[..., Any], tmp_path: Path
) -> None:
    """One step's figures would pass for the whole seat's, so its row has none, with
    what the other step cost kept as a part of an unknown sum."""
    files = {
        **_two_step_files(),
        "steps/check/agent/dev/trajectory.json": b"{",
        "agent/dev/trajectory.json": DEV_CHECK,
    }
    _write(tmp_path / "trial", files)
    run = SavedRun(_payload(), seats=("dev", "lead"))
    await prepare(run)
    rows = run.actor_rows
    shown = ("status", "turns", "n_input_tokens", *COST)
    assert _picked(rows[("", "dev")], *shown) == ("unavailable", *[None] * 6)
    known = rows[("", "dev")]["document"]["metrics"]["known_cost_usd"]
    assert (known["value"], known["covered"], known["eligible"]) == (0.75, 2, 3)
    assert _picked(rows[("check", "dev")], *shown) == ("unavailable", *[None] * 6)
    assert _picked(rows[("build", "dev")], *shown[:3]) == ("available", 2, 400)
    # Its step has no whole either, and the other seat keeps its own.
    assert _picked(rows[("check", "")], *shown[:3]) == ("unavailable", None, None)
    assert _picked(rows[("", "lead")], *shown[:3]) == ("available", 3, 3050)


async def test_a_step_whose_files_are_gone_keeps_harbors_figures(
    prepare: Callable[..., Any], tmp_path: Path
) -> None:
    """A step's row is made of its record, whatever is left of its folder."""
    _write(tmp_path / "trial", {"agent/note.txt": b""})
    for seats in ((), ("dev", "lead")):
        run = SavedRun(_payload(), seats=seats)
        await prepare(run)
        build = run.actor_rows[("build", "")]
        assert _picked(build, "status", "turns", "n_input_tokens", *COST) == (
            "unavailable",
            None,
            3400,
            0.78,
            None,
            None,
            None,
        )
        assert _picked(build, "agent_seconds", "wall_seconds") == (80, 90)
        assert ("check", "") in run.actor_rows


@pytest.mark.parametrize("evidence", ["declared", "roster"])
async def test_a_team_steps_lead_trace_is_not_shown_as_the_whole_step(
    prepare: Callable[..., Any], tmp_path: Path, evidence: str
) -> None:
    """Seats can leave no trace of their own: the step's result names them, or only the
    trial's roster does, as when the step's hub alone was kept."""
    lead = {"steps/build/agent/trajectory.json": LEAD}
    _write(tmp_path / "trial", {**lead, **_one_seat("dev", DEV_CHECK)})
    result: dict[str, Any] = {}
    if evidence == "declared":
        result = {"metadata": {"team": {"seats": {"dev": {}, "lead": {}}}}}
    record = {"step_name": "build", "agent_result": result}
    seats = ("dev", "lead") if evidence == "roster" else ()
    run = SavedRun({"step_results": [record]}, seats=seats)
    await prepare(run)
    build = run.actor_rows[("build", "")]
    shown = _picked(build, "status", "turns", "n_input_tokens", *COST)
    assert shown == ("unavailable", None, None, None, None, None, None)
    # As `parse_team_evidence`: the trial's own folder counts when no step names a seat.
    assert (("", "dev") in run.actor_rows) == (evidence == "roster")


async def test_a_steps_estimated_cost_is_not_stored_as_measured(
    prepare: Callable[..., Any], tmp_path: Path
) -> None:
    """A one-agent run keeps a row per step only, and the CLI's own price estimate
    stays an estimate though the reader rebuilds a step's totals."""
    guessed = _trace("codex", "m-1", _turn(0, metrics=_usage(10, 1, cost_usd=0.25)))
    guessed["final_metrics"] = {
        "total_cost_usd": 0.25,
        "extra": {"cost_source": "litellm_estimate", "total_reasoning_tokens": 7},
    }
    billed = _trace("codex", "m-1", _turn(5, metrics=_usage(10, 1, cost_usd=0.5)))
    _write(
        tmp_path / "trial",
        {
            "steps/one/agent/trajectory.json": guessed,
            "steps/two/agent/trajectory.json": billed,
        },
    )
    run = SavedRun({"step_results": [{"step_name": "one"}, {"step_name": "two"}]})

    await prepare(run)

    cost = ("kind", "cost_usd", "estimated_cost_usd", "cost_source")
    assert {key: _picked(row, *cost) for key, row in run.actor_rows.items()} == {
        ("one", ""): ("phase", None, 0.25, "harness"),
        ("two", ""): ("phase", 0.5, None, "measured"),
    }
    assert run.actor_rows[("one", "")]["n_reasoning_tokens"] == 7


async def test_a_stored_trial_gives_the_rows_of_its_local_files(tmp_path: Path) -> None:
    """A shipped run is read from its bucket's tree, its hub and sessions included."""
    root = tmp_path / "trial"
    step = {"trajectory.json": DEV_CHECK, CODEX: _codex(500, model=LISTED)}
    _write(root, _team_files())
    _write(root, {f"steps/build/agent/{name}": body for name, body in step.items()})
    steps = {"build": {"step_name": "build"}}
    for cli, seats in (("team-harness", ("dev", "lead")), ("codex", ())):
        local = _extract(root, steps, seats=seats)
        stored = await _stored(root, cli)
        stored = replace(stored, trial_id=UUID(int=0), team_members_enabled=bool(seats))
        found = await asyncio.to_thread(
            _extract, root, steps, seats=seats, stored=stored
        )
        assert found == {
            key: {**row, "trial_id": stored.trial_id} for key, row in local.items()
        }
        if seats:
            assert found[("", "lead")]["cost_usd"] == 0.03
            assert found[("", "dev")]["ttft_p50_ms"] == 220
        else:
            assert found[("build", "")]["ttft_p50_ms"] == 500


def test_a_steps_cache_writes_and_copied_estimate_keep_what_its_trace_says(
    tmp_path: Path,
) -> None:
    """Harbor copies the trace's total, which stays an estimate; another is a charge."""
    guess = _sealed(
        _trace("codex", "m-1", _turn(0, metrics=_usage(100, 10))),
        total_prompt_tokens=100,
        total_cost_usd=0.25,
        extra={"cost_source": "litellm_estimate", "total_cache_write_input_tokens": 40},
    )
    _write(
        tmp_path, {f"steps/{s}/agent/trajectory.json": guess for s in ("one", "two")}
    )
    records = {
        "one": {"agent_result": {"cost_usd": 0.25}},
        "two": {"agent_result": {"cost_usd": 0.3}},
    }
    rows = _extract(tmp_path, records, seats=())
    names = ("n_cache_write_tokens", "cost_usd", "estimated_cost_usd", "cost_source")
    assert _picked(rows[("one", "")], *names) == (40, None, 0.25, "harness")
    assert _picked(rows[("two", "")], *names) == (40, 0.3, None, "measured")

    # The price of its calls is no part of the cost that Harbor and the CLI agree on.
    priced = _trace("codex", LISTED, _turn(0, metrics=_usage(1000, 10)))
    final = {"total_cost_usd": 0.25, "extra": {"cost_source": "litellm_estimate"}}
    _write(
        tmp_path / "priced",
        {"steps/one/agent/trajectory.json": _sealed(priced, **final)},
    )
    row = _extract(tmp_path / "priced", records, seats=())[("one", "")]
    assert (*_picked(row, *COST), row["cost_source"]) == (None, 0.25, 1, 1, "harness")

    # Harbor adds up a team's seats, whose estimates are still no charge.
    team = {f"steps/one/agent/{seat}/trajectory.json": guess for seat in ("a", "b")}
    # Its lead's log is also kept as the step's own trace, which is no other cost.
    _write(tmp_path / "team", {**team, "steps/one/agent/trajectory.json": guess})
    copied = {"one": {"agent_result": {"cost_usd": 0.5}}}
    step = _extract(tmp_path / "team", copied, seats=("a", "b"))[("one", "")]
    assert _picked(step, *names) == (80, None, 0.5, "harness")


def test_a_seats_first_tokens_are_pooled_over_its_steps(tmp_path: Path) -> None:
    """The mean of two steps' percentiles is no percentile. A step whose session cannot
    be read, or is gone, leaves the whole unknown and the other step its own."""
    grok = _trace("grok-build", "grok-4.7", _turn(0, metrics=_usage(10, 1)))
    files: dict[str, Any] = {
        "steps/a/agent/dev/trajectory.json": grok,
        "steps/b/agent/dev/trajectory.json": grok,
        f"steps/a/agent/dev/{GROK}": _grok(100, 100, 100),
        f"steps/b/agent/dev/{GROK}": _grok(500),
    }
    _write(tmp_path / "both", files)
    rows = _extract(tmp_path / "both", _steps("a", "b"))
    columns = actor_metrics.TTFT_COLUMNS
    assert _picked(rows[("a", "dev")], *columns) == (100, 100, "session")
    assert _picked(rows[("b", "dev")], *columns) == (500, 500, "session")
    pooled = _picked(rows[("", "dev")], *columns)
    assert pooled == (100, pytest.approx(380), "session")
    # Seats run several models, so a team's step has none.
    assert _picked(rows[("a", "")], *columns) == (None, None, None)

    for case, last in (("damaged", b"{"), ("gone", None)):
        files[f"steps/b/agent/dev/{GROK}"] = last
        _write(tmp_path / case, {k: v for k, v in files.items() if v is not None})
        rows = _extract(tmp_path / case, _steps("a", "b"))
        assert _picked(rows[("a", "dev")], *columns) == (100, 100, "session")
        assert _picked(rows[("", "dev")], *columns) == (None, None, None)


@pytest.mark.parametrize(
    ("cli", "second", "expected"),
    [
        ("grok-build", {GROK: _grok(500)}, (300.0, 460.0, "session")),
        ("antigravity-cli", {ANTIGRAVITY: b"no database"}, (None, None, None)),
        ("grok-build", {}, (100.0, 100.0, "session")),
        ("pi", {}, (100.0, 100.0, "session")),
    ],
    ids=["call", "unreadable", "no session", "no reader"],
)
def test_a_session_beside_a_trace_with_no_turn_counts_in_its_seats_first_tokens(
    tmp_path: Path, cli: str, second: dict[str, bytes], expected: tuple[Any, ...]
) -> None:
    """A trace can miss a call that its CLI saved; a step that shows none hides none."""
    turn = _trace("grok-build", LISTED, _turn(0, metrics=_usage(100, 10)))
    files = {
        "steps/a/agent/dev/trajectory.json": turn,
        f"steps/a/agent/dev/{GROK}": _grok(100),
        "steps/b/agent/dev/trajectory.json": _trace(cli, LISTED),
        **{f"steps/b/agent/dev/{name}": body for name, body in second.items()},
    }
    _write(tmp_path, files)
    row = _extract(tmp_path, _steps("a", "b"))[("", "dev")]
    assert _picked(row, *actor_metrics.TTFT_COLUMNS) == pytest.approx(expected)


def test_a_lone_agents_first_tokens_are_of_its_own_sessions(tmp_path: Path) -> None:
    """A folder beside them can hold another run's, as when a task ships one."""
    trace = _trace("codex", "gpt-6-luna", _turn(0, metrics=_usage(10, 1)))
    _write(
        tmp_path,
        {
            "steps/a/agent/trajectory.json": trace,
            f"steps/a/agent/{CODEX}": _codex(100),
            f"steps/a/agent/old/{CODEX}": _codex(900),
        },
    )
    row = _extract(tmp_path, _steps("a"), seats=())[("a", "")]
    assert _picked(row, *actor_metrics.TTFT_COLUMNS) == (100, 100, "session")


def test_each_row_states_its_counts_of_commands_skills_and_servers(
    tmp_path: Path,
) -> None:
    """The boards read these three numbers and open no map. A skill or server used in
    two steps is one, and a CLI whose trace shows neither has no count of them."""

    def used(second: int, skill: str, *commands: str) -> dict[str, Any]:
        """A turn that runs *commands*, loads *skill* and asks one server."""
        tools: list[Any] = [("Bash", {"command": command}) for command in commands]
        tools += [("Skill", {"skill": skill}), ("mcp__github__search", {})]
        return _turn(second, tuple(tools), metrics=_usage(10, 1))

    def counts(row: dict[str, Any]) -> tuple[Any, ...]:
        """The three values, each kept as a measurement."""
        metrics = row["document"]["metrics"]
        names = ("commands_total", "skills_used", "mcp_servers_used")
        return tuple(metrics[name]["value"] for name in names)

    build = _trace("claude-code", LISTED, used(0, "pdf", "ls", "ls", "git status"))
    check = _trace("claude-code", LISTED, used(0, "pdf", "ls"), used(1, "xlsx"))
    bare = _trace("some-cli", LISTED, _turn(0, metrics=_usage(10, 1)))
    homes = {"build/agent/dev": build, "check/agent/dev": check, "lone/agent": bare}
    files = {f"steps/{home}/trajectory.json": trace for home, trace in homes.items()}
    _write(tmp_path / "team", {k: v for k, v in files.items() if "lone" not in k})
    rows = _extract(tmp_path / "team", _steps("build", "check"))
    assert {(row["kind"], *key): counts(row) for key, row in rows.items()} == {
        ("step_seat", "build", "dev"): (3, 1, 1),
        ("step_seat", "check", "dev"): (1, 2, 1),
        ("phase", "build", ""): (3, 1, 1),
        ("phase", "check", ""): (1, 2, 1),
        ("seat", "", "dev"): (4, 2, 1),
    }

    # One step that does not show them leaves the count of the others partial.
    mixed = {"steps/lone/agent/dev/trajectory.json": bare, **files}
    _write(
        tmp_path / "mixed", {k: v for k, v in mixed.items() if "lone/agent/t" not in k}
    )
    rows = _extract(tmp_path / "mixed", _steps("build", "check", "lone"))
    assert counts(rows[("", "dev")]) == (4, None, None)

    _write(tmp_path / "lone", {k: v for k, v in files.items() if "lone" in k})
    lone = _extract(tmp_path / "lone", _steps("lone", "gone"), seats=())
    assert _picked(lone[("lone", "")], "skill_calls", "mcp_calls") == (None, None)
    assert counts(lone[("lone", "")]) == (0, None, None)
    # A row with no trace kept has nothing to count.
    assert "commands_total" not in lone[("gone", "")]["document"]["metrics"]


@pytest.mark.parametrize("short", [0, 1])
def test_a_trial_reads_no_more_than_its_budget(
    tmp_path: Path, read: Counter[str], short: int
) -> None:
    """2 GiB of sessions held a projection slot for 67 to 156 s (2026-12-29). A small
    file counts as 64 KiB, call logs come first, and what is not read stays unknown."""
    grok = _trace("grok-build", LISTED, _turn(0, metrics=_usage(10, 1)))
    files: dict[str, Any] = {}
    for step in ("a", "b"):
        files |= {
            f"steps/{step}/agent/dev/trajectory.json": grok,
            f"steps/{step}/agent/dev/{GROK}": _grok(100),
        }
    log = "steps/a/agent/hub/model_calls.json"
    # A call of no seat of the trial is not priced, so it is not charged.
    stranger = _hub_call("(unknown)", LISTED, _tokens(10, 1))
    files[log] = [*[_hub_call("dev", LISTED, _tokens(10, 1))] * 3, stranger]
    _write(tmp_path, files)
    # Listing 14 folders and the 18 names in them, a log and two sessions, and three
    # calls to price.
    listed = 14 * 512 + 18 * 16
    unread = listed + 3 * 64 * 1024 + 3 * 1024 - short
    rows = _extract(tmp_path, _steps("a", "b"), unread=unread)
    assert rows[("a", "dev")]["total_calls"] == 3
    assert rows[("a", "dev")]["ttft_p50_ms"] == 100
    late = None if short else 100
    assert rows[("b", "dev")]["ttft_p50_ms"] == late
    assert rows[("", "dev")]["ttft_p50_ms"] == late
    assert rows[("", "dev")]["turns"] == 2
    assert read[f"steps/b/agent/dev/{GROK}"] == (0 if short else 1)


@pytest.mark.parametrize(
    ("pad", "unread"),
    [(0, 64 * 1024 + 2 * 1024), (130 * 1024, 100 * 1024)],
    ids=["two of three calls", "a log too large"],
)
def test_nothing_is_read_once_the_budget_is_spent(
    tmp_path: Path, read: Counter[str], pad: int, unread: int
) -> None:
    """A file too large for what is left ends the reading, also of smaller ones."""
    trace = _trace("codex", LISTED, _turn(0, metrics=_usage(700, 7, 200)))
    calls = [_hub_call("dev", LISTED, _tokens(500, 7, 200))] * 3
    files = {
        **_one_seat("dev", trace),
        f"agent/dev/{CODEX}": _codex(100),
        "agent/hub/model_calls.json": json.dumps(calls).encode() + b" " * pad,
    }
    _write(tmp_path, files)
    assert _extract(tmp_path)[("", "dev")]["ttft_p50_ms"] == 100
    read.clear()
    # Listing 7 folders and the 9 names in them comes first.
    listed = 7 * 512 + 9 * 16
    row = _extract(tmp_path, unread=listed + unread)[("", "dev")]
    assert _picked(row, *COST) == (None, pytest.approx(0.00127), 1, 1)
    assert read["agent/hub/model_calls.json"] == (0 if pad else 1)
    assert row["ttft_p50_ms"] is None
    assert read[f"agent/dev/{CODEX}"] == 0


@pytest.mark.parametrize("cli", ["grok", "grok-build"])
def test_a_step_that_a_seat_left_a_session_alone_in_counts_as_its_work(
    tmp_path: Path, cli: str
) -> None:
    """A run cut short saves a session and no trajectory. The other step's figures then
    passed for all of its work, and a roster can have the launcher's CLI name."""
    trace = _trace("grok-build", LISTED, _turn(0, metrics=_usage(10, 1, cost_usd=0.1)))
    files = {
        "steps/a/agent/dev/trajectory.json": trace,
        f"steps/a/agent/dev/{GROK}": _grok(100),
        f"steps/b/agent/dev/{GROK}": _grok(300),
        # No seat of the trial's roster has this folder.
        f"steps/b/agent/other/{GROK}": _grok(900),
    }
    _write(tmp_path, files)
    rows = _extract(tmp_path, _steps("a", "b"), seats={"dev": cli})
    assert {seat for step, seat in rows if step} == {"", "dev"}
    names = ("status", "turns", "cost_usd", "total_calls", "ttft_p50_ms")
    assert _picked(rows[("a", "dev")], *names) == ("available", 1, 0.1, 1, 100)
    assert _picked(rows[("b", "dev")], *names) == ("unavailable", *[None] * 3, 300)
    assert _picked(rows[("", "dev")], *names) == ("unavailable", *[None] * 3, 200)


def test_a_trace_that_says_it_covers_a_part_of_its_run_is_unread(
    tmp_path: Path,
) -> None:
    """As `combine_trajectories` marks one when it lacks a source. Added up with a whole
    trace it failed the trial's save, or passed for the rest."""
    covers = {"observed_trajectories": 1, "total_trajectories": 2}
    part = {**DEV_BUILD, "extra": {RETAINED_METRICS_KEY: covers}}
    traces = {"a": DEV_BUILD, "b": part}
    _write(
        tmp_path, {f"steps/{s}/agent/dev/trajectory.json": t for s, t in traces.items()}
    )
    rows = _extract(tmp_path, _steps("a", "b"))
    names = ("status", "turns", "tool_calls")
    assert _picked(rows[("a", "dev")], *names) == ("available", 2, 1)
    for key in (("b", "dev"), ("b", ""), ("", "dev")):
        assert _picked(rows[key], *names) == ("unavailable", None, None)


def test_a_trial_with_too_much_to_list_keeps_its_steps_and_no_seats_figures(
    tmp_path: Path,
) -> None:
    """A listing cut short could miss a step's only session, so no total is whole."""
    _write(tmp_path, _two_step_files())
    records, seats = step_records(_payload()), ("dev", "lead")
    whole = _extract(tmp_path, records, seats=seats)
    rows = _extract(tmp_path, records, seats=seats, unread=1024)
    assert {key for key in rows if key[0]} == {("check", ""), ("build", "")}
    assert rows[("build", "")]["cost_usd"] == whole[("build", "")]["cost_usd"] == 0.78
    assert whole[("", "dev")]["n_input_tokens"] == 1100
    names = ("status", "n_input_tokens", "cost_usd")
    assert _picked(rows[("", "dev")], *names) == ("unavailable", None, None)


def test_a_step_that_harbor_did_not_record_takes_no_other_steps_figures(
    tmp_path: Path,
) -> None:
    """A run can end in the middle of a step, after its transcripts filled the room."""
    traces = {f"steps/{s}/agent/dev/trajectory.json": DEV_CHECK for s in "abc"}
    _write(tmp_path, traces)
    # Three seats of steps and one transcript.
    rows = _extract(tmp_path, _steps("a", "b"), room=3 * 4096 + 100)
    kept = {key: row["status"] for key, row in rows.items() if row["kind"] != "phase"}
    assert kept == {
        ("a", "dev"): "available",
        ("b", "dev"): "unavailable",
        ("c", "dev"): "unavailable",
        ("", "dev"): "unavailable",
    }
    assert rows[("", "dev")]["n_input_tokens"] == 2100
    # A seat of a step past what the whole room holds still leaves every one out.
    rows = _extract(tmp_path, _steps("a", "b"), room=3 * 4096 - 1)
    assert {row["kind"] for row in rows.values()} == {"phase", "seat"}


@pytest.mark.parametrize("short", [0, 1])
def test_a_step_that_only_its_hub_shows_takes_the_room_of_its_seats(
    tmp_path: Path, short: int
) -> None:
    """Harbor recorded no such step and no seat left a trace in it."""
    named = {"steps/a/agent/dev/trajectory.json": DEV_CHECK}
    _write(tmp_path, {**named, "steps/c/agent/hub/usage.json": {}})
    rows = _extract(tmp_path, _steps("a"), room=2 * 4096 - short)
    pairs = {key for key, row in rows.items() if row["kind"] == "step_seat"}
    assert pairs == (set() if short else {("a", "dev"), ("c", "dev")})


@pytest.mark.parametrize("short", [0, 1])
def test_seats_of_steps_past_the_trials_room_get_no_row(
    tmp_path: Path, short: int
) -> None:
    """An import that names 1,000 of each asks for a million rows. Without them a seat
    has no total, and each step keeps Harbor's figures."""
    _write(tmp_path, _two_step_files())
    records = step_records(_payload())
    room = 4 * 4096 - short
    rows = _extract(tmp_path, records, seats=("dev", "lead"), room=room)
    kinds = Counter(row["kind"] for row in rows.values())
    pairs = {} if short else {"step_seat": 4}
    assert kinds == {"phase": 2, "seat": 2, **pairs}
    assert rows[("build", "")]["cost_usd"] == 0.78
    # No room is left for a document, and totals and prices need none.
    assert {row["status"] for row in rows.values()} == {"unavailable"}
    assert rows[("", "dev")]["n_input_tokens"] == (None if short else 1100)


def test_folders_that_no_result_names_are_charged_and_cut_at_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`current_actor_trials` counts the named steps alone, so theirs stay. A seat that
    also ran in a step left out has no total."""
    files = {f"steps/s{n}/agent/dev/trajectory.json": DEV_BUILD for n in range(4)}
    _write(tmp_path, files)
    rows = _extract(tmp_path, _steps("s3"))
    assert sum(row["kind"] == "step_seat" for row in rows.values()) == 4
    assert rows[("", "dev")]["turns"] == 8
    _limit(monkeypatch, 2)
    rows = _extract(tmp_path, _steps("s3"))
    assert set(rows) == {("s3", ""), ("", "dev")}
    assert rows[("", "dev")]["status"] == "unavailable"


@pytest.mark.parametrize("fits", [True, False])
def test_a_sum_too_large_to_keep_still_gives_its_figures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fits: bool
) -> None:
    """Each step's document fits its row and all of them together may not."""
    files = {
        f"steps/{step}/agent/dev/trajectory.json": _trace(
            "codex",
            LISTED,
            *(
                _turn(n, ((f"{step}-{n}", {}),), metrics=_usage(10, 1))
                for n in range(20)
            ),
        )
        for step in ("a", "b")
    }
    _write(tmp_path, files)
    monkeypatch.setattr(trace_metrics, "MAX_TOOL_MAP_ENTRIES", 40 if fits else 39)
    rows = _extract(tmp_path, _steps("a", "b"))
    assert rows[("a", "dev")]["status"] == rows[("b", "dev")]["status"] == "available"
    row = rows[("", "dev")]
    assert row["status"] == ("available" if fits else "unavailable")
    assert _picked(row, "turns", "tool_calls", "n_input_tokens") == (40, 40, 400)


def test_a_sum_that_no_number_holds_is_unknown(tmp_path: Path) -> None:
    """Each step's cost is finite and both together are not, which JSON cannot store."""
    trace = _trace("codex", LISTED, _turn(0, metrics=_usage(10, 1)))
    files = {
        f"steps/{step}/agent/dev/trajectory.json": _sealed(trace, total_cost_usd=1e308)
        for step in ("a", "b")
    }
    _write(tmp_path, files)
    rows = _extract(tmp_path, _steps("a", "b"))
    assert rows[("a", "dev")]["cost_usd"] == 1e308
    row = rows[("", "dev")]
    assert _picked(row, "status", "turns", "cost_usd") == ("available", 2, None)
    assert row["document"]["metrics"]["trace_cost_usd"]["value"] is None
    json.dumps(row["document"], allow_nan=False)


@pytest.mark.parametrize(
    ("rewards", "score"),
    [
        # The trial's own dimension can have the name of a step.
        ({"build/accuracy": 0.8, "build/reward": 0.5, "check": 0.9}, 0.5),
        ({"build/style": 0.4, "build/accuracy": 0.8, "reward": 0.9}, 0.8),
        ({"build/reward": None, "reward": 0.9}, None),
    ],
    ids=["its reward", "a rubric's best", "only an errored one"],
)
async def test_a_step_keeps_its_own_reward(
    prepare: Callable[..., Any],
    tmp_path: Path,
    rewards: dict[str, float | None],
    score: float | None,
) -> None:
    """The score is picked as the leaderboard picks it (`_step_scores`); the trial's own
    reward is no step's."""
    _write(tmp_path / "trial", _two_step_files())
    run = SavedRun(_payload(), seats=("dev", "lead"))
    own = run.trial.trial_id
    run.rewards = [
        SimpleNamespace(trial_id=own, dimension=k, value=v) for k, v in rewards.items()
    ]
    await prepare(run)
    scores = {key: row["score"] for key, row in run.actor_rows.items()}
    assert scores.pop(("build", "")) == score
    assert set(scores.values()) == {None}


async def test_a_bare_model_name_gets_the_frozen_rate_of_the_trials_model(
    prepare: Callable[..., Any], tmp_path: Path
) -> None:
    """A CLI writes its model without the vendor that the job's price names."""
    trace = _trace("codex", "m-1", _turn(0, metrics=_usage(100, 10)))
    _write(tmp_path / "trial", {"steps/one/agent/trajectory.json": trace})
    run = SavedRun({"step_results": [{"step_name": "one"}]})
    run.trial.model_name = "openai/m-1"
    run.targets = [_target(run.job.job_id, "openai/m-1", "0.002")]
    await prepare(run)
    row = run.actor_rows[("one", "")]
    assert _picked(row, "estimated_cost_usd", "cost_source") == (0.22, "frozen")


@pytest.mark.parametrize("stepped", [False, True])
def test_a_trials_files_are_listed_once_for_all_its_parts(stepped: bool) -> None:
    """Building the rows of 800 steps took 3 s when each step went through all files."""

    class Listed(dict[str, Any]):
        """Stored entries that count how often they are gone through."""

        passes = 0

        def __iter__(self) -> Any:
            """Count one pass over the paths."""
            self.passes += 1
            return super().__iter__()

        def items(self) -> Any:
            """Count one pass over the entries."""
            self.passes += 1
            return super().items()

    seats = [f"dev{n}" for n in range(5)]
    steps = [f"s{n}" for n in range(4)] if stepped else []
    homes = [f"steps/{step}/agent" for step in steps] or ["agent"]
    root = PurePosixPath("job/trial")
    paths = [f"{root}/{home}/{seat}/{CODEX}" for home in homes for seat in seats]
    entries = Listed({path: MagicMock() for path in paths})
    tree = StoredTree(MagicMock(), entries)
    artifacts = ResolvedTrialArtifacts(
        uuid4(), root, root.parent, "team-harness", tree=tree
    )
    members: dict[str, str | None] = dict.fromkeys(seats, "codex")
    room = 1_000_000
    actors = ActorPass(uuid4(), "rev", _steps(*steps), members, {}, {}, str, "fp", room)
    for home in homes:
        for seat in seats:
            assert actors.expect(f"{home}/{seat}/trajectory.json")
    assert len(actor_rows(actors, artifacts)) == (20 + 4 + 5 if stepped else 5)
    assert entries.passes == 1


def _own_route(
    model: str,
    rate: float | None = 0.001,
    alias: str | None = "login-alias",
    upstream: str = "vendor/m-1",
) -> JobGatewayRoute:
    """A job's own-key route, frozen with its price at launch."""
    return JobGatewayRoute(
        model=model,
        upstream_model=upstream,
        deployment_alias=alias,
        provider="openrouter",
        input_cost_per_token=rate,
        output_cost_per_token=rate,
        request_cost=0.01,
    )


def _target(
    job: UUID, model: str, rate: str, harness: str = "codex"
) -> SimpleNamespace:
    """A model that *job*'s direct OpenRouter launch admitted, with its price then."""
    return SimpleNamespace(
        job_id=job,
        harness_name=harness,
        harbor_model_name=f"openrouter/{model}",
        provider_model_id=model,
        input_usd_per_token=Decimal(rate),
        output_usd_per_token=Decimal(rate),
        input_cache_read_usd_per_token=None,
        input_cache_write_usd_per_token=None,
        request_usd=Decimal("0.5"),
        price_observed_at=FINISHED,
    )


#: A route with no alias, whose provider has a name of its own for the model.
OTHERWISE = _own_route("openrouter/vendor/m-1", 0.001, None, "host/m-1-fast")


@pytest.mark.parametrize("graded_again", [False, True])
@pytest.mark.parametrize(
    ("route", "said", "expected"),
    [
        (_own_route("openrouter/vendor/m-1"), "vendor/m-1", (0.11, "frozen")),
        (_own_route("openrouter/vendor/m-1"), "login-alias", (0.11, "frozen")),
        (OTHERWISE, "host/m-1-fast", (0.11, "frozen")),
        # A platform route has no price, so what the launch admitted stands.
        (_own_route("openrouter/vendor/m-1", None), "vendor/m-1", (0.22, "frozen")),
        (_own_route("openrouter/vendor/m-1", None), "login-alias", (None, "unpriced")),
        (None, "openrouter/vendor/m-1", (0.22, "frozen")),
        (_own_route("openrouter/vendor/m-1"), "vendor/m-2", (None, "unpriced")),
        (None, "vendor/m-2", (None, "unpriced")),
    ],
    ids=[
        "route",
        "alias",
        "upstream name",
        "no price",
        "alias of no price",
        "admitted",
        "other model",
        "not admitted",
    ],
)
async def test_a_single_agents_step_is_priced_by_the_rates_frozen_with_its_job(
    prepare: Callable[..., Any],
    tmp_path: Path,
    route: Any,
    said: str,
    expected: tuple[float | None, str],
    graded_again: bool,
) -> None:
    """As `estimate_retained_cost` prices its trial: a list read today can differ. A
    regrade's own route names its judge, so the agent's is the source job's."""
    trace = _trace("codex", said, _turn(0, metrics=_usage(100, 10)))
    _write(tmp_path / "trial", {"steps/one/agent/trajectory.json": trace})
    run = SavedRun({"step_results": [{"step_name": "one"}]})
    run.job_routes = {run.job.job_id: route}
    if graded_again:
        run.job.source_agent_job_id = uuid4()
        judge = _own_route(f"openrouter/{said}", 9.0)
        run.job_routes = {run.job.job_id: judge, run.job.source_agent_job_id: route}
    agents = run.job.source_agent_job_id or run.job.job_id
    run.targets = [
        # The same model of another launch, and of this launch's other harness.
        _target(uuid4(), "vendor/m-1", "0.007"),
        _target(agents, "vendor/m-0", "0.005"),
        # Two names of one model, and one that had no price at the launch.
        _target(agents, "vendor/m-1", "0.004"),
        _target(agents, "vendor/m-1", "0.002"),
        _target(agents, "vendor/m-1", "0.006"),
        _target(agents, "vendor/m-1", "0.008", harness="claude-code"),
        _target(uuid4(), "vendor/m-1", "0.009"),
    ]
    run.targets[2].harbor_model_name = "vendor/m-1"
    run.targets[4].price_observed_at = None
    await prepare(run)
    row = run.actor_rows[("one", "")]
    amount, source = expected
    wanted = None if amount is None else pytest.approx(amount)
    assert _picked(row, "estimated_cost_usd", "cost_source") == (wanted, source)
    totals = {
        "total_prompt_tokens": 100,
        "total_completion_tokens": 10,
        "total_cached_tokens": 0,
    }
    trial = await estimate_retained_cost(
        run.session(),
        run.job.source_agent_job_id or run.job.job_id,
        "codex",
        run.trial.model_name,
        {
            "trajectories": [{"model_name": said, "metrics": totals}],
            "total_trajectories": 1,
        },
    )
    assert trial is not None
    assert trial.get("estimated_cost_usd") == wanted
