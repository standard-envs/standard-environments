"""ra_report: the numbers, the capability-group and master briefs, the CSV and the final check."""

from __future__ import annotations

import csv
import io
import json
import re
from pathlib import Path

import ra_common
import ra_fetch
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
        # The master summary ends with its typed block (MASTER-BRIEF.md.tmpl), here with nothing to suggest.
        block = '\n```json\n{"suggestions": [], "verdicts": []}\n```\n' if path.endswith("SUMMARY.md") else ""
        # It copies the brief's unanalyzed tasks under "Tasks not analyzed", as the brief asks.
        missing = text.split("## Tasks without a valid analysis\n\n", 1)[-1].split("\n\n", 1)[0]
        listed = (
            f"\n## Tasks not analyzed\n\n{missing}\n"
            if path.endswith("SUMMARY.md") and missing.startswith("- ")
            else ""
        )
        Path(path).write_text(f"{marker}\n\n# Report\n\nBuilt from {brief_path}.\n{listed}{block}")


def write_all_reports(out, capsys):
    """Run the group and master steps, writing every report they ask for; returns the briefs written."""
    _, groups = report("groups", out, capsys)
    for brief in groups["briefs"]:
        write_as_agent(brief, ("draft-analysis.md", "draft-summary.md"))
    _, master = report("master", out, capsys)
    if master["brief"]:
        write_as_agent(master["brief"], ("draft-SUMMARY.md",))
    return groups["briefs"], master["brief"]


