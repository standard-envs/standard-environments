"""ra_report: the numbers, the capability-group and master briefs, the CSV and the final check."""

from __future__ import annotations

import csv
import io
import json
import re
from pathlib import Path

import ra_check
import ra_common
import ra_fetch
import ra_metrics
import ra_plan
import ra_report
from ra_test_support import (
    ANALYSIS_599006A8,
    EARLY,
    LATE,
    RERUN,
    TASK_FAILED_THEN_PASSED,
    TASK_NEVER_PASSED,
    TASK_PASSED_ONCE,
    WORLD,
    block_for,
    fetch,
    summary_of,
    task_units,
    write_analysis,
)

MARKER = re.compile(r"<!-- built-from: [0-9a-f]{16} -->")
WRITE_PATH = re.compile(r"`(/[^`]+\.md)`")


def report(step, out, capsys, *extra):
    """Run one ra_report step and return (exit code, printed JSON)."""
    capsys.readouterr()
    code = ra_report.main([step, "--out", str(out), "--json", *extra])
    return code, json.loads(capsys.readouterr().out)


def block_config(index, task_id):
    """The configuration of *task_id*'s only page."""
    return ra_common.configuration(next(e for e in index["executions"] if e["task_id"] == task_id))


def rows(out):
    """results.csv parsed back into dict rows."""
    return list(csv.DictReader(io.StringIO((out / "results.csv").read_text())))


def write_as_agent(brief_path, names):
    """Do what a report agent does: write each named output file starting with the brief's marker."""
    text = Path(brief_path).read_text()
    marker = MARKER.search(text).group(0)
    written = [path for path in WRITE_PATH.findall(text) if path.endswith(names)]
    assert len(set(written)) == len(names)
    for path in set(written):
        # The master copies the brief's unanalyzed tasks under "Tasks not analyzed", as the brief asks.
        missing = text.split("## Tasks without a valid analysis\n\n", 1)[-1].split("\n\n", 1)[0]
        listed = (
            f"\n## Tasks not analyzed\n\n{missing}\n"
            if path.endswith("SUMMARY.md") and missing.startswith("- ")
            else ""
        )
        Path(path).write_text(f"{marker}\n\n# Report\n\nBuilt from {brief_path}.\n{listed}")


def evidence(out, path="raw/evidence.json"):
    """A file retained under the analysis output, and the evidence list that cites it."""
    target = out / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("{}")
    return [{"path": path, "locator": "line 3"}]


def with_issue(out, index, task_id, finding, locator="line 3"):
    """*task_id*'s correct analysis with every attempt naming one broken-environment issue, and its
    summary one stacked-prompt realism miss."""
    block = block_for(index, task_id)
    cited = [{**evidence(out)[0], "locator": locator}]
    issue = {"kind": "environment_defect", "owner": "environment", "finding": finding, "evidence": cited}
    for entry in block["executions"]:
        entry["issues"] = [issue]
    block["realism"] = [{"point": "stacked_prompt", "finding": "It asks for three reports.", "evidence": cited}]
    return block


def write_all_reports(out, capsys):
    """Run the group and master steps, writing every report they ask for; returns the briefs written."""
    _, groups = report("groups", out, capsys)
    for brief in groups["briefs"]:
        write_as_agent(brief, ("draft-analysis.md", "draft-summary.md"))
    _, master = report("master", out, capsys)
    if master["brief"]:
        write_as_agent(master["brief"], ("draft-SUMMARY.md",))
    return groups["briefs"], master["brief"]


def test_group_and_master_briefs_carry_the_issues_and_ask_nothing_about_cost_or_suggestions(analyzed, out, capsys):
    """Analyze rework (2026-11-21): the briefs drop the cost table and every request for a suggestion,
    and hand the analysts the issues the task analyses met, merged by task, owner and kind."""
    write_analysis(
        out, analyzed, TASK_FAILED_THEN_PASSED, with_issue(out, analyzed, TASK_FAILED_THEN_PASSED, "No git.")
    )
    groups, master = write_all_reports(out, capsys)
    assert groups and master
    name = ra_common.display_name(analyzed["tasks"][TASK_FAILED_THEN_PASSED]["name"])
    texts = {brief: Path(brief).read_text() for brief in (*groups, master)}
    for brief, text in texts.items():
        assert "Cost, tokens and time" not in text and "suggestions" not in text and "{{" not in text, brief
    issue_row = f"| {name} | environment | Broken environment | 2 | 1 | No git. |"
    assert issue_row in texts[master] and any(issue_row in text for text in texts.values() if text != texts[master])
    assert "| environment | 1 |" in texts[master]


def test_csv_has_one_line_per_execution_and_the_agreed_columns(analyzed, out, capsys):
    """Csv has one line per execution and the agreed columns."""
    _, printed = report("finish", out, capsys)
    lines = rows(out)
    assert len(lines) == printed["csv_lines"] == len(analyzed["executions"]) == 7
    assert tuple(lines[0]) == (
        "benchmark_id",
        "capability_key",
        "capability_label",
        "task_id",
        "task_name",
        "harness",
        "model",
        "configuration",
        "round",
        "run_group_id",
        "attempt_number",
        "job_id",
        "trial_id",
        "started_at",
        "outcome",
        "reward",
        "passed",
        "pass_rule",
        "task_status",
        "platform_signal",
        "error_type",
        "failure_mode",
        "own_score",
        "grader_gap",
        "grader_rating",
        "worst_tier",
        "what_changed",
        "analysis_path",
        "attempt_path",
        "observations",
        "invented_claim",
        "invented_claim_detail",
        "invented_claim_schema",
    )
    rerun = next(r for r in lines if r["task_id"] == TASK_FAILED_THEN_PASSED and r["round"] == "2")
    # Review (run-analysis 0.9.0): the results page tells a task's configurations apart by this.
    assert rerun["configuration"] == task_units(analyzed, TASK_FAILED_THEN_PASSED)[0]["configuration"]
    assert (rerun["outcome"], rerun["reward"], rerun["passed"], rerun["task_status"]) == (
        "scored",
        "0.78",
        "True",
        "passed after a rerun",
    )
    diagnosis = tuple(rerun[k] for k in ("error_type", "own_score", "grader_gap", "grader_rating", "worst_tier"))
    assert diagnosis == ("", "0.78", "0.0", "great", "") and rerun["run_group_id"] == RERUN
    first = next(r for r in lines if r["task_id"] == TASK_FAILED_THEN_PASSED and r["round"] == "1")
    assert (first["outcome"], first["reward"], first["trial_id"], first["error_type"]) == (
        "failed",
        "",
        "",
        "infra_error",
    )
    assert first["what_changed"] == rerun["what_changed"] == "The rerun pulled the image and the agent finished."
    assert first["analysis_path"] == summary_of(analyzed, TASK_FAILED_THEN_PASSED)


