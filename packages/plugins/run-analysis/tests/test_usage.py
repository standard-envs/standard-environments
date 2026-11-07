"""Cost, tokens and time (2026-10-19): every report level gets a per-target usage table built by the
metrics extractor, the master may open every report file, and `run_setup` suggestions cite its numbers."""

from __future__ import annotations

import json
import statistics
from pathlib import Path

import ra_common
import ra_metrics
import ra_plan
import ra_report
from ra_test_support import TASK_PASSED_ONCE, summary_of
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


def test_group_briefs_compare_configurations_and_the_master_names_broken_tasks(analyzed, out, capsys):
    """Each group brief sets one task's configurations side by side, and the master brief names
    every task or grader fault so a broken task is not read as a model weakness."""
    assert ra_plan.main(["--out", str(out), "--json"]) == 0
    _reports(out, capsys, {"suggestions": [], "verdicts": []})
    master = Path(out / "briefs" / "master.md").read_text()
    groups = [p.read_text() for p in (out / "briefs").glob("group-*.md")]
    assert groups and all("## Same task, other configurations" in g for g in groups)
    assert "no broken task is read as a model weakness" in master
    # Contrast QA (2026-11-06): a few overlapping attempts do not settle a setting's effect.
    # Review (Codex, PR 1594): rewards that do not overlap can still separate by chance.
    settled = "do not call a setting's effect settled, even when their rewards do not overlap"
    assert all(settled in " ".join(g.split()) for g in groups)


def test_metrics_exist_before_the_briefs_and_the_master_may_open_every_report_file(analyzed, out, capsys):
    """metrics.json is written when the briefs are, so the summary agents can read it, and the master
    brief lists the group analyses, the task analyses and the per-execution files beside the summaries."""
    assert ra_plan.main(["--out", str(out), "--json"]) == 0
    _reports(out, capsys, {"suggestions": [], "verdicts": []})
    master = Path(out / "briefs" / "master.md").read_text()

    assert (out / "metrics.json").is_file()
    assert str(out / "metrics.json") in master and str(out / ra_common.INDEX_NAME) in master
    assert str(out / summary_of(analyzed, TASK_PASSED_ONCE)) in master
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


def test_two_writers_of_one_file_do_not_take_each_others_temporary_file(tmp_path, monkeypatch):
    """Review (Codex P1, #1107): up to three group steps run at once and each writes metrics.json; a shared
    `.part` path let one writer's replace take the other's file, which then failed with FileNotFoundError."""
    target, replace, nested = tmp_path / "metrics.json", ra_common.os.replace, []

    def replace_after_another_writer(source, dest):
        """Let a second writer finish between this writer's write and its replace."""
        if not nested:
            nested.append(True)
            ra_common.write_text(target, "theirs\n")
        replace(source, dest)

    monkeypatch.setattr(ra_common.os, "replace", replace_after_another_writer)
    ra_common.write_text(target, "mine\n")
    assert target.read_text() == "mine\n" and [p.name for p in tmp_path.iterdir()] == ["metrics.json"]


def test_one_groups_step_reads_only_its_own_executions_files(analyzed, out, capsys, monkeypatch):
    """Review (Codex P2, #1107): each `groups --capability` step read every execution's files, twice, so the
    work grew with tasks times groups. It now reads only its group's, once metrics.json is current."""
    _reports(out, capsys, {"suggestions": [], "verdicts": []})
    run = ra_report.Run(out)
    capability, task_ids = next(iter(run.capabilities().items()))
    mine = {e["execution_id"] for t in task_ids for e in run.by_task[t]}
    read, extract = [], ra_metrics.execution
    monkeypatch.setattr(ra_metrics, "execution", lambda o, e: read.append(e["execution_id"]) or extract(o, e))
    (out / "sections" / capability / "summary.md").unlink()

    assert ra_report.main(["groups", "--out", str(out), "--capability", capability, "--json"]) == 0
    assert read and set(read) <= mine and len(read) == len(set(read))


def test_a_run_projects_its_executions_once(analyzed, out):
    """Review (#1139): Run built the task x configuration units, then `rounds` built them again, so
    every execution was held twice. The task-wide lists now hold the units' own executions."""
    run = ra_report.Run(out)
    projected = {id(e) for unit in run.units.values() for e in unit["executions"]}
    by_task = [e for executions in run.by_task.values() for e in executions]
    assert by_task and {id(e) for e in by_task} == projected