def test_rendered_group_and_master_briefs_keep_the_graders_answers_out(analyzed, out, capsys):
    """The briefs the analysts read, as ra_report renders them, carry the one shared rule."""
    groups, master = write_all_reports(out, capsys)
    assert groups and master
    rules = " ".join(ra_common.suggestion_rules().split())
    for brief in (*groups, master):
        assert rules in " ".join(Path(brief).read_text().split()), brief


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
        "measure_source",
        "machine_result_role",
        "measure_context_origin",
        "passed",
        "pass_rule",
        "task_status",
        "platform_signal",
        "error_type",
        "failure_mode",
        "strengths",
        "weaknesses",
        "what_changed",
        "improvement",
        "analysis_path",
        "attempt_path",
        "observations",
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
    assert (rerun["error_type"], rerun["strengths"], rerun["run_group_id"]) == ("", "cited each source", RERUN)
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
    block["executions"][0]["strengths"] = ['quoted "exact" figures, with units', "kept notes\nacross steps"]
    write_analysis(out, analyzed, TASK_PASSED_ONCE, block)
    report("finish", out, capsys)
    (line,) = [r for r in rows(out) if r["task_id"] == TASK_PASSED_ONCE]
    assert line["strengths"] == 'quoted "exact" figures, with units; kept notes\nacross steps'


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
    assert [(r["error_type"], r["strengths"], r["improvement"]) for r in lines] == [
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
    block["executions"][0]["strengths"] = ["flagged every anomalous login"]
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
    block["executions"][0]["strengths"] = ['=HYPERLINK("http://x","click")']
    block["improvement"] = "+cmd|' /C calc'!A0"
    block["what_changed"] = "-2+3"
    write_analysis(out, analyzed, TASK_PASSED_ONCE, block)
    report("finish", out, capsys)
    (line,) = [r for r in rows(out) if r["task_id"] == TASK_PASSED_ONCE]
    assert line["strengths"] == "'" + '=HYPERLINK("http://x","click")'
    assert line["improvement"].startswith("'+cmd") and line["what_changed"] == "'-2+3"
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
    block["executions"][0]["strengths"] = ["first line\nsecond line"]
    write_analysis(out, analyzed, TASK_PASSED_ONCE, block)
    write_all_reports(out, capsys)
    _, printed = report("finish", out, capsys)
    assert printed["csv_lines"] == len(rows(out)) == printed["executions"]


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


def test_a_follow_up_of_one_task_judges_its_shared_pages_advice(tmp_path):
    """Review (PR 1237): advice on the ge-d07 page, shared with ge-d07-llm-judge, was filed under
    the joined page name, so a later analysis of ge-d07-llm-judge's jobs alone never asked for it."""
    first, later = tmp_path / "first", tmp_path / "later"
    first.mkdir()
    (first / ra_common.INDEX_NAME).write_bytes(ANALYSIS_599006A8.read_bytes())
    run = ra_report.Run(first)
    pairs = [u for u, unit in run.units.items() if len(unit["task_ids"]) == 2]
    shared = next(u for u in pairs if ra_common.page_name(run.index, run.units[u]).endswith("ge-d07-llm-judge"))
    run.blocks[shared] = {"suggestions": [{"where": "prompt", "change": "c", "expect": "e"}], "verdicts": []}
    (advice,) = run.task_recommendations()["suggestions"]

    index = json.loads(ANALYSIS_599006A8.read_text())
    judge = next(t for t in run.units[shared]["task_ids"] if index["tasks"][t]["name"].endswith("-llm-judge"))
    index["executions"] = [e for e in index["executions"] if e["task_id"] == judge]
    later.mkdir()
    ra_common.write_json(later / ra_common.INDEX_NAME, index)
    ra_common.write_json(later / ra_common.PREVIOUS_DIR / ra_common.RECOMMENDATIONS_NAME, {"suggestions": [advice]})
    index = ra_common.load_index(later)
    (unit,) = ra_common.units(index).values()

    found = ra_common.prior_for_page(ra_common.prior_suggestions(later), index, unit)

    assert [item["id"] for item in found] == [advice["id"]]


def test_integrity_keeps_value_and_has_no_pass_status():
    """The shared unit projection distinguishes technical completion from quality misses."""
    index = {
        "run_groups": [],
        "tasks": {
            "t": {
                "name": "writing",
                "capability_key": "writing",
                "capability_label": "Writing",
            }
        },
        "executions": [
            {
                "execution_id": "x",
                "run_group_id": None,
                "task_id": "t",
                "sample_ordinal": 0,
                "attempt_number": 0,
                "started_at": None,
                "reward": 1.0,
                "outcome": "scored",
                "passed": None,
                "machine_measure": {"role": "execution_integrity", "value": 1.0},
                "harness": "codex",
                "model": "m",
                "configuration": {},
            }
        ],
    }
    [unit] = ra_common.units(index).values()
    [execution] = unit["executions"]
    assert execution["task_status"] == "no numeric quality"
    assert execution["reward"] == 1.0 and execution["passed"] is None
    run = object.__new__(ra_report.Run)
    run.index = index
    run.by_task = {"t": [execution]}
    stats = run.stats(["t"])
    table = run.capability_table()
    assert stats["mean_scored_reward"] is None and stats["passed"] is None
    assert stats["rounds"] == {}
    assert stats["machine_measure_coverage"] == {"execution_integrity": 1}
    assert "| Writing | 1 | 0 | 0 | 0 | 0 | 1 | 1 | unknown |" in table


def test_mixed_role_briefs_count_only_task_score_passes():
    """Brief counts keep legacy integrity passes out of task quality and retain role coverage."""
    integrity = {
        "source": "machine",
        "role": "execution_integrity",
        "label": "Execution integrity",
        "value": 1.0,
        "status": "scored",
        "solved": True,
        "quality_value": None,
        "context_origin": "captured_group",
    }
    task_score = {
        "source": "machine",
        "role": "task_score",
        "label": "Machine result",
        "value": 0.8,
        "status": "scored",
        "solved": True,
        "quality_value": 0.8,
        "context_origin": "captured_group",
    }
    tasks = {
        "10000000-0000-0000-0000-000000000001": {
            "name": "writing-integrity-legacy",
            "capability_key": "writing",
            "capability_label": "Writing",
        },
        "10000000-0000-0000-0000-000000000002": {
            "name": "writing-integrity-current",
            "capability_key": "writing",
            "capability_label": "Writing",
        },
        "10000000-0000-0000-0000-000000000003": {
            "name": "writing-quality",
            "capability_key": "writing",
            "capability_label": "Writing",
        },
    }
    executions = [
        {
            "execution_id": "30000000-0000-0000-0000-000000000001",
            "run_group_id": "20000000-0000-0000-0000-000000000001",
            "task_id": "10000000-0000-0000-0000-000000000001",
            "sample_ordinal": 0,
            "attempt_number": 0,
            "started_at": "2026-10-28T00:00:00Z",
            "reward": 1.0,
            "outcome": "scored",
            "passed": True,
            "machine_measure": integrity,
            "harness": "codex",
            "model": "gpt-6-luna",
            "configuration": {"reasoning_effort": "high"},
        },
        {
            "execution_id": "30000000-0000-0000-0000-000000000002",
            "run_group_id": "20000000-0000-0000-0000-000000000002",
            "task_id": "10000000-0000-0000-0000-000000000002",
            "sample_ordinal": 0,
            "attempt_number": 0,
            "started_at": "2026-10-29T00:00:00Z",
            "reward": 1.0,
            "outcome": "scored",
            "passed": None,
            "machine_measure": integrity,
            "harness": "codex",
            "model": "gpt-6-luna",
            "configuration": {"reasoning_effort": "high"},
        },
        {
            "execution_id": "30000000-0000-0000-0000-000000000003",
            "run_group_id": "20000000-0000-0000-0000-000000000003",
            "task_id": "10000000-0000-0000-0000-000000000003",
            "sample_ordinal": 0,
            "attempt_number": 0,
            "started_at": "2026-10-30T00:00:00Z",
            "reward": 0.8,
            "outcome": "scored",
            "passed": True,
            "machine_measure": task_score,
            "harness": "codex",
            "model": "gpt-6-luna",
            "configuration": {"reasoning_effort": "high"},
        },
    ]
    index = {
        "pass_bar": 0.5,
        "run_groups": [
            {"group_id": "20000000-0000-0000-0000-000000000001", "created_at": "2026-10-28T00:00:00Z"},
            {"group_id": "20000000-0000-0000-0000-000000000002", "created_at": "2026-10-29T00:00:00Z"},
            {"group_id": "20000000-0000-0000-0000-000000000003", "created_at": "2026-10-30T00:00:00Z"},
        ],
        "tasks": tasks,
        "executions": executions,
    }
    run = object.__new__(ra_report.Run)
    run.index = index
    run.by_task = ra_common.rounds(index)
    run.measured = {execution["execution_id"]: {"metrics": {}} for execution in executions}
    task_ids = list(tasks)
    stats = run.stats(task_ids)
    integrity_execution = run.by_task["10000000-0000-0000-0000-000000000002"][0]
    brief = run.stats_markdown(task_ids)
    table = run.capability_table()

    assert stats["passed"] == 1
    assert stats["machine_measure_coverage"] == {"execution_integrity": 2, "task_score": 1}
    assert stats["statuses"]["passed in the first round"] == 1
    assert stats["statuses"]["no numeric quality"] == 2
    assert stats["rounds"] == {1: {"executions": 1, "passed": 1}}
    assert run.error_type(integrity_execution) == ""
    assert "| Executions passed | 1 |" in brief
    assert "| Machine task-score executions | 1 |" in brief
    assert "| Execution-integrity executions | 2 |" in brief
    assert "| Tasks: no numeric quality | 2 |" in brief
    assert "| (none) | 0 |" in brief
    assert "| Writing | 3 | 1 | 0 | 0 | 0 | 2 | 3 | 1 |" in table


def test_csv_preserves_captured_integrity_context_and_legacy_defaults(analyzed, out):
    """The exported rows retain exact captured roles and the legacy fallback."""
    run = ra_report.Run(out)
    execution = next(
        entry
        for unit in run.units.values()
        for entry in unit["executions"]
        if entry["trial_id"] and entry["outcome"] == "scored"
    )
    execution["machine_measure"] = {
        "source": "machine",
        "role": "execution_integrity",
        "value": 1.0,
        "context_origin": "captured_group",
    }
    execution["reward"] = 1.0
    execution["passed"] = None
    exported = list(csv.DictReader(io.StringIO(ra_report.csv_text(run))))
    captured = next(row for row in exported if row["trial_id"] == execution["trial_id"])
    assert captured["machine_result_role"] == "execution_integrity"
    assert captured["measure_context_origin"] == "captured_group"
    assert captured["measure_source"] == "machine"
    assert captured["reward"] == "1.0"
    assert captured["passed"] == ""
    legacy = [row for row in exported if row["trial_id"] != execution["trial_id"]]
    assert legacy
    assert {(row["machine_result_role"], row["measure_context_origin"]) for row in legacy} == {("task_score", "legacy")}
