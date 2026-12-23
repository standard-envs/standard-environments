"""An attempt an automatic retry replaced counts in Analyze's outcomes and failure rate,
and in no other figure (STA-1226)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.services import analyze_new_trials, analyze_queries, analyze_stats
from ge_api.services.agent_receipts import replaced_attempts
from ge_api.services.analyze_cells import STORED
from ge_api.services.analyze_judging import visible_grades
from ge_core.ports.identity import Principal, Role

ADMIN = Principal(user_id="admin", role=Role.ADMIN)
RUN, OTHER_RUN = str(UUID(int=3)), str(UUID(int=4))
SCORED, FAILED = str(UUID(int=1)), str(UUID(int=2))
EARLY, EARLIER = UUID(int=11), UUID(int=12)
JOB_EARLY, JOB_EARLIER = UUID(int=21), UUID(int=22)


def _sql(statement: Any) -> str:
    """*statement* as PostgreSQL text on one line, its values written in."""
    compiled = statement.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    return " ".join(str(compiled).split())


def _chosen(**fields: Any) -> dict[str, Any]:
    """A selection of one graded trial that two run groups hold, each under its run."""
    return {
        "configs": ["a", "b"],
        "trials": [SCORED, SCORED],
        "trial_runs": [[RUN, "job"], [OTHER_RUN, "job"]],
        "runs": [UUID(RUN), UUID(OTHER_RUN)],
        "row_runs": {"a": {RUN}, "b": {OTHER_RUN}},
        "meta": [{"key": "a"}, {"key": "b"}],
        **fields,
    }


def _source() -> Any:
    """A custom group's board source that admits every trial."""
    return SimpleNamespace(runs=True, counted=sa.true())


async def test_each_run_group_gets_the_attempts_its_runs_replaced_once(
    monkeypatch: pytest.MonkeyPatch,
):
    """Every group holding the run counts both attempts it replaced, under its own run
    and the attempt's job, and names them; an attempt it already counts is not added."""
    monkeypatch.setattr(
        analyze_stats,
        "_failed_attempts",
        AsyncMock(return_value=[("a", FAILED, [RUN, "job-f"])]),
    )
    monkeypatch.setattr(analyze_stats, "launches", AsyncMock(return_value={}))
    already = UUID(int=13)
    session = SimpleNamespace(
        execute=AsyncMock(
            return_value=[
                (UUID(SCORED), EARLY, JOB_EARLY),
                (UUID(SCORED), EARLIER, JOB_EARLIER),
                (UUID(FAILED), EARLY, JOB_EARLY),
                (UUID(SCORED), already, JOB_EARLY),
            ]
        )
    )
    chosen = _chosen()
    chosen["configs"].append("b")
    chosen["trials"].append(str(already))
    chosen["trial_runs"].append([OTHER_RUN, "job"])
    await analyze_stats._add_attempts(cast(Any, session), _source(), chosen)
    added = list(
        zip(chosen["configs"], chosen["trials"], chosen["trial_runs"], strict=True)
    )[3:]
    assert added == [
        ("a", FAILED, [RUN, "job-f"]),
        ("a", str(EARLY), [RUN, str(JOB_EARLY)]),
        ("a", str(EARLIER), [RUN, str(JOB_EARLIER)]),
        ("a", str(already), [RUN, str(JOB_EARLY)]),
        ("b", str(EARLY), [OTHER_RUN, str(JOB_EARLY)]),
        ("b", str(EARLIER), [OTHER_RUN, str(JOB_EARLIER)]),
    ]
    assert [meta["replaced"] for meta in chosen["meta"]] == [
        sorted(map(str, (EARLY, EARLIER, already))),
        sorted(map(str, (EARLY, EARLIER))),
    ]


async def test_an_empty_board_reads_no_retries_and_names_none(
    monkeypatch: pytest.MonkeyPatch,
):
    """A board counting no trial asks the database nothing about retries, and still
    carries the field that says it was built with them."""
    monkeypatch.setattr(analyze_stats, "_failed_attempts", AsyncMock(return_value=[]))
    session = SimpleNamespace(execute=AsyncMock())
    chosen = _chosen(configs=[], trials=[], trial_runs=[])
    await analyze_stats._add_attempts(cast(Any, session), _source(), chosen)
    session.execute.assert_not_awaited()
    for field in analyze_stats.CONFIGURATION_FIELDS:
        assert [meta[field] for meta in chosen["meta"]] == [[], []]


