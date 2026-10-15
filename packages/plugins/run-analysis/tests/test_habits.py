"""Habits (2026-10-15): a task analysis records why each miss happened and the habit that would
have caught it; the master summary turns habits two or more tasks share into the run's
suggestions for how the agent works, so no single task's answer key becomes advice."""

from __future__ import annotations

import json
import re
from pathlib import Path

import ra_check
import ra_common
import ra_fetch
import ra_previous
import ra_report
from ra_test_support import (
    EARLY,
    TASK_FAILED_THEN_PASSED,
    TASK_NEVER_PASSED,
    TASK_PASSED_ONCE,
    WORLD,
    block_for,
    fetch,
    write_analysis,
)

MARKER = re.compile(r"<!-- built-from: [0-9a-f]{16} -->")
HABIT = "Before writing an empty result, try each new input empty, blank and equal to another."
AGENT_CHANGE = {"where": "agent_setup", "change": HABIT, "expect": "Edge-case defects are reported."}


def _problems(out) -> dict:
    """ra_check's problems by task id."""
    index = ra_common.load_index(out)
    return {task_id: problems for task_id, (_, problems) in ra_check.check_all(out, index).items()}


def _with_habit(out, index, task_id, habit=HABIT) -> None:
    """Write a valid analysis of *task_id* that records one miss with *habit*."""
    block = block_for(index, task_id)
    block["misses"] = [{"cause": "examined_not_tested", "habit": habit}]
    write_analysis(out, index, task_id, block)


def _reports(out, capsys, block: dict) -> str:
    """Write every group report, then the master summary ending with *block*; returns the master brief."""
    capsys.readouterr()
    assert ra_report.main(["groups", "--out", str(out), "--json"]) in (0, 1)
    for brief in json.loads(capsys.readouterr().out)["briefs"]:
        marker = MARKER.search(Path(brief).read_text()).group(0)
        for path in re.findall(r"`(/[^`]+\.md)`", Path(brief).read_text()):
            if path.endswith(("analysis.md", "summary.md")):
                Path(path).write_text(f"{marker}\n\n# Report\n")
    assert ra_report.main(["master", "--out", str(out), "--json"]) in (0, 1)
    brief = json.loads(capsys.readouterr().out)["brief"]
    text = Path(brief).read_text()
    marker = MARKER.search(text).group(0)
    summary = next(p for p in re.findall(r"`(/[^`]+\.md)`", text) if p.endswith("SUMMARY.md"))
    Path(summary).write_text(f"{marker}\n\n# Run analysis: master summary\n\n```json\n{json.dumps(block)}\n```\n")
    return text


def _finish(out, capsys) -> tuple[int, list[str]]:
    """Run the finish step; returns its exit code and problems."""
    capsys.readouterr()
    code = ra_report.main(["finish", "--out", str(out), "--json"])
    return code, json.loads(capsys.readouterr().out)["problems"]


def test_a_task_analysis_in_a_run_of_several_tasks_leaves_agent_changes_to_the_master(api, out):
    """An `agent_setup` suggestion from one task is refused, and the message says where it goes."""
    index = fetch(out, EARLY)
    block = block_for(index, TASK_PASSED_ONCE)
    block["suggestions"] = [AGENT_CHANGE]
    write_analysis(out, index, TASK_PASSED_ONCE, block)

    problems = " | ".join(_problems(out)[TASK_PASSED_ONCE])

    assert "where must be one of: grader, environment; how the agent works goes in `misses` as a habit" in problems


def test_one_job_has_no_master_so_its_analysis_keeps_every_kind_of_suggestion(api, out):
    """A single job's analysis is the whole report, so it may still suggest an agent change."""
    job_id = next(key.split("/")[2] for key in WORLD if key.startswith("/jobs/36b2c522"))
    assert ra_fetch.main(["--job", job_id, "--out", str(out), "--json"]) == 0
    index = ra_common.load_index(out)
    block = block_for(index, TASK_PASSED_ONCE)
    block["suggestions"] = [AGENT_CHANGE]
    write_analysis(out, index, TASK_PASSED_ONCE, block)

    assert _problems(out)[TASK_PASSED_ONCE] == []


def test_a_miss_needs_a_known_cause_and_a_habit_where_its_cause_carries_one(api, out):
    """Causes come from miss-causes.toml; an unreachable miss needs no habit, a tested-too-little one does."""
    index = fetch(out, EARLY)
    block = block_for(index, TASK_PASSED_ONCE)
    block["misses"] = [
        {"cause": "bad luck", "habit": HABIT},
        {"cause": "examined_not_tested", "habit": " "},
        {"cause": "unreachable", "habit": ""},
    ]
    write_analysis(out, index, TASK_PASSED_ONCE, block)

    problems = _problems(out)[TASK_PASSED_ONCE]

    causes = "not_examined, examined_not_tested, found_then_lost, unreachable, unknown"
    assert f"miss 1: cause must be one of: {causes}" in problems
    assert "miss 2: cause `examined_not_tested` needs the habit that would have caught it" in problems
    assert not [p for p in problems if p.startswith("miss 3")]


