"""A failed attempt someone launched again as a new run counts in Analyze's outcomes and
in its retry cost, by one rule for every board (STA-1518)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.services import analyze_queries, analyze_stats
from ge_api.services.analyze_relaunches import (
    Launch,
    as_open,
    launched_again,
    launches,
)
from ge_api.services.dataset_leaderboard import community_scope

ON_BOARD, OUTSIDE = UUID(int=1), UUID(int=2)
COUNTED, FAILED, SECOND = (str(UUID(int=n)) for n in (11, 12, 13))
START = datetime(2026, 12, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
#: The failed attempt ends as the counted run of the same task starts.
LOST = Launch(("acme", "one"), OUTSIDE, "ana", START, START + HOUR)
NEXT = Launch(("acme", "one"), ON_BOARD, "ana", START + HOUR, START + 2 * HOUR)


async def _board(
    monkeypatch: pytest.MonkeyPatch,
    known: dict[str, Launch],
    errored: list[tuple[str, str, list[str]]],
    *,
    runs: bool = True,
) -> dict[str, Any]:
    """A board counting `COUNTED` in `ON_BOARD`, once *errored* was offered to it and
    each attempt's launch was as *known* says."""
    monkeypatch.setattr(
        analyze_stats, "_failed_attempts", AsyncMock(return_value=errored)
    )
    monkeypatch.setattr(analyze_stats, "launches", AsyncMock(return_value=known))
    chosen: dict[str, Any] = {
        "configs": ["a"],
        "trials": [COUNTED],
        "trial_runs": [[str(ON_BOARD), "job"]],
        "runs": [ON_BOARD],
        "row_runs": {"a": {str(ON_BOARD)}},
        "meta": [{"key": "a"}],
    }
    session = SimpleNamespace(execute=AsyncMock(return_value=[]))
    source = SimpleNamespace(runs=runs, counted=sa.true())
    await analyze_stats._add_attempts(cast(Any, session), cast(Any, source), chosen)
    return chosen


async def test_a_failure_launched_again_joins_the_board_with_its_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure in a run group the board counts nothing of joins it, named as launched
    again, and its run joins the runs a reader must be able to read."""
    offered = [("a", FAILED, [str(OUTSIDE), "job-f"])]
    chosen = await _board(monkeypatch, {COUNTED: NEXT, FAILED: LOST}, offered)
    assert chosen["trials"] == [COUNTED, FAILED]
    assert chosen["trial_runs"][1] == [str(OUTSIDE), "job-f"]
    assert chosen["runs"] == [ON_BOARD, OUTSIDE]
    assert chosen["meta"] == [{"key": "a", "replaced": [], "relaunched": [FAILED]}]
    assert analyze_stats._again(chosen) == {
        "again_configs": ["a"],
        "again_trials": [FAILED],
    }


async def test_an_outside_failure_nobody_launched_again_stays_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another person's later run of the task is not a relaunch, so the failure and its
    run stay off the board."""
    offered = [("a", FAILED, [str(OUTSIDE), "job-f"])]
    known = {COUNTED: replace(NEXT, person="ben"), FAILED: LOST}
    chosen = await _board(monkeypatch, known, offered)
    assert (chosen["trials"], chosen["runs"]) == ([COUNTED], [ON_BOARD])
    assert chosen["meta"][0]["relaunched"] == []


@pytest.mark.parametrize("runs", [True, False])
async def test_a_failure_the_board_covers_counts_launched_again_or_not(
    monkeypatch: pytest.MonkeyPatch, runs: bool
) -> None:
    """A failure in the board's own run (any failure, on a dataset board) stays in its
    outcomes; only the one launched again is named."""
    pool = str(ON_BOARD) if runs else "community"
    known = {
        COUNTED: replace(NEXT, run=UUID(int=3)),
        FAILED: LOST,
        SECOND: replace(LOST, finished_at=START + 3 * HOUR),
    }
    offered = [("a", trial, [pool, "job-f"]) for trial in (FAILED, SECOND)]
    chosen = await _board(monkeypatch, known, offered, runs=runs)
    assert chosen["trials"] == [COUNTED, FAILED, SECOND]
    assert chosen["runs"] == [ON_BOARD]
    assert chosen["meta"][0]["relaunched"] == [FAILED]