def test_phrases_with_commas_quotes_and_line_breaks_survive_the_csv(analyzed, out, capsys):
    """Phrases with commas quotes and line breaks survive the csv."""
    block = block_for(analyzed, TASK_PASSED_ONCE)
    block["executions"][0]["failure_mode"] = 'quoted "exact" figures, with units; kept notes\nacross steps'
    write_analysis(out, analyzed, TASK_PASSED_ONCE, block)
    report("finish", out, capsys)
    (line,) = [r for r in rows(out) if r["task_id"] == TASK_PASSED_ONCE]
    assert line["failure_mode"] == 'quoted "exact" figures, with units; kept notes\nacross steps'


def test_invented_claim_csv_preserves_true_false_null_and_absent(analyzed, out, capsys):
    """results.csv exports explicit true/false/null with schema 1 and keeps absent reports unknown."""
    cited = evidence(out)
    block_true = block_for(analyzed, TASK_FAILED_THEN_PASSED)
    block_true["executions"][0]["invented_claim"] = {
        "assessment": True,
        "claim": "Claimed clean run.",
        "source_says": "Image pull failed.",
        "evidence": cited,
    }
    block_true["executions"][1]["invented_claim"] = {
        "assessment": False,
        "claim": "",
        "source_says": "",
        "evidence": [],
    }
    write_analysis(out, analyzed, TASK_FAILED_THEN_PASSED, block_true)

    block_null = block_for(analyzed, TASK_PASSED_ONCE)
    block_null["executions"][0]["invented_claim"] = {"assessment": None}
    write_analysis(out, analyzed, TASK_PASSED_ONCE, block_null)

    write_all_reports(out, capsys)
    assert report("finish", out, capsys)[0] == 0
    by_task = rows(out)
    r_true = next(r for r in by_task if r["task_id"] == TASK_FAILED_THEN_PASSED and r["round"] == "1")
    r_false = next(r for r in by_task if r["task_id"] == TASK_FAILED_THEN_PASSED and r["round"] == "2")
    r_null = next(r for r in by_task if r["task_id"] == TASK_PASSED_ONCE)
    r_absent = next(r for r in by_task if r["task_id"] not in (TASK_FAILED_THEN_PASSED, TASK_PASSED_ONCE))

    assert (r_true["invented_claim"], r_true["invented_claim_schema"]) == ("True", "1")
    assert json.loads(r_true["invented_claim_detail"])["evidence"] == cited
    assert (r_false["invented_claim"], r_false["invented_claim_schema"]) == ("False", "1")
    assert (r_null["invented_claim"], r_null["invented_claim_schema"]) == ("", "1")
    assert json.loads(r_null["invented_claim_detail"]) == {"assessment": None}
    # Old/unassessed reports without the field stay unknown (empty), never coerced to False.
    assert (r_absent["invented_claim"], r_absent["invented_claim_detail"], r_absent["invented_claim_schema"]) == (
        "",
        "",
        "",
    )
    metrics = json.loads((out / "metrics.json").read_text())
    assert metrics["invented_claim_schema"] == ra_common.INVENTED_CLAIM_SCHEMA
    assert metrics["producer"] == f"run-analysis@{ra_common.plugin_version()}"
    m_true = next(e for e in metrics["executions"] if e["execution_id"] == block_true["executions"][0]["execution_id"])
    assert m_true["findings"]["invented_claim"]["assessment"] is True
    m_absent = next(e for e in metrics["executions"] if e["task_id"] == r_absent["task_id"])
    assert "invented_claim" not in m_absent["findings"]


def test_invalid_analysis_keeps_its_fact_columns_and_fails_the_final_check(analyzed, out, capsys):
    """Invalid analysis keeps its fact columns and fails the final check."""
    (out / summary_of(analyzed, TASK_FAILED_THEN_PASSED)).write_text("no block\n")
    write_all_reports(out, capsys)
    code, printed = report("finish", out, capsys)
    assert code == 1
    assert [p for p in printed["problems"] if summary_of(analyzed, TASK_FAILED_THEN_PASSED) in p and "invalid" in p]
    lines = [r for r in rows(out) if r["task_id"] == TASK_FAILED_THEN_PASSED]
    assert [(r["round"], r["outcome"]) for r in lines] == [("1", "failed"), ("2", "scored")]
    # Its failed execution is recorded as a failure of the analysis; the passed one has no type.
    assert [(r["error_type"], r["own_score"], r["grader_rating"]) for r in lines] == [
        ("(not analyzed)", "", ""),
        ("", "", ""),
    ]


def test_an_app_jobs_partial_check_files_the_report_and_names_each_unanalyzed_task(analyzed, out, capsys):
    """Principal, Q3 (2026-10-18): an app job's check accepts tasks left pending or invalid,
    records them as not analyzed, and the master brief names them for SUMMARY.md."""
    path = summary_of(analyzed, TASK_FAILED_THEN_PASSED)
    (out / path).write_text("no block\n")
    _, master = write_all_reports(out, capsys)
    brief = Path(master).read_text()

    strict, _ = report("finish", out, capsys)
    code, printed = report("finish", out, capsys, "--partial")

    assert strict == 1
    assert code == 0 and printed["problems"] == [] and printed["unanalyzed"] == [path]
    assert f"- `{path}`: invalid" in brief and "## Tasks not analyzed" in brief


def test_capability_group_brief_numbers_equal_the_csv(analyzed, out, capsys):
    """Capability group brief numbers equal the csv."""
    _, groups = report("groups", out, capsys)
    report("finish", out, capsys)
    lines = rows(out)
    assert len(groups["briefs"]) == len({r["capability_key"] for r in lines})
    for brief in groups["briefs"]:
        text = Path(brief).read_text()
        capability = re.search(r"group-(.+)\.md$", brief).group(1)
        mine = [r for r in lines if r["capability_key"] == capability]
        assert f"| Executions that ran | {len(mine)} |" in text
        assert f"| Executions passed | {sum(r['passed'] == 'True' for r in mine)} |" in text
        assert f"| Executions failed | {sum(r['outcome'] == 'failed' for r in mine)} |" in text
        for number in {r["round"] for r in mine}:
            ran = [r for r in mine if r["round"] == number]
            assert f"| {number} | {len(ran)} | {sum(r['passed'] == 'True' for r in ran)} |" in text
        for status in {r["task_status"] for r in mine}:
            assert f"| Tasks: {status} | {len({r['task_id'] for r in mine if r['task_status'] == status})} |" in text
        for error_type in {r["error_type"] for r in mine if r["error_type"]}:
            assert f"| {error_type} | {sum(r['error_type'] == error_type for r in mine)} |" in text
        for path in {r["analysis_path"] for r in mine}:
            assert str(out / path) in text
        assert "{{" not in text and "Do not start another agent" in text


