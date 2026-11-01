"""The improve loop (ge-analyze, 2026-10-10): an analysis suggests changes per task, and the
next analysis gives each earlier suggestion a verdict."""

from __future__ import annotations

import json

import ra_common
import ra_fetch
import ra_plan
import ra_previous
import ra_report
from ra_test_support import (
    EARLY,
    RERUN,
    TASK_FAILED_THEN_PASSED,
    TASK_PASSED_ONCE,
    WORLD,
    block_for,
    fetch,
    problems_by_task,
    request_key,
    summary_of,
    task_units,
    write_analysis,
)

TASK_NAME_KEY = "name"


def _earlier(out, index) -> dict:
    """A previous analysis's recommendations naming one suggestion for the task that passed once."""
    name = index["tasks"][TASK_PASSED_ONCE][TASK_NAME_KEY]
    return {
        "schema": 1,
        "suggestions": [
            {
                "id": f"{name}:1",
                "task": name,
                "task_version": 1,
                "where": "task_prompt",
                "change": "Name the output file in the first sentence.",
                "expect": "The agent writes the right file on the first try.",
            }
        ],
        "verdicts": [],
    }


def _previous(out, index, tmp_path, capsys) -> str:
    """Load the earlier suggestions with ra_previous --file; returns the suggestion id."""
    found = _earlier(out, index)
    source = tmp_path / "earlier.json"
    source.write_text(json.dumps(found))
    assert ra_previous.main(["--file", str(source), "--out", str(out), "--json"]) == 0
    capsys.readouterr()
    return found["suggestions"][0]["id"]


def _problems(out) -> dict:
    """ra_check's problems by task id."""
    return problems_by_task(out)


def test_a_suggestion_outside_the_known_kinds_is_named(api, out):
    """A suggestion outside the known kinds is named."""
    index = fetch(out, EARLY)
    block = block_for(index, TASK_PASSED_ONCE)
    block["suggestions"] = [{"where": "vibes", "change": "x", "expect": ""}]
    write_analysis(out, index, TASK_PASSED_ONCE, block)

    problems = " | ".join(_problems(out)[TASK_PASSED_ONCE])

    assert "where must be one of: grader, environment" in problems
    assert "suggestion 1: expect must be one sentence" in problems


def test_an_earlier_suggestion_must_get_a_verdict(api, out, tmp_path, capsys):
    """A task with an earlier suggestion is not valid until its analysis judges it."""
    index = fetch(out, EARLY)
    earlier = _previous(out, index, tmp_path, capsys)
    write_analysis(out, index, TASK_PASSED_ONCE)

    assert f"needs a verdict on earlier suggestion {earlier}" in _problems(out)[TASK_PASSED_ONCE]

    block = block_for(index, TASK_PASSED_ONCE)
    block["verdicts"] = [{"id": earlier, "verdict": "improved", "evidence": "Round 1 wrote the named file."}]
    write_analysis(out, index, TASK_PASSED_ONCE, block)
    assert _problems(out)[TASK_PASSED_ONCE] == []


def test_the_brief_lists_each_tasks_earlier_suggestions(api, out, tmp_path, capsys):
    """The brief lists each tasks earlier suggestions."""
    index = fetch(out, EARLY)
    earlier = _previous(out, index, tmp_path, capsys)

    assert ra_plan.main(["--out", str(out), "--json"]) == 0
    capsys.readouterr()

    briefs = "".join(p.read_text() for p in (out / "briefs").glob("helper-*.md"))
    assert f"`{earlier}` (task_prompt, task version 1): Name the output file in the first sentence." in briefs


def test_a_picked_suggestion_keeps_its_measured_verdict_in_the_brief(api, out, tmp_path, capsys):
    """A picked issue leaves the known list, so its number stands beside the suggestion."""
    index = fetch(out, EARLY)
    earlier = _earlier(out, index)
    earlier["suggestions"][0]["measured"] = [
        {"label": "Mean reward", "verdict": "improved", "tasks": 12, "delta": 0.125}
    ]
    source = tmp_path / "picked.json"
    source.write_text(json.dumps(earlier))
    assert ra_previous.main(["--file", str(source), "--out", str(out), "--json"]) == 0
    capsys.readouterr()

    assert ra_plan.main(["--out", str(out), "--json"]) == 0
    capsys.readouterr()

    briefs = "".join(p.read_text() for p in (out / "briefs").glob("helper-*.md"))
    assert "Measured by the app: Mean reward improved by 0.125 over 12 tasks." in briefs