@pytest.mark.parametrize(
    ("failed", "counted", "joins"),
    [
        ({"closed": True}, {}, False),
        ({"closed": True}, {"closed": True}, True),
        ({}, {"closed": True}, True),
        ({"organization": UUID(int=9)}, {}, False),
        ({"organization": UUID(int=9)}, {"organization": UUID(int=9)}, True),
    ],
)
async def test_a_board_keeps_every_reader_it_had(
    monkeypatch: pytest.MonkeyPatch,
    failed: dict[str, Any],
    counted: dict[str, Any],
    joins: bool,
) -> None:
    """A run group fewer people may read than the counted one never joins the board's
    runs, which would hide the board from the rest."""
    known = {COUNTED: replace(NEXT, **counted), FAILED: replace(LOST, **failed)}
    offered = [("a", FAILED, [str(OUTSIDE), "job-f"])]
    chosen = await _board(monkeypatch, known, offered)
    assert as_open(known[FAILED], known[COUNTED]) is joins
    assert (OUTSIDE in chosen["runs"]) is joins
    assert (FAILED in chosen["trials"]) is joins


async def test_only_the_run_groups_that_ran_it_again_get_the_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two rows sharing a configuration are each offered the failure; the row whose own
    counted run came before it does not take it."""
    monkeypatch.setattr(
        analyze_stats,
        "_failed_attempts",
        AsyncMock(
            return_value=[(k, FAILED, [str(OUTSIDE), "job-f"]) for k in ("a", "b")]
        ),
    )
    early = replace(NEXT, started_at=START - HOUR, finished_at=START)
    known = {COUNTED: NEXT, SECOND: early, FAILED: LOST}
    monkeypatch.setattr(analyze_stats, "launches", AsyncMock(return_value=known))
    chosen: dict[str, Any] = {
        "configs": ["a", "b"],
        "trials": [COUNTED, SECOND],
        "trial_runs": [[str(ON_BOARD), "job"]] * 2,
        "runs": [ON_BOARD],
        "row_runs": {"a": {str(ON_BOARD)}, "b": {str(ON_BOARD)}},
        "meta": [{"key": "a"}, {"key": "b"}],
    }
    session = SimpleNamespace(execute=AsyncMock(return_value=[]))
    source = SimpleNamespace(runs=True, counted=sa.true())
    await analyze_stats._add_attempts(cast(Any, session), cast(Any, source), chosen)
    assert list(zip(chosen["configs"], chosen["trials"], strict=True))[2:] == [
        ("a", FAILED)
    ]
    assert [meta["relaunched"] for meta in chosen["meta"]] == [[FAILED], []]


@pytest.mark.parametrize(
    ("failed", "counted", "again"),
    [
        ({}, {}, True),
        ({}, {"started_at": START + HOUR - timedelta(seconds=1)}, False),
        ({}, {"started_at": None}, False),
        ({"finished_at": None}, {}, False),
        ({}, {"person": "ben"}, False),
        ({}, {"run": OUTSIDE}, False),
        ({}, {"task": ("acme", "two")}, False),
        ({"regrade": True}, {}, False),
    ],
)
def test_a_relaunch_is_the_same_task_by_the_same_person_after_it_ended(
    failed: dict[str, Any], counted: dict[str, Any], again: bool
) -> None:
    """Each condition alone decides: when, who, which run group and task, and that the
    failure was an agent run at all."""
    later = replace(NEXT, **counted)
    assert launched_again(replace(LOST, **failed), [later]) == ([later] * again)


async def test_a_failure_two_later_runs_followed_is_named_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The failed attempt spent its money once, however many runs came after it."""
    known = {COUNTED: NEXT, SECOND: replace(NEXT, run=UUID(int=4)), FAILED: LOST}
    assert len(launched_again(LOST, [known[COUNTED], known[SECOND]])) == 2
    offered = [("a", FAILED, [str(OUTSIDE), "job-f"])]
    chosen = await _board(monkeypatch, known, offered)
    assert chosen["trials"].count(FAILED) == 1
    assert chosen["meta"][0]["relaunched"] == [FAILED]