def test_task_that_never_ran_is_counted_as_such_and_has_no_csv_line(api, out, capsys):
    """Task that never ran is counted as such and has no csv line."""
    index = fetch(out, LATE)
    for task_id, executions in ra_common.rounds(index).items():
        if executions:
            write_analysis(out, index, task_id)
    write_all_reports(out, capsys)
    _, master = report("master", out, capsys)
    assert master["brief"] is None
    text = (out / "briefs" / "master.md").read_text()
    assert "| Tasks: never ran | 1 |" in text and "| Tasks | 2 |" in text and "| Executions that ran | 1 |" in text
    code, printed = report("finish", out, capsys)
    assert code == 0 and printed["problems"] == []
    assert [r["task_id"] for r in rows(out)] != [] and TASK_NEVER_PASSED not in [r["task_id"] for r in rows(out)]


def test_rewriting_one_task_analysis_redoes_its_group_reports_and_the_master_only(api, out, capsys):
    """Rewriting one task analysis redoes its group reports and the master only."""
    index = fetch(out, EARLY, RERUN)
    assert (
        index["tasks"][TASK_PASSED_ONCE]["capability_key"] != index["tasks"][TASK_FAILED_THEN_PASSED]["capability_key"]
    )
    for task_id in index["tasks"]:
        write_analysis(out, index, task_id)
    first_groups, first_master = write_all_reports(out, capsys)
    assert len(first_groups) == len(ra_report.Run(out).capabilities()) and first_master
    assert write_all_reports(out, capsys) == ([], None)

    block = block_for(index, TASK_PASSED_ONCE)
    block["executions"][0]["failure_mode"] = "flagged every anomalous login"
    write_analysis(out, index, TASK_PASSED_ONCE, block)
    _, groups = report("groups", out, capsys)
    assert groups["briefs"] == [str(out / "briefs" / f"group-{index['tasks'][TASK_PASSED_ONCE]['capability_key']}.md")]
    assert index["tasks"][TASK_FAILED_THEN_PASSED]["capability_key"] in groups["reused"]
    assert report("finish", out, capsys)[0] == 1
    write_as_agent(groups["briefs"][0], ("draft-analysis.md", "draft-summary.md"))
    _, master = report("master", out, capsys)
    assert master["brief"] == str(out / "briefs" / "master.md")
    write_as_agent(master["brief"], ("draft-SUMMARY.md",))
    assert report("finish", out, capsys)[0] == 0


def test_new_execution_makes_the_task_its_group_and_the_master_out_of_date(analyzed, out, capsys):
    """New execution makes the task its group and the master out of date."""
    write_all_reports(out, capsys)
    assert report("finish", out, capsys)[0] == 0
    fetch(out, LATE)
    code, printed = report("finish", out, capsys)
    assert code == 1 and len(rows(out)) == 8
    assert [p for p in printed["problems"] if "pending (" in p and "no analysis file yet" in p]
    assert [p for p in printed["problems"] if p.endswith("analysis.md: missing, or built from older task analyses")]
    assert [p for p in printed["problems"] if p.startswith("SUMMARY.md")]


def test_a_task_analysis_edited_after_its_group_brief_is_repaired_by_the_groups_and_master_steps(analyzed, out, capsys):
    """One helper's late edit stales the group's marker; the steps' repair path clears the check."""
    write_all_reports(out, capsys)
    assert report("finish", out, capsys)[0] == 0
    attempt = next((out / "sections").rglob("attempt-1.md"))
    attempt.write_text(attempt.read_text() + "\nCorrected after the group report was written.\n")
    code, printed = report("finish", out, capsys)
    stale = [p for p in printed["problems"] if p.startswith("sections/")]
    assert code == 1 and stale and all(p.endswith("built from older task analyses") for p in stale)
    briefs, master = write_all_reports(out, capsys)
    assert briefs and master and report("finish", out, capsys)[0] == 0


def test_final_check_fails_when_a_group_has_an_analysis_but_no_summary(analyzed, out, capsys):
    """Final check fails when a group has an analysis but no summary."""
    write_all_reports(out, capsys)
    capability = analyzed["tasks"][TASK_PASSED_ONCE]["capability_key"]
    (out / "sections" / capability / "summary.md").unlink()
    code, printed = report("finish", out, capsys)
    assert (
        code == 1
        and f"sections/{capability}/summary.md: missing, or built from older task analyses" in printed["problems"]
    )


def test_single_job_writes_the_csv_and_no_group_or_master_brief(api, out, capsys):
    """Single job writes the csv and no group or master brief."""
    job_id = next(key.split("/")[2] for key in WORLD if key.startswith("/jobs/36b2c522"))
    assert ra_fetch.main(["--job", job_id, "--out", str(out), "--json"]) == 0
    index = ra_common.load_index(out)
    write_analysis(out, index, TASK_PASSED_ONCE)
    assert report("groups", out, capsys)[1]["briefs"] == [] and report("master", out, capsys)[1]["brief"] is None
    code, printed = report("finish", out, capsys)
    assert code == 0 and printed["csv_lines"] == 1 and not (out / "briefs").exists()
    assert rows(out)[0]["run_group_id"] == "" and rows(out)[0]["benchmark_id"] == ""


def test_a_partial_summary_that_leaves_out_an_unanalyzed_task_is_sent_back(analyzed, out, capsys):
    """Codex (PR 1054): the report must name each task it could not analyze, so a master
    summary that drops the section is a SUMMARY.md problem, briefed again like the rest."""
    path = summary_of(analyzed, TASK_FAILED_THEN_PASSED)
    (out / path).write_text("no block\n")
    write_all_reports(out, capsys)
    summary = ra_common.draft(out / "SUMMARY.md")
    assert "## Tasks not analyzed" in summary.read_text()
    summary.write_text(summary.read_text().replace("## Tasks not analyzed", "## Notes"))

    code, printed = report("finish", out, capsys, "--partial")

    assert code == 1
    assert printed["problems"] == [f"SUMMARY.md: does not name {path} under Tasks not analyzed"]