def test_an_analysis_without_misses_is_invalid(api, out):
    """`misses` is required, empty when nothing was missed, so the master always has the list."""
    index = fetch(out, EARLY)
    block = block_for(index, TASK_PASSED_ONCE)
    del block["misses"]
    write_analysis(out, index, TASK_PASSED_ONCE, block)

    assert "misses must be a list of objects, empty when nothing was missed" in _problems(out)[TASK_PASSED_ONCE]


def test_the_master_brief_lists_each_recorded_habit_with_its_task(analyzed, out, capsys):
    """The table the master merges from: one row per habit, under the task that recorded it."""
    _with_habit(out, analyzed, TASK_PASSED_ONCE)
    _with_habit(out, analyzed, TASK_NEVER_PASSED, "Read every file the change deletes before judging it.")

    brief = _reports(out, capsys, {"suggestions": [], "verdicts": []})

    habits = brief.split("## Habits the task analyses recorded", 1)[1]
    assert f"| {analyzed['tasks'][TASK_PASSED_ONCE]['name']} | examined_not_tested | {HABIT} |" in habits
    assert "Read every file the change deletes before judging it." in habits


def test_a_run_suggestion_must_cite_two_tasks_that_recorded_its_habit(analyzed, out, capsys):
    """One task's habit is a hint, not a pattern; a task that recorded no habit cannot be cited."""
    names = {t: analyzed["tasks"][t]["name"] for t in analyzed["tasks"]}
    _with_habit(out, analyzed, TASK_PASSED_ONCE)
    _with_habit(out, analyzed, TASK_NEVER_PASSED)

    _reports(out, capsys, {"suggestions": [{**AGENT_CHANGE, "tasks": [names[TASK_PASSED_ONCE]]}], "verdicts": []})
    code, problems = _finish(out, capsys)
    assert code == 1 and "SUMMARY.md: suggestion 1: cite at least 2 tasks whose analyses recorded the habit" in problems

    cited = [names[TASK_PASSED_ONCE], names[TASK_FAILED_THEN_PASSED]]
    _reports(out, capsys, {"suggestions": [{**AGENT_CHANGE, "tasks": cited}], "verdicts": []})
    code, problems = _finish(out, capsys)
    assert code == 1
    stranger = names[TASK_FAILED_THEN_PASSED]
    assert f"SUMMARY.md: suggestion 1: no task analysis named {stranger} recorded a habit" in problems


def test_finish_writes_the_masters_run_suggestions_to_recommendations(analyzed, out, capsys):
    """A run suggestion is listed under the tasks it cites and carries no task id or version."""
    names = [analyzed["tasks"][t]["name"] for t in (TASK_NEVER_PASSED, TASK_PASSED_ONCE)]
    _with_habit(out, analyzed, TASK_PASSED_ONCE)
    _with_habit(out, analyzed, TASK_NEVER_PASSED)
    _reports(out, capsys, {"suggestions": [{**AGENT_CHANGE, "tasks": names}], "verdicts": []})

    code, problems = _finish(out, capsys)

    assert code == 0, problems
    found = json.loads((out / "recommendations.json").read_text())["suggestions"]
    assert found == [
        {
            "id": "run:1",
            "task_id": None,
            "task_version": None,
            "draft_revisions": [],
            "task": ", ".join(names),
            "tasks": names,
            **AGENT_CHANGE,
        }
    ]


def test_the_master_judges_each_earlier_run_suggestion_and_the_task_analysts_do_not(analyzed, out, tmp_path, capsys):
    """An earlier run suggestion is listed in the master brief and needs the master's verdict, not a task's."""
    names = [analyzed["tasks"][t]["name"] for t in (TASK_NEVER_PASSED, TASK_PASSED_ONCE)]
    earlier = {"id": "run:1", "task": ", ".join(names), "tasks": names, **AGENT_CHANGE}
    source = tmp_path / "earlier.json"
    source.write_text(json.dumps({"schema": 1, "suggestions": [earlier], "verdicts": []}))
    assert ra_previous.main(["--file", str(source), "--out", str(out), "--json"]) == 0

    assert all(problems == [] for problems in _problems(out).values())
    brief = _reports(out, capsys, {"suggestions": [], "verdicts": []})
    assert f"- `run:1` (agent_setup; tasks {', '.join(names)}): {HABIT}" in brief
    code, problems = _finish(out, capsys)
    assert code == 1 and "SUMMARY.md: needs a verdict on earlier suggestion run:1" in problems

    verdict = {"id": "run:1", "verdict": "improved", "evidence": "Both tasks reported the blank input."}
    _reports(out, capsys, {"suggestions": [], "verdicts": [verdict]})
    code, problems = _finish(out, capsys)
    assert code == 0, problems
    verdicts = json.loads((out / "recommendations.json").read_text())["verdicts"]
    assert [(v["id"], v["task"], v["verdict"]) for v in verdicts] == [("run:1", ra_common.WHOLE_RUN, "improved")]


def test_a_habit_on_a_miss_whose_cause_carries_none_is_not_offered_to_the_master(analyzed, out, capsys):
    """An unreachable miss is a task fix: its text never reaches the habits table the master merges."""
    block = block_for(analyzed, TASK_PASSED_ONCE)
    block["misses"] = [{"cause": "unreachable", "habit": "Ask for the missing runbook."}]
    write_analysis(out, analyzed, TASK_PASSED_ONCE, block)

    assert ra_report.Run(out).habits() == []