async def test_a_launch_is_read_from_the_run_that_spent_the_money() -> None:
    """The read takes the root attempt's times, its agent job's launcher and its run
    group, or the job itself outside one, and tells a regrade apart."""
    ran: list[Any] = []
    row = (UUID(FAILED), "acme", "one", OUTSIDE, "ana", START, START + HOUR)

    async def execute(statement: Any) -> list[tuple[Any, ...]]:
        """Keep the read and answer with one closed regrade."""
        ran.append(statement)
        return [(*row, True, True, UUID(int=9))]

    found = await launches(cast(Any, SimpleNamespace(execute=execute)), [FAILED])
    assert found == {
        FAILED: replace(LOST, regrade=True, closed=True, organization=UUID(int=9))
    }
    sql = " ".join(str(ran[0].compile(dialect=postgresql.dialect())).split())
    for wanted in (
        "launched_trial.trial_id = trial_outcomes.root_trial_id",
        "job_submissions.job_id = trial_outcomes.root_agent_job_id",
        "launched_trial.started_at, launched_trial.finished_at",
        "trial_outcomes.trial_id != trial_outcomes.root_trial_id",
        "run_groups.owner_only IS true",
    ):
        assert wanted in sql, wanted


def test_the_retry_cost_takes_each_earlier_attempt_once() -> None:
    """An attempt both a retry link and a relaunch name is one row of the union, and one
    that recorded no usage still keeps its task."""
    sql = " ".join(analyze_queries.RETRIED.split())
    earlier = sql[sql.index("earlier") : sql.index("SELECT e.config")]
    assert " UNION SELECT " in earlier and "UNION ALL" not in earlier
    assert "unnest(CAST(:again_configs AS text[]), CAST(:again_trials AS uuid[]))" in (
        earlier
    )
    assert "FROM earlier e LEFT JOIN trial_metric_values x" in sql


ADMITTED_SQL = r"round_pool IN"


@pytest.mark.parametrize(
    ("admitted", "bound"),
    [(None, None), (frozenset(), {ON_BOARD}), ({OUTSIDE}, {ON_BOARD, OUTSIDE})],
)
async def test_the_failure_read_keeps_to_the_runs_the_group_admits(
    admitted: Any, bound: set[UUID] | None
) -> None:
    """A saved group's run list and partition bound the read to their runs beside the
    counted ones; a board with neither reads every run in scope."""
    ran: list[Any] = []

    async def execute(statement: Any) -> list[Any]:
        """Keep the read and find nothing."""
        ran.append(statement.compile(dialect=postgresql.dialect()))
        return []

    source = analyze_stats.BoardSource(
        community_scope(UUID(int=20)),
        runs=True,
        counted=sa.true(),
        admitted_runs=None if admitted is None else frozenset(map(str, admitted)),
    )
    chosen = {
        "digests": {"sha256:" + "a" * 64: ["a"]},
        "runs": [ON_BOARD],
        "tasks": {UUID(int=30)},
        "versions": {"a": {(UUID(int=30), 1)}},
    }
    await analyze_stats._failed_attempts(
        cast(Any, SimpleNamespace(execute=execute)), source, chosen
    )
    outer = str(ran[0])
    pools = [v for k, v in ran[0].params.items() if k.startswith("round_pool")]
    if bound is None:
        assert ADMITTED_SQL not in outer
    else:
        assert ADMITTED_SQL in outer
        assert sorted(map(str, bound)) in pools