def test_a_one_job_partial_report_names_its_missing_analysis_instead_of_linking_it(api, out, capsys):
    """Review (PR B): a one-job app run with no analysis files under --partial, but its
    SUMMARY.md names the task as not analyzed rather than linking a file that is absent."""
    job_id = next(key.split("/")[2] for key in WORLD if key.startswith("/jobs/36b2c522"))
    assert ra_fetch.main(["--job", job_id, "--out", str(out), "--json"]) == 0
    index = ra_common.load_index(out)
    path = summary_of(index, TASK_PASSED_ONCE)

    code, printed = report("finish", out, capsys, "--partial")

    summary = (out / "SUMMARY.md").read_text()
    assert code == 0 and printed["unanalyzed"] == [path]
    assert "## Tasks not analyzed" in summary and f"- `{path}`: pending" in summary
    assert summary.split("## The analysis")[1].split("##")[0].strip() == "(none is valid)"


def test_single_task_summary_uses_one_compact_table_without_zero_only_rows(api, out, capsys):
    """STA-119: a single-task SUMMARY.md condenses stats into one tight table instead of six tables."""
    job_id = next(key.split("/")[2] for key in WORLD if key.startswith("/jobs/36b2c522"))
    assert ra_fetch.main(["--job", job_id, "--out", str(out), "--json"]) == 0
    index = ra_common.load_index(out)
    block = block_for(index, TASK_PASSED_ONCE)
    cited = evidence(out)
    block["executions"][0] |= {
        "own_score": 0.88,
        "failures": [{"tier": 2, "item": "totals", "output_said": "12", "source_says": "14", "evidence": cited}],
        "grader": {"rating": "fair", "missed": []},
        "issues": [{"kind": "environment_defect", "owner": "environment", "finding": "No git.", "evidence": cited}],
    }
    write_analysis(out, index, TASK_PASSED_ONCE, block)

    code, _ = report("finish", out, capsys)

    assert code == 0
    summary = (out / "SUMMARY.md").read_text()
    assert "| Field | Value |" in summary
    assert "| Measure | Count |" not in summary
    assert "| Analyzed attempts | Count |" not in summary
    assert "| Tasks by their worst failure across attempts | Tasks |" not in summary
    assert "| Issues by owner, one per task and kind | Count |" not in summary
    assert "| Attempts | 1 ran · 1 scored · 1 passed |" in summary
    assert "| Mean reward | 1.0 |" in summary
    assert "| Analyzed | 1 of 1 |" in summary
    assert "| Worst failure | Tier 2, Professional conduct |" in summary
    assert "| Grader | Fair (gap 0.12) |" in summary
    assert "| Issues by owner | environment: 1 |" in summary


def test_single_task_compact_summary_records_errors_and_unanalyzed_state(api, out, capsys):
    """STA-119: compact single-task summary shows Error types for failed runs and 0 of N when unanalyzed."""
    job_id = next(key.split("/")[2] for key in WORLD if key.startswith("/jobs/36b2c522"))
    assert ra_fetch.main(["--job", job_id, "--out", str(out), "--json"]) == 0
    index = ra_common.load_index(out)
    execution = index["executions"][0]
    execution["outcome"] = "failed"
    execution["reward"] = None
    execution["passed"] = False
    ra_common.write_json(out / ra_common.INDEX_NAME, index)

    code, _ = report("finish", out, capsys, "--partial")

    assert code == 0
    summary = (out / "SUMMARY.md").read_text()
    assert "| Attempts | 1 ran · 1 failed |" in summary
    assert "| Error types | (not analyzed): 1 |" in summary
    assert "| Analyzed | 0 of 1 |" in summary
    assert "| Worst failure |" not in summary
    assert "## Tasks not analyzed" in summary

    block = block_for(index, TASK_PASSED_ONCE)
    error_type = block["executions"][0]["error_type"]
    write_analysis(out, index, TASK_PASSED_ONCE, block)
    code, _ = report("finish", out, capsys)
    assert code == 0
    analyzed_summary = (out / "SUMMARY.md").read_text()
    assert error_type and f"| Error types | {error_type}: 1 |" in analyzed_summary
    assert "| Analyzed | 1 of 1 |" in analyzed_summary
    assert "| Worst failure | none |" in analyzed_summary
    assert "| Grader | unrated |" in analyzed_summary
    assert "| Issues by owner | none |" in analyzed_summary


def test_single_task_compact_summary_handles_ungraded_attempt(api, out, capsys):
    """STA-119: compact single-task summary shows ungraded count and omits Mean reward when ungraded."""
    job_id = next(key.split("/")[2] for key in WORLD if key.startswith("/jobs/36b2c522"))
    assert ra_fetch.main(["--job", job_id, "--out", str(out), "--json"]) == 0
    index = ra_common.load_index(out)
    execution = index["executions"][0]
    execution["outcome"] = "ungraded"
    execution["reward"] = None
    execution["passed"] = False
    ra_common.write_json(out / ra_common.INDEX_NAME, index)
    write_analysis(out, index, TASK_PASSED_ONCE)

    code, _ = report("finish", out, capsys)

    assert code == 0
    summary = (out / "SUMMARY.md").read_text()
    assert "| Attempts | 1 ran · 1 ungraded |" in summary
    assert "| Mean reward |" not in summary


def test_single_task_compact_summary_renders_custom_pass_rule(api, out, capsys):
    """STA-119: compact single-task summary renders a configured pass_bar threshold verbatim."""
    job_id = next(key.split("/")[2] for key in WORLD if key.startswith("/jobs/36b2c522"))
    assert ra_fetch.main(["--job", job_id, "--out", str(out), "--json"]) == 0
    index = ra_common.load_index(out)
    index["pass_bar"] = 0.8
    ra_common.write_json(out / ra_common.INDEX_NAME, index)
    write_analysis(out, index, TASK_PASSED_ONCE)

    code, _ = report("finish", out, capsys)

    assert code == 0
    summary = (out / "SUMMARY.md").read_text()
    assert "| Pass rule | reward 0.8 or more |" in summary


