"""Exercise the workflow rollup projections without a database."""

from __future__ import annotations

from typing import Any

import pytest
import sqlglot
from sqlglot import exp
from sqlglot.executor import execute

from ge_api.services import analyze_queries as q
from ge_api.services.analyze_team import _workflow_steps
from ge_cli_core.task_layout import is_step_name


@pytest.fixture(params=[q.WORKFLOW_STEPS, q.TEAM_STEP_SEATS], ids=["solo", "team"])
def queries(request: pytest.FixtureRequest) -> dict[str, exp.Expression]:
    """Extract each subquery of the statement the board runs."""
    statement = sqlglot.parse_one(request.param, read="postgres")
    return {cte.alias: cte.this for cte in statement.find_all(exp.CTE)}


def test_reward_and_verifier_reads_are_scoped_to_one_grade(
    queries: dict[str, exp.Expression],
) -> None:
    """A board-wide join compared 9,000 reward rows with 9,000 verifier rows."""
    scopes = []
    for lateral in queries["rewards"].find_all(exp.Lateral):
        reads = set()
        for table in lateral.find_all(exp.Table):
            if table.name not in {"trial_rewards", "trials"}:
                continue
            source = table.find_ancestor(exp.Select)
            assert source is not None
            where = source.args.get("where")
            if where is None or not isinstance(where.this, exp.And):
                continue
            trial_id = exp.column("trial_id", table=table.alias_or_name)
            if trial_id.eq(exp.column("trial_id", table="o")) in where.this.flatten():
                reads.add(table.name)
        scopes.append(reads)
    assert {"trial_rewards", "trials"} in scopes


def test_replacement_contributes_its_own_step_names(
    queries: dict[str, exp.Expression],
) -> None:
    """A renamed step contributes once even when it has two dimensions."""
    phases = queries["phases"]
    for func in phases.find_all(exp.Anonymous):
        if func.name == "pg_column_compression":
            func.replace(exp.Null())
        elif func.name == "pg_column_size":
            func.replace(exp.Literal.number(4))
    rows = execute(
        phases,
        tables={
            "o": [
                dict(config="c", trial_id=2, root_trial_id=1, outcome_class="scored")
            ],
            "trial_actor_metric_projections": [
                dict(trial_id=1, kind="phase", phase=name) for name in ("old", "same")
            ],
            "verified_rewards": [
                dict(config="c", trial_id=2, phase=name, dimension=dimension)
                for name, dimension in (
                    ("same", "reward"),
                    ("new", "reward"),
                    ("new", "judge/quality"),
                )
            ],
        },
    ).rows
    assert sorted(rows) == [("c", 2, "new"), ("c", 2, "old"), ("c", 2, "same")]


def test_real_other_and_overflow_have_distinct_step_selectors(
    queries: dict[str, exp.Expression],
) -> None:
    """The client selects both workflow and seat rows by the step string."""
    assert is_step_name("__other__")
    fields = {e.alias_or_name: e for e in queries["step_metrics"].expressions}
    keys = execute(
        sqlglot.select(fields["step"]).from_("ts"),
        tables={"ts": [{"phase": "__other__"}, {"phase": None}]},
    ).rows
    rows = [
        {
            "config": "c",
            "seat_name": seat,
            "step": key,
            "trials": 1,
            "metric_trials": 1,
            "cost_usd_total": cost,
        }
        for (key,), cost in zip(keys, (9, 2), strict=True)
        for seat in (None, "lead")
    ]
    seat_row: dict[str, Any] = {"config": "c", "seat_name": "lead"}
    phases = _workflow_steps(rows, [seat_row])
    assert [(p["step"], p["cost_usd_total"]) for p in phases] == [
        ("__other__", 9),
        ("Other / overflow", 2),
    ]
    assert not is_step_name(phases[1]["step"])
    assert [s["step"] for s in seat_row["steps"]] == ["__other__", "Other / overflow"]


def test_grade_only_step_has_no_usage_coverage() -> None:
    """A grade without a matching projection has no measured usage."""
    row = {
        "config": "c",
        "step": "new",
        "seat_name": None,
        "trials": 1,
        "metric_trials": None,
        "dimensions": {"reward": {"mean": 0.75, "n": 1}},
    }
    (phase,) = _workflow_steps([row], [])
    assert phase["reward_mean"] == 0.75 and phase["reward_trials"] == 1
    assert "cost_coverage" not in phase and "ttft_trials" not in phase


def test_step_summary_uses_only_small_actor_documents(
    queries: dict[str, exp.Expression],
) -> None:
    """Keep compressed and oversized documents out of the command average."""
    fields = {e.alias_or_name: e for e in queries["step_metrics"].expressions}
    metric = fields["commands_mean"]
    cases = list(metric.find_all(exp.Case))
    assert len(cases) == 1
    guard = cases[0]
    guard.args["ifs"][0].set("true", exp.Literal.number(8))
    for func in guard.find_all(exp.Anonymous):
        func.replace(exp.column(func.name))
    rows = execute(
        sqlglot.select(guard).from_("am"),
        tables={
            "am": [
                dict(pg_column_compression=compression, pg_column_size=size)
                for compression, size in ((None, 2048), ("pglz", 128), (None, 2049))
            ]
        },
    ).rows
    assert rows == [(8,), (None,), (None,)]
