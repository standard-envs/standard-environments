"""Cost, tokens and time (2026-10-19): every report level gets a per-target usage table built by the
metrics extractor, the master may open every report file, and `run_setup` suggestions cite its numbers."""

from __future__ import annotations

import json
import statistics
from pathlib import Path

import ra_common
import ra_plan
from ra_test_support import TASK_PASSED_ONCE
from test_habits import _finish, _reports

# The platform fields one production execution carries (run.json, run group fe60e4ee, 2026-10-13).
USAGE = {
    "tokens_in": 15841066,
    "tokens_out": 242813,
    "tokens_cached": 14896052,
    "cost_measurement_source": "harbor_context",
}


def _two_targets(out, analyzed) -> tuple[list[dict], dict]:
    """Give every recorded execution platform usage, and add a second model with no cost recorded."""
    index = ra_common.load_index(out)
    for number, entry in enumerate(index["executions"]):
        entry.update(USAGE, cost_usd=1.25 + number)
    first = next(e for e in index["executions"] if e["task_id"] == TASK_PASSED_ONCE)
    other = {**first, "execution_id": "0" * 8 + first["execution_id"][8:], "model": "other/model", "cost_usd": None}
    # No retained files either, so the trajectory cannot fill in what the platform did not record.
    other["files"] = {**first["files"], "dir": "raw/never-downloaded"}
    other.update(tokens_in=None, tokens_out=None, tokens_cached=None)
    index["executions"].append(other)
    (out / ra_common.INDEX_NAME).write_text(json.dumps(index), encoding="utf-8")
    return [e for e in index["executions"] if e is not other], other


def _row(text: str, target: str) -> str:
    """The usage table's line for one target."""
    return next(line for line in text.splitlines() if line.startswith(f"| {target} |"))


def test_every_brief_carries_cost_tokens_and_time_per_target(analyzed, out, capsys):
    """The group and master briefs hold one usage row per target, with means and totals from the platform's
    values, and a target with nothing recorded reads unknown, never 0."""
    priced, other = _two_targets(out, analyzed)
    _reports(out, capsys, {"suggestions": [], "verdicts": []})
    master = Path(out / "briefs" / "master.md").read_text()
    groups = [p.read_text() for p in (out / "briefs").glob("group-*.md")]

    costs = [e["cost_usd"] for e in priced if e["harness"] == priced[0]["harness"] and e["model"] == priced[0]["model"]]
    row = _row(master, f"{priced[0]['harness']} · {priced[0]['model']}")
    assert f"${statistics.mean(costs):.2f}" in row and f"${sum(costs):.2f}" in row
    assert "15.8M" in row and "14.9M" in row and "243k" in row
    unknown = _row(master, f"{other['harness']} · {other['model']}")
    assert unknown.count("unknown") == 10 and "$0.00" not in unknown
    assert "## Cost and time" in master and all("## Cost and time" in g for g in groups)
    assert any(f"${priced[0]['cost_usd']:.2f}" in g for g in groups)


def test_metrics_exist_before_the_briefs_and_the_master_may_open_every_report_file(analyzed, out, capsys):
    """metrics.json is written when the briefs are, so the summary agents can read it, and the master
    brief lists the group analyses, the task analyses and the per-execution files beside the summaries."""
    assert ra_plan.main(["--out", str(out), "--json"]) == 0
    _reports(out, capsys, {"suggestions": [], "verdicts": []})
    master = Path(out / "briefs" / "master.md").read_text()

    assert (out / "metrics.json").is_file()
    assert str(out / "metrics.json") in master and str(out / ra_common.INDEX_NAME) in master
    assert str(out / ra_common.analysis_path(analyzed, TASK_PASSED_ONCE)) in master
    assert "analysis.md" in master and str(out / "facts") in master


def test_a_run_setup_suggestion_needs_no_habits_but_must_cite_a_number(analyzed, out, capsys):
    """A change to how the run is configured rests on the usage table, so it cites a number from it; it
    is published for the whole run, with no tasks or habits."""
    vague = {"where": "run_setup", "change": "Lower the reasoning effort.", "expect": "Cost drops."}
    for change in (vague["change"], "Use gpt-5 instead.", "Switch to gpt-5 mini."):
        _reports(out, capsys, {"suggestions": [{**vague, "change": change}], "verdicts": []})
        code, problems = _finish(out, capsys)
        assert code == 1
        assert (
            "SUMMARY.md: suggestion 1: a run_setup change cites the cost, token or time number it rests on" in problems
        )

    cited = {**vague, "change": "Run at medium effort: 64% of output tokens were thinking at $4.13 per execution."}
    _reports(out, capsys, {"suggestions": [cited], "verdicts": []})
    code, problems = _finish(out, capsys)
    assert code == 0, problems
    found = json.loads((out / "recommendations.json").read_text())["suggestions"]
    assert found[-1] == {
        "id": "run:1",
        "task_id": None,
        "task_version": None,
        "draft_revisions": [],
        "task": ra_common.WHOLE_RUN,
        "tasks": [],
        "habits": [],
        **cited,
    }