def test_replaced_attempts_are_the_same_task_and_setup_a_finished_retry_replaced():
    """The read walks the retry history of runs that succeeded, keeps the same task and
    configuration, and leaves out regrades, purged runs and what the viewer may not
    count."""
    sql = _sql(replaced_attempts([str(EARLY)], sa.literal_column("may_count")))
    assert "WITH RECURSIVE" in sql and ".retry_of_job_id" in sql
    assert "run_group_attempt_executions.predecessor_job_id" in sql
    for wanted in (
        "replacing_job.status = 'succeeded'",
        "replacing_job.retry_of_trial_id IS NULL",
        "trials.job_id != replacing_runs.root_job_id",
        "trials.task_id = replacing_runs.task_id",
        "trials.evaluation_config_digest IS NOT DISTINCT FROM"
        " replacing_runs.evaluation_config_digest",
        "replaced_job.status IN ('succeeded', 'failed')",
        "replaced_job.purged_at IS NULL",
        "replaced_job.retry_of_trial_id IS NULL",
        "AND may_count",
    ):
        assert wanted in sql, wanted


def _between(sql: str, start: str, end: str) -> str:
    """The part of *sql* from *start* to the next *end*, on one line."""
    flat = " ".join(sql.split())
    return flat[flat.index(start) :].split(end, 1)[0]


@pytest.mark.parametrize("sql", [analyze_queries.CELLS, STORED])
def test_a_replaced_attempt_that_scored_moves_the_failure_rate_alone(sql: str):
    """Reward and every measure read trials a round graded; the failure rate and the
    outcome counts read each attempt."""
    reward = _between(sql, "'reward' AS key", "UNION ALL")
    failure = _between(sql, "'agent_failure', CASE", "UNION ALL")
    measures = _between(sql, "x.metric_key, x.value", "), ")
    assert "o.outcome_class = 'scored' AND o.eligible" in reward
    assert "eligible" not in failure
    assert "c.outcome_class = 'scored' AND c.eligible" in measures
    outcomes = _between(analyze_queries.OUTCOMES, "SELECT config, outcome_class", ";")
    assert "eligible" not in outcomes
    # Every attempt counts; only a regrade, which ran no agent, drops out if it failed.
    assert _between(outcomes, "FROM o", " GROUP BY").split("WHERE ")[1] == (
        "o.trial_id = o.root_trial_id OR o.outcome_class NOT IN ('failed', 'void')"
    )


def test_every_other_scored_read_leaves_a_replaced_attempt_out():
    """The reward-only cells, tools, cases and a run's retried spend read graded trials,
    so a replaced attempt's own spend is not counted twice."""
    for sql, clause in (
        (analyze_queries.REWARD_CELLS, "o.outcome_class = 'scored' AND o.eligible"),
        (analyze_queries.TOOL_NAMES, "o.outcome_class = 'scored' AND o.eligible"),
        (analyze_queries.RETRIED, "c.outcome_class = 'scored' AND c.eligible"),
        (analyze_queries.TASKS, "outcome_class = 'scored' AND eligible AS scored"),
    ):
        assert clause in " ".join(sql.split()), clause


HELD = "(trial_outcomes.eligible OR trial_outcomes.ungraded)"


async def test_new_trials_and_regrades_skip_replaced_attempts(
    monkeypatch: pytest.MonkeyPatch,
):
    """A replaced attempt is not work left to analyze and its regrades are not the
    board's, so both reads keep to trials a round holds."""
    kept = UUID(int=31)
    statements: list[str] = []

    async def scalars(statement: Any) -> list[UUID]:
        """Record the read and answer with the one trial a round holds."""
        statements.append(_sql(statement))
        return [kept]

    monkeypatch.setattr(
        analyze_new_trials, "_read_by_reports", AsyncMock(return_value=set())
    )
    monkeypatch.setattr(analyze_new_trials, "_launchable", AsyncMock(return_value=[]))
    found = await analyze_new_trials.new_trials(
        cast(Any, SimpleNamespace(scalars=scalars)), ADMIN, [kept, EARLY]
    )
    assert found["trial_ids"] == [kept]
    assert HELD in statements[0]

    async def execute(statement: Any, *_: Any) -> Any:
        """Record the grade read."""
        statements.append(_sql(statement))
        return SimpleNamespace(all=list)

    await visible_grades(cast(Any, SimpleNamespace(execute=execute)), ADMIN, [kept])
    assert HELD in statements[1]