def test_single_task_compact_summary_aggregates_multiple_attempts(api, out, capsys):
    """STA-119: compact single-task summary aggregates multi-attempt grader ratings and mean gap."""
    job_id = next(key.split("/")[2] for key in WORLD if key.startswith("/jobs/36b2c522"))
    assert ra_fetch.main(["--job", job_id, "--out", str(out), "--json"]) == 0
    index = ra_common.load_index(out)
    first = index["executions"][0]
    second = {**first, "execution_id": "exec-second-attempt", "attempt_number": 2, "reward": 0.5}
    index["executions"].append(second)
    ra_common.write_json(out / ra_common.INDEX_NAME, index)
    block = block_for(index, TASK_PASSED_ONCE)
    cited = evidence(out)
    block["executions"][0] |= {"own_score": 0.90, "grader": {"rating": "good", "missed": []}}
    block["executions"][1] |= {
        "own_score": 0.36,
        "failures": [{"tier": 1, "item": "wrong answer", "output_said": "A", "source_says": "B", "evidence": cited}],
        "grader": {"rating": "fair", "missed": []},
    }
    write_analysis(out, index, TASK_PASSED_ONCE, block)

    code, _ = report("finish", out, capsys)

    assert code == 0
    summary = (out / "SUMMARY.md").read_text()
    assert "| Attempts | 2 ran · 2 scored · 2 passed |" in summary
    assert "| Analyzed | 2 of 2 |" in summary
    assert "| Worst failure | Tier 1, Domain reasoning |" in summary
    assert "| Grader | 1 Good, 1 Fair (gap 0.12) |" in summary


def test_csv_is_byte_identical_across_runs_and_complete_only_with_all_three_levels(analyzed, out, capsys):
    """Csv is byte identical across runs and complete only with all three levels."""
    assert report("finish", out, capsys)[0] == 1
    first = (out / "results.csv").read_bytes()
    write_all_reports(out, capsys)
    assert report("finish", out, capsys)[0] == 0
    assert (out / "results.csv").read_bytes() == first
    assert "MB downloaded" in (out / "briefs" / "master.md").read_text()


def test_text_cells_that_a_spreadsheet_would_run_as_a_formula_are_neutralised(analyzed, out, capsys):
    """Text cells that a spreadsheet would run as a formula are neutralised."""
    block = block_for(analyzed, TASK_PASSED_ONCE)
    block["executions"][0]["failure_mode"] = '=HYPERLINK("http://x","click")'
    block["what_changed"] = "-2+3"
    write_analysis(out, analyzed, TASK_PASSED_ONCE, block)
    report("finish", out, capsys)
    (line,) = [r for r in rows(out) if r["task_id"] == TASK_PASSED_ONCE]
    assert line["failure_mode"] == "'" + '=HYPERLINK("http://x","click")'
    assert line["what_changed"] == "'-2+3"
    assert line["reward"] == "1.0"