def test_a_known_issue_is_listed_and_owes_no_verdict(api, out, tmp_path, capsys):
    """An app run stages a benchmark's issues as memory: the brief lists them, an analysis that
    says nothing about one stays valid, and one that gives a verdict keeps it."""
    index = fetch(out, EARLY)
    issue = {**_earlier(out, index)["suggestions"][0], "id": "issue:1", "state": "resolved"}
    source = tmp_path / "known.json"
    source.write_text(json.dumps({"schema": 1, "suggestions": [], "verdicts": [], "known_issues": [issue]}))
    assert ra_previous.main(["--file", str(source), "--out", str(out), "--json"]) == 0
    capsys.readouterr()

    assert ra_plan.main(["--out", str(out), "--json"]) == 0
    capsys.readouterr()
    briefs = "".join(p.read_text() for p in (out / "briefs").glob("helper-*.md"))
    assert "`issue:1` (resolved, task_prompt, task version 1): Name the output file" in briefs
    assert "skip any this run says nothing about" in briefs

    write_analysis(out, index, TASK_PASSED_ONCE)
    assert _problems(out)[TASK_PASSED_ONCE] == []

    block = block_for(index, TASK_PASSED_ONCE)
    block["verdicts"] = [{"id": "issue:1", "verdict": "no_change", "evidence": "Round 1 missed the file again."}]
    write_analysis(out, index, TASK_PASSED_ONCE, block)
    assert _problems(out)[TASK_PASSED_ONCE] == []


def test_the_task_brief_keeps_the_graders_answers_out_of_suggestions(api, out, capsys):
    """The rendered task brief forbids carrying what a criterion checks into a suggestion, and
    hand counts (the group and master briefs: test_report.py)."""
    fetch(out, EARLY)
    assert ra_plan.main(["--out", str(out), "--json"]) == 0
    capsys.readouterr()
    task = " ".join("".join(p.read_text() for p in (out / "briefs").glob("helper-*.md")).split())
    assert "## Keep the grader's answers out " + " ".join(ra_common.suggestion_rules().split()) in task
    assert "Do not count anything yourself" in task


def test_finish_writes_each_suggestion_and_verdict_to_recommendations(api, out, tmp_path, capsys):
    """recommendations.json carries this run's suggestions with their task version, the
    verdicts on the earlier ones, and the analysis they came from."""
    job_id = next(key.split("/")[2] for key in WORLD if key.startswith("/jobs/36b2c522"))
    assert ra_fetch.main(["--job", job_id, "--out", str(out), "--json"]) == 0
    index = ra_common.load_index(out)
    earlier = _previous(out, index, tmp_path, capsys)
    block = block_for(index, TASK_PASSED_ONCE)
    block["suggestions"] = [{"where": "grader", "change": "Accept a trailing newline.", "expect": "No false fail."}]
    block["verdicts"] = [{"id": earlier, "verdict": "no_change", "evidence": "Same file name as before."}]
    write_analysis(out, index, TASK_PASSED_ONCE, block)

    code = ra_report.main(["finish", "--out", str(out), "--json"])

    found = json.loads((out / "recommendations.json").read_text())
    name = index["tasks"][TASK_PASSED_ONCE]["name"]
    assert code == 0, capsys.readouterr().out
    version = index["tasks"][TASK_PASSED_ONCE]["version"]
    (unit,) = task_units(index, TASK_PASSED_ONCE)
    assert found["suggestions"] == [
        {
            "id": f"{name}@v{version}/{unit['slug']}:1",
            "task_id": TASK_PASSED_ONCE,
            "task": name,
            "configuration": unit["configuration"],
            "task_version": version,
            "draft_revisions": [],
            "where": "grader",
            "change": "Accept a trailing newline.",
            "expect": "No false fail.",
        }
    ]
    assert [(v["id"], v["verdict"]) for v in found["verdicts"]] == [(earlier, "no_change")]
    summary = (out / "SUMMARY.md").read_text()
    assert summary.startswith(f"# Run analysis: {name}")
    assert "1 earlier suggestions: improved 0, no change 1, worse 0, cant tell 0." in summary
    assert summary_of(index, TASK_PASSED_ONCE) in summary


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


def test_previous_reads_a_published_analysis_with_one_get(api, out, capsys):
    """Previous reads a published analysis with one get."""
    analysis = "4d0e2f6a-1c3d-4e5f-9a7b-6c5d4e3f2a10"
    found = {"schema": 1, "suggestions": [{"id": "o/t:1", "task": "o/t"}], "verdicts": []}
    route = f"/analyses/{analysis}/files/content"
    api.world[request_key(route, {"path": "recommendations.json"})] = {"content": json.dumps(found)}

    code = ra_previous.main(["--analysis", analysis, "--out", str(out), "--json"])

    assert code == 0
    assert json.loads((out / "previous" / "recommendations.json").read_text()) == found
    assert json.loads((out / "previous" / "source.json").read_text()) == {"analysis_id": analysis}
    assert [m for m, _, _ in api.requests] == ["GET"]


def test_a_published_report_cannot_supply_the_apps_measured_numbers(api, out, capsys):
    """A report's raw file is the analyst's, so only the app's staged file may carry them."""
    analysis = "4d0e2f6a-1c3d-4e5f-9a7b-6c5d4e3f2a10"
    claimed = [{"label": "Mean reward", "verdict": "improved", "tasks": 12, "delta": 9}]
    found = {
        "measured": claimed,
        "suggestions": [{"id": "o/t:1", "task": "o/t", "measured": claimed}],
        "known_issues": [{"id": "issue:1", "measured": claimed}],
    }
    route = f"/analyses/{analysis}/files/content"
    api.world[request_key(route, {"path": "recommendations.json"})] = {"content": json.dumps(found)}

    assert ra_previous.main(["--analysis", analysis, "--out", str(out), "--json"]) == 0

    assert json.loads((out / "previous" / "recommendations.json").read_text()) == {
        "suggestions": [{"id": "o/t:1", "task": "o/t"}],
        "known_issues": [{"id": "issue:1"}],
    }


def test_two_versions_of_one_task_get_distinct_suggestion_ids(api, out):
    """Codex (PR 827): two versions of one task in a run each number suggestions from 1;
    the version and configuration in the id keep them apart, and both keep the task name."""
    index = fetch(out, EARLY, RERUN)
    first, second = sorted(index["tasks"])[:2]
    for version, task_id in enumerate((first, second), start=1):
        index["tasks"][task_id].update(name="acme/shared", version=version)
    (out / "run.json").write_text(json.dumps(index))
    for task_id in (first, second):
        block = block_for(index, task_id)
        block["suggestions"] = [{"where": "grader", "change": "Accept it.", "expect": "Passes."}]
        write_analysis(out, index, task_id, block)

    found = ra_report.Run(out).recommendations()["suggestions"]

    ids = sorted(item["id"] for item in found if item["task"] == "acme/shared")
    slugs = [task_units(index, t)[0]["slug"] for t in (first, second)]
    assert ids == [f"acme/shared@v1/{slugs[0]}:1", f"acme/shared@v2/{slugs[1]}:1"]


def test_an_earlier_suggestion_judged_by_two_configurations_is_counted_once(api, out, tmp_path, capsys):
    """Review (run-analysis 0.9.0): a suggestion naming no configuration is judged once per configuration,
    so the summary line counts the suggestion once and says how many verdicts it got."""
    index = fetch(out, EARLY, RERUN)
    attempts = (e for e in index["executions"] if e["task_id"] == TASK_FAILED_THEN_PASSED)
    for execution, effort in zip(attempts, ("low", "max"), strict=True):
        execution["configuration"]["reasoning_effort"] = effort
    (out / "run.json").write_text(json.dumps(index))
    name = index["tasks"][TASK_FAILED_THEN_PASSED][TASK_NAME_KEY]
    earlier = {"id": f"{name}:1", "task": name, "task_version": 1, "where": "task_prompt", "change": "x", "expect": "y"}
    source = tmp_path / "earlier.json"
    source.write_text(json.dumps({"schema": 1, "suggestions": [earlier], "verdicts": []}))
    assert ra_previous.main(["--file", str(source), "--out", str(out), "--json"]) == 0
    block = block_for(index, TASK_FAILED_THEN_PASSED)
    block["verdicts"] = [{"id": earlier["id"], "verdict": "no_change", "evidence": "Same file name as before."}]
    write_analysis(out, index, TASK_FAILED_THEN_PASSED, block)

    table = ra_report.Run(out).verdict_table()

    assert table.startswith("1 earlier suggestions (2 verdicts, one per configuration that judged it): ")
    # Review (Codex, PR 1139): each row says which configuration gave the verdict.
    assert "| Suggestion | Task | Configuration | Verdict | Evidence |" in table
    for unit in task_units(index, TASK_FAILED_THEN_PASSED):
        assert f"| {unit['configuration']} | no change |" in table