def test_group_step_can_brief_one_capability_group_alone(analyzed, out, capsys):
    """Group step can brief one capability group alone."""
    capability = analyzed["tasks"][TASK_PASSED_ONCE]["capability_key"]
    capsys.readouterr()
    assert ra_report.main(["groups", "--out", str(out), "--capability", capability, "--json"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["briefs"] == [str(out / "briefs" / f"group-{capability}.md")]


def test_a_task_run_on_two_models_is_counted_once_and_passes_when_either_model_passed(analyzed, out):
    """A task run on two models is counted once and passes when either model passed."""
    index = ra_common.load_index(out)
    first = next(e for e in index["executions"] if e["task_id"] == TASK_PASSED_ONCE)
    other = {
        **first,
        "execution_id": "0" * 8 + first["execution_id"][8:],
        "model": "other/model",
        "passed": False,
        "outcome": "failed",
        "reward": None,
    }
    index["executions"].append(other)
    (out / ra_common.INDEX_NAME).write_text(json.dumps(index), encoding="utf-8")
    run = ra_report.Run(out)
    stats = run.stats(list(index["tasks"]))
    assert sum(stats["statuses"].values()) == stats["tasks"] == len(index["tasks"])
    assert run.stats([TASK_PASSED_ONCE])["statuses"]["passed in the first round"] == 1
    assert run.stats([TASK_PASSED_ONCE])["statuses"]["never passed"] == 0


def test_report_briefs_name_draft_files_and_the_next_step_moves_them_to_their_final_names(analyzed, out, capsys):
    """Report briefs name draft files and the next step moves them to their final names."""
    group_briefs, master_brief = write_all_reports(out, capsys)
    for brief in group_briefs:
        capability = re.search(r"group-(.+)\.md$", brief).group(1)
        text = Path(brief).read_text()
        assert all(
            f"`{ra_common.draft(path)}`" in text and f"`{path}`" not in text
            for path in ra_common.group_files(out.resolve(), capability)
        )
    assert f"`{ra_common.draft(out.resolve() / 'SUMMARY.md')}`" in Path(master_brief).read_text()
    code, printed = report("finish", out, capsys)
    assert code == 0 and printed["problems"] == []
    assert (out / "SUMMARY.md").is_file() and not list(out.rglob("draft-*"))


def test_finish_counts_csv_rows_even_when_a_cell_holds_a_line_break(analyzed, out, capsys):
    """Finish counts csv rows even when a cell holds a line break."""
    block = block_for(analyzed, TASK_PASSED_ONCE)
    block["executions"][0]["failure_mode"] = "first line\nsecond line"
    write_analysis(out, analyzed, TASK_PASSED_ONCE, block)
    write_all_reports(out, capsys)
    _, printed = report("finish", out, capsys)
    assert printed["csv_lines"] == len(rows(out)) == printed["executions"]


def test_finish_merges_a_tasks_issues_across_attempts_and_keeps_its_realism_misses(analyzed, out, capsys):
    """Analyze rework (2026-11-21): findings.json holds one issue row per task, owner and kind with each
    attempt's finding and evidence once, and one realism row per task and point; `misses` stays empty."""
    block = with_issue(out, analyzed, TASK_FAILED_THEN_PASSED, "No git.")
    (unit,) = task_units(analyzed, TASK_FAILED_THEN_PASSED)
    first, later = (e["execution_id"] for e in unit["executions"])
    entry = next(item for item in block["executions"] if item["execution_id"] == later)
    cited = [{"path": "raw/evidence.json", "locator": "line 9"}]
    entry["issues"] = [{**entry["issues"][0], "finding": "git is missing again.", "evidence": cited}]
    write_analysis(out, analyzed, TASK_FAILED_THEN_PASSED, block)
    write_all_reports(out, capsys)
    report("finish", out, capsys)
    found = json.loads((out / "findings.json").read_text(encoding="utf-8"))
    task = {"task_id": TASK_FAILED_THEN_PASSED, "task": analyzed["tasks"][TASK_FAILED_THEN_PASSED]["name"]}
    configuration = block_config(analyzed, TASK_FAILED_THEN_PASSED)
    assert (found["schema"], found["misses"]) == (1, [])
    assert found["issues"] == [
        {
            **task,
            "owner": "environment",
            "kind": "environment_defect",
            "label": "Broken environment",
            "findings": ["No git.", "git is missing again."],
            "configurations": [configuration],
            "executions": [first, later],
            "evidence": [{"path": "raw/evidence.json", "locator": "line 3"}, *cited],
        }
    ]
    assert found["realism"] == [
        {
            **task,
            "point": "stacked_prompt",
            "label": "A stacked prompt",
            "want": False,
            "findings": ["It asks for three reports."],
            "configurations": [configuration],
            "evidence": [{"path": "raw/evidence.json", "locator": "line 3"}],
        }
    ]


def test_an_attempts_own_score_rating_and_worst_tier_reach_the_csv_and_the_numbers(analyzed, out, capsys):
    """Analyze rework (2026-11-21): a pass the analyst scores 0.88 against the grader's 1.0, with one
    Tier 2 failure, is a 0.12 gap rated fair, counted under Tier 2 and written to its CSV line."""
    block = block_for(analyzed, TASK_PASSED_ONCE)
    failure = {"tier": 2, "item": "totals", "output_said": "12", "source_says": "14", "evidence": evidence(out)}
    block["executions"][0] |= {"own_score": 0.88, "failures": [failure], "grader": {"rating": "fair", "missed": []}}
    write_analysis(out, analyzed, TASK_PASSED_ONCE, block)
    report("finish", out, capsys)
    (line,) = [r for r in rows(out) if r["task_id"] == TASK_PASSED_ONCE]
    assert (line["own_score"], line["grader_gap"], line["grader_rating"], line["worst_tier"]) == (
        "0.88",
        "0.12",
        "fair",
        "2",
    )
    numbers = ra_report.Run(out).diagnosis_markdown([TASK_PASSED_ONCE])
    assert "| Worst failure Tier 2, Professional conduct | 1 |" in numbers
    assert "| Grader rated Fair | 1 |" in numbers
    assert "| Mean gap between the grader's score and the analyst's | 0.12 over 1 attempts |" in numbers
    assert "| Tier 2, Professional conduct: a bonus | 1 |" in numbers


def test_an_analysis_that_leaves_out_its_issues_and_realism_is_held_back_and_finish_still_runs(analyzed, out, capsys):
    """Review (Sonnet, PR B, then Devin on #2608): the check names an absent `issues` or `realism` list,
    so the app's finish (`--partial`) records the task as not analyzed and exits 0 without a KeyError."""
    block = block_for(analyzed, TASK_PASSED_ONCE)
    for entry in block["executions"]:
        entry.pop("issues")
    block.pop("realism")
    write_analysis(out, analyzed, TASK_PASSED_ONCE, block)
    problems = " ".join(p for _, found in ra_check.check_all(out, analyzed).values() for p in found)
    assert "issues must be a list" in problems and "realism must be a list" in problems
    write_all_reports(out, capsys)
    code, printed = report("finish", out, capsys, "--partial")
    assert code == 0 and printed["problems"] == []
    assert printed["unanalyzed"] == [summary_of(analyzed, TASK_PASSED_ONCE)]
    found = json.loads((out / "findings.json").read_text(encoding="utf-8"))
    assert [row for row in found["issues"] + found["realism"] if row["task_id"] == TASK_PASSED_ONCE] == []


def test_a_null_rating_beside_two_known_scores_is_not_counted_as_a_score_unknown(analyzed, out):
    """Review (Sonnet, PR B): the brief allows a null rating when the grading evidence is too thin, so
    the count of unrated attempts cannot say every one had a score unknown."""
    block = block_for(analyzed, TASK_PASSED_ONCE)
    block["executions"][0] |= {"own_score": 0.95, "grader": {"rating": None, "missed": []}}
    write_analysis(out, analyzed, TASK_PASSED_ONCE, block)
    numbers = ra_report.Run(out).diagnosis_markdown([TASK_PASSED_ONCE])
    assert "| Grader unrated, a score unknown or too little grading evidence | 1 |" in numbers


def test_a_round_brief_names_the_round_and_its_unreadable_executions(api, out, capsys):
    """2026-10-08: the master brief's scope names the round and revision, not run groups,
    and the download line counts members whose files the key could not read."""
    from test_fetch import ROUND, TRIAL_RERUN_PASS, round_world

    round_world(api)
    api.world[f"/trials/{TRIAL_RERUN_PASS}/files"] = {"__status__": 404}
    assert ra_fetch.main(["--round", ROUND, "--out", str(out), "--json"]) == 0
    capsys.readouterr()
    index = ra_common.load_index(out)
    for task_id in index["tasks"]:
        write_analysis(out, index, task_id)
    write_all_reports(out, capsys)

    text = (out / "briefs" / "master.md").read_text()
    assert "what was analyzed (round 6d7db5e0 (round 1 of its configuration, revision 1))" in text
    assert "1 executions' files were not readable with this key" in text


def test_a_new_round_revision_rebuilds_the_master_summary(api, out, capsys):
    """Review (CodeRabbit, PR 222): the same results under a later round revision must
    not reuse a SUMMARY.md that names the earlier one."""
    from test_fetch import ROUND, round_world

    round_world(api)
    assert ra_fetch.main(["--round", ROUND, "--out", str(out), "--json"]) == 0
    capsys.readouterr()
    before = ra_report.Run(out).master_fingerprint()
    index = json.loads((out / ra_common.INDEX_NAME).read_text())
    index["round"]["revision"] = 2
    (out / ra_common.INDEX_NAME).write_text(json.dumps(index))

    assert ra_report.Run(out).master_fingerprint() != before


def test_a_round_report_says_how_many_members_it_left_out(api, out, capsys):
    """Codex (PR 827): another contributor's private member is not in the numbers, so
    the scope every report level carries says how many were left out."""
    from test_fetch import ROUND, TRIAL_RERUN_JOB, round_world

    round_world(api)
    api.world[f"/jobs/{TRIAL_RERUN_JOB}"] = {"__status__": 404}
    assert ra_fetch.main(["--round", ROUND, "--out", str(out), "--json"]) == 0
    capsys.readouterr()
    index = ra_common.load_index(out)
    for task_id in index["tasks"]:
        write_analysis(out, index, task_id)
    write_all_reports(out, capsys)

    text = (out / "briefs" / "master.md").read_text()
    assert "1 members are other contributors' runs this key cannot read, left out" in text


def test_a_jobs_report_names_the_jobs_it_left_out(api, out, capsys):
    """CI review (PR 827): a selected job that never ran is not in the numbers, so the
    scope names it rather than claiming every job it lists."""
    ran, empty = "36b2c522-95a5-4dd5-975c-bd8d19f1a1a2", "eb9b5c4f-00d6-43d2-83e7-c607667a60a7"
    assert ra_fetch.main(["--job", ran, "--job", empty, "--out", str(out), "--json"]) == 0
    capsys.readouterr()

    assert ra_report.Run(out).scope() == "jobs 36b2c522, eb9b5c4f; eb9b5c4f left out (never ran a trial)"


def test_the_manifest_check_passes_a_complete_report_as_the_app_runs_it(analyzed, out, capsys):
    """Gitar (PR 827): the app runs plugin.toml's check after the agent; with every level
    written it exits 0, which `-I` (dropping the script's own folder) never could."""
    import subprocess
    import sys
    import tomllib

    write_all_reports(out, capsys)
    plugin = Path(ra_report.__file__).resolve().parents[2]
    check = tomllib.loads((plugin / "plugin.toml").read_text())["report"]["check"]
    fields = {"skill_dir": str(plugin / "src"), "out": str(out)}
    argv = [sys.executable, *(part.format(**fields) for part in check[1:])]

    passed = subprocess.run(argv, capture_output=True, text=True, check=False)
    isolated = subprocess.run([sys.executable, "-I", *argv[3:]], capture_output=True, text=True, check=False)

    assert passed.returncode == 0, passed.stdout + passed.stderr
    assert isolated.returncode != 0 and "ModuleNotFoundError" in isolated.stderr


def test_behavior_observations_survive_csv_and_metrics_exports(analyzed, out, capsys):
    """The new evidence metadata reaches both dashboard-readable report formats."""
    block = block_for(analyzed, TASK_PASSED_ONCE)
    observation = {
        "kind": "error_recovery",
        "finding": "The retry succeeded",
        "basis": "observed",
        "evidence": [{"path": "raw/trial/agent/trajectory.json", "locator": "steps 2 and 3"}],
    }
    evidence = out / observation["evidence"][0]["path"]
    evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence.write_text('{"steps": [{}, {}, {}]}')
    block["executions"][0]["observations"] = [observation]
    write_analysis(out, analyzed, TASK_PASSED_ONCE, block)
    report("finish", out, capsys)
    row = next(row for row in rows(out) if row["task_id"] == TASK_PASSED_ONCE)
    assert json.loads(row["observations"]) == [observation]
    metrics = json.loads((out / "metrics.json").read_text())
    execution = next(row for row in metrics["executions"] if row["task_id"] == TASK_PASSED_ONCE)
    assert execution["findings"]["observations"] == [observation]


def test_missing_grade_is_counted_separately_from_execution_failure(analyzed, out):
    """Ungraded evidence changes neither scored reward means nor execution failure counts."""
    index = ra_common.load_index(out)
    tasks = list(index["tasks"])
    before = ra_report.Run(out).stats(tasks)
    original = index["executions"][0]
    index["executions"].append(
        {**original, "execution_id": "ungraded-test", "outcome": "ungraded", "passed": False, "reward": None}
    )
    (out / ra_common.INDEX_NAME).write_text(json.dumps(index), encoding="utf-8")
    run = ra_report.Run(out)
    after = run.stats(tasks)
    assert after["ungraded"] == 1
    assert after["failed"] == before["failed"]
    assert after["scored"] == before["scored"]
    assert after["mean_scored_reward"] == before["mean_scored_reward"]
    assert "| Executions ungraded | 1 |" in run.stats_markdown(tasks)


def test_a_partial_summary_must_list_each_unanalyzed_path_as_its_own_bullet(analyzed, out, capsys):
    """Codex (PR 1054): a longer path that merely contains the missing one does not name it."""
    path = summary_of(analyzed, TASK_FAILED_THEN_PASSED)
    (out / path).write_text("no block\n")
    write_all_reports(out, capsys)
    summary = ra_common.draft(out / "SUMMARY.md")
    summary.write_text(summary.read_text().replace(f"- `{path}`", f"- `{path}.old`"))

    code, printed = report("finish", out, capsys, "--partial")

    assert code == 1
    assert printed["problems"] == [f"SUMMARY.md: does not name {path} under Tasks not analyzed"]


def test_a_task_without_a_valid_analysis_links_no_analysis_file(analyzed, out, capsys):
    """Codex (PR 1054): the report UI opens every analysis_path, so an unanalyzed task's rows carry none."""
    (out / summary_of(analyzed, TASK_FAILED_THEN_PASSED)).write_text("no block\n")
    write_all_reports(out, capsys)

    report("finish", out, capsys, "--partial")

    name = analyzed["tasks"][TASK_FAILED_THEN_PASSED]["name"]
    assert {row["analysis_path"] for row in rows(out) if row["task_name"] == name} == {""}
    assert all(row["analysis_path"] for row in rows(out) if row["task_name"] != name)


def test_every_pass_count_names_the_rule_it_counts_by(api, out, tmp_path, capsys):
    """Analysis 599006a8 (2026-10-27) said 47 of 50 executions passed without saying it counted any
    reward above 0, while the leaderboards counted 3 at full marks. Every count and CSV row names its rule."""
    index = fetch(out, EARLY)
    for task_id in index["tasks"]:
        write_analysis(out, index, task_id)

    report("finish", out, capsys)

    assert (
        ra_report.Run(out).stats_markdown(list(index["tasks"])).splitlines()[2]
        == "| Passed means | reward above 0; no pass bar was set |"
    )
    assert {row["pass_rule"] for row in rows(out)} == {"reward above 0; no pass bar was set"}
    raised = tmp_path / "raised"
    capsys.readouterr()
    assert ra_fetch.main(["--group", EARLY, "--out", str(raised), "--json", "--pass-at", "0.5"]) == 0
    assert "| Passed means | reward 0.5 or more |" in ra_report.Run(raised).stats_markdown(list(index["tasks"]))


def test_several_jobs_get_group_and_master_reports(api, out, capsys):
    """A My-tasks selection is a set of tasks, so it is summarized as a run group is."""
    first, second = "36b2c522-95a5-4dd5-975c-bd8d19f1a1a2", "5bef910c-d54e-4c0f-90ff-376a59d11110"
    assert ra_fetch.main(["--job", first, "--job", second, "--out", str(out), "--json"]) == 0
    index = ra_common.load_index(out)
    for task_id in index["tasks"]:
        if any(e["task_id"] == task_id for e in index["executions"]):
            write_analysis(out, index, task_id)
    capsys.readouterr()

    assert ra_report.main(["groups", "--out", str(out), "--json"]) == 0
    briefs = json.loads(capsys.readouterr().out)["briefs"]

    assert briefs
    assert "jobs 36b2c522, 5bef910c" in (ra_report.Run(out).scope())


def test_group_briefs_compare_configurations_and_the_master_names_broken_tasks(analyzed, out, capsys):
    """Each group brief sets one task's configurations side by side, and the master brief names
    every task or grader fault so a broken task is not read as a model weakness."""
    assert ra_plan.main(["--out", str(out), "--json"]) == 0
    write_all_reports(out, capsys)
    master = Path(out / "briefs" / "master.md").read_text()
    groups = [p.read_text() for p in (out / "briefs").glob("group-*.md")]
    assert groups and all("## Same task, other configurations" in g for g in groups)
    assert "no broken task, grader or environment is read as a model weakness" in " ".join(master.split())
    # Contrast QA (2026-11-06): a few overlapping attempts do not settle a setting's effect.
    # Review (Codex, PR 1594): rewards that do not overlap can still separate by chance.
    settled = "do not call a setting's effect settled, even when their rewards do not overlap"
    assert all(settled in " ".join(g.split()) for g in groups)


def test_metrics_exist_before_the_briefs_and_the_master_may_open_every_report_file(analyzed, out, capsys):
    """metrics.json is written when the briefs are, so the summary agents can read it, and the master
    brief lists the group analyses, the task analyses and the per-execution files beside the summaries."""
    assert ra_plan.main(["--out", str(out), "--json"]) == 0
    write_all_reports(out, capsys)
    master = Path(out / "briefs" / "master.md").read_text()

    assert (out / "metrics.json").is_file()
    assert str(out / "metrics.json") in master and str(out / ra_common.INDEX_NAME) in master
    assert str(out / summary_of(analyzed, TASK_PASSED_ONCE)) in master
    assert "analysis.md" in master and str(out / "facts") in master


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


def test_one_groups_step_reads_no_executions_files_once_metrics_are_current(analyzed, out, capsys, monkeypatch):
    """Review (Codex P2, #1107): each `groups --capability` step read every execution's files, twice, so the
    work grew with tasks times groups. With the cost table gone (2026-11-21) its brief reads none."""
    write_all_reports(out, capsys)
    capability = next(iter(ra_report.Run(out).capabilities()))
    read, extract = [], ra_metrics.execution
    monkeypatch.setattr(ra_metrics, "execution", lambda o, e: read.append(e["execution_id"]) or extract(o, e))
    (out / "sections" / capability / "summary.md").unlink()

    assert ra_report.main(["groups", "--out", str(out), "--capability", capability, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["briefs"] and read == []


def test_a_run_projects_its_executions_once(analyzed, out):
    """Review (#1139): Run built the task x configuration units, then `rounds` built them again, so
    every execution was held twice. The task-wide lists now hold the units' own executions."""
    run = ra_report.Run(out)
    projected = {id(e) for unit in run.units.values() for e in unit["executions"]}
    by_task = [e for executions in run.by_task.values() for e in executions]
    assert by_task and {id(e) for e in by_task} == projected


def test_the_problems_line_names_each_task_whose_files_were_not_read(api, out, tmp_path):
    """A task whose file list the platform did not serve counts as its own problem, so its grader
    variant would count as a second one; the master brief's Problems line names it."""
    index = fetch(out, EARLY)
    ran = sorted({e["task_id"] for e in index["executions"]}, key=lambda t: index["tasks"][t]["name"])

    line = ra_report.Run(out).problems_line()

    names = ", ".join(index["tasks"][t]["name"] for t in ran)
    assert line.endswith(f" Counted alone because their files were not read: {names}.")
    read = tmp_path / "read"
    read.mkdir()
    (read / ra_common.INDEX_NAME).write_bytes(ANALYSIS_599006A8.read_bytes())
    assert "Counted alone" not in ra_report.Run(read).problems_line()


def test_a_later_group_step_rewrites_metrics_an_earlier_one_wrote_before_new_analyses(api, out, capsys):
    """Review (Devin, PR B): the group brief sends readers to metrics.json for the analysts' typed
    fields, so a group step after new valid analyses rewrites it rather than keeping the older copy."""
    index = fetch(out, EARLY, RERUN)
    first, *rest = list(index["tasks"])
    write_analysis(out, index, first)
    assert ra_report.main(["groups", "--out", str(out), "--json"]) == 0
    for task_id in rest:
        write_analysis(out, index, task_id)
    assert ra_report.main(["groups", "--out", str(out), "--json"]) == 0
    capsys.readouterr()
    executions = json.loads((out / "metrics.json").read_text(encoding="utf-8"))["executions"]
    assert [e["execution_id"] for e in executions if not e["findings"]] == []


def test_a_group_step_drops_the_findings_of_an_analysis_that_lost_an_attempt_file(api, out, capsys):
    """Review (Devin, PR B): only valid analyses were dated, so one that lost an attempt file after a
    group step kept its old findings in metrics.json for the next group's readers."""
    index = fetch(out, EARLY, RERUN)
    for task_id in index["tasks"]:
        write_analysis(out, index, task_id)
    assert ra_report.main(["groups", "--out", str(out), "--json"]) == 0
    unit = next(u for u in ra_common.units(index).values() if u["task_id"] == next(iter(index["tasks"])))
    (out / ra_common.attempt_path(index, unit, unit["executions"][0])).unlink()
    assert ra_report.main(["groups", "--out", str(out), "--json"]) == 0
    capsys.readouterr()
    lost = {e["execution_id"] for e in unit["executions"]}
    executions = json.loads((out / "metrics.json").read_text(encoding="utf-8"))["executions"]
    assert [e["findings"] for e in executions if e["execution_id"] in lost] == [{} for _ in lost]
