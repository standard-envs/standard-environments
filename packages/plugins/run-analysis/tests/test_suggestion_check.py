"""The suggestion check: one reader sets each suggestion beside the grader's criteria, and
`finish` holds back what it quotes as a leak, by id and reason with no suggestion text."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import pytest
import ra_common
import ra_metrics
import ra_plan
import ra_report
from ra_test_support import TASK_PASSED_ONCE, block_for, write_analysis
from test_habits import AGENT_CHANGE, _finish, _ids, _reports, _with_habit

from ge_core.harbor.verifier_details import VERIFIER_DETAIL_FORMATS

CRITERION = "The review names the off-by-one in pagination.py"
LEAK = "check pagination.py for an off-by-one"
RUBRIC = Path(__file__).parents[1] / "evals" / "generator" / "rubric" / "criteria.toml"
SKILL = Path(__file__).parents[1] / "src" / "plugin" / "skills" / "analyze-runs" / "SKILL.md"


def _staged_criteria(out: Path, index: dict) -> None:
    """Give every staged trial the grader breakdown production writes."""
    criterion = {"id": "c1", "name": "c1", "description": CRITERION, "value": 0.5}
    details = {"review": {"score": 0.5, "criteria": [criterion]}}
    for execution in index["executions"]:
        for result in (out / execution["files"]["dir"]).rglob("result.json"):
            (result.parent / "verifier").mkdir(exist_ok=True)
            (result.parent / "verifier" / "reward-details.json").write_text(json.dumps(details))


def _suggested(out: Path, index: dict, change: str = LEAK) -> None:
    """A task analysis carrying one grader suggestion that reads *change*."""
    block = block_for(index, TASK_PASSED_ONCE)
    block["suggestions"] = [{"where": "grader", "change": change, "expect": "Scores hold."}]
    write_analysis(out, index, TASK_PASSED_ONCE, block)


def _brief(out: Path) -> str | None:
    """The check step's brief path, or None when nothing needs checking."""
    return ra_report.write_check_brief(ra_report.Run(out))["brief"]


def _answer(out: Path, rows: list[dict]) -> None:
    """File the check's answers, built from the brief's own marker."""
    marker = ra_common.MARKER_RE.search(Path(_brief(out)).read_text()).group(1)
    ra_common.write_json(out / ra_common.SUGGESTION_CHECK_NAME, {"built_from": marker, "suggestions": rows})


def _published(out: Path, capsys) -> dict:
    """recommendations.json, as an app run's finish writes it."""
    assert ra_report.main(["finish", "--out", str(out), "--json", "--partial"]) in (0, 1)
    capsys.readouterr()
    return json.loads((out / "recommendations.json").read_text())


@pytest.fixture
def suggested(analyzed, out):
    """An analyzed run with grader breakdowns staged and one task suggestion; its id."""
    _staged_criteria(out, analyzed)
    _suggested(out, analyzed)
    (row,) = ra_report.Run(out).task_recommendations()["suggestions"]
    return row["id"]


def test_the_brief_sets_each_suggestion_beside_the_criteria(suggested, out):
    """The reader gets the suggestion's words, the criterion's words and the rule to apply."""
    text = Path(_brief(out)).read_text()

    assert suggested in text and LEAK in text and CRITERION in text and "answer-leak" in text


def test_a_criterion_with_no_score_still_reaches_the_reader(analyzed, out):
    """A judge that errored on a criterion still recorded its words, which a suggestion can leak."""
    errored = {"id": "c1", "name": "c1", "description": CRITERION, "value": 1, "error": "timeout"}
    unscoped = {"id": "c2", "name": "The unscoped ask", "value": 1}
    details = [{"review": {"score": None, "criteria": [errored]}}, {"criteria": [unscoped]}]
    for execution in analyzed["executions"]:
        for result in (out / execution["files"]["dir"]).rglob("result.json"):
            (result.parent / "verifier").mkdir(exist_ok=True)
            (result.parent / "verifier" / "reward-details.json").write_text(json.dumps(details))
    _suggested(out, analyzed)

    text = Path(_brief(out)).read_text()

    assert CRITERION in text and "The unscoped ask" in text


#: One file per format `ge_core.harbor.verifier_details` converts, as each grader writes it.
DETAIL_FILES = {
    "grade_details.json": (
        {
            "verifier_results": [
                {
                    "verifier_id": "v1",
                    "status": "ok",
                    "score": 0,
                    "verifier_result_values": {"judge_grade": "fail", "grade_rationale": CRITERION},
                }
            ],
            "scoring_results": {"final_score": 0},
        },
        CRITERION,
    ),
    "assertion_results.json": (
        [{"type": "file_contains", "passed": False, "excluded": False, "params": {"path": "pagination.py"}}],
        "file_contains pagination.py",
    ),
    "grading_details.json": (
        {"score": 0.5, "breakdown": {"names_the_off_by_one": 0.5}, "notes": "One bug found."},
        "names_the_off_by_one",
    ),
}


@pytest.mark.parametrize("name", DETAIL_FILES)
def test_every_grader_detail_format_reaches_the_reader(analyzed, out, name):
    """A grader that writes another detail file has hidden criteria too."""
    document, words = DETAIL_FILES[name]
    for execution in analyzed["executions"]:
        for result in (out / execution["files"]["dir"]).rglob("result.json"):
            (result.parent / "verifier").mkdir(exist_ok=True)
            (result.parent / "verifier" / name).write_text(json.dumps(document))
    _suggested(out, analyzed)

    assert words in Path(_brief(out)).read_text()


def test_the_check_has_a_row_for_every_format_the_app_reads():
    """A new verifier detail format fails here until the check can read it too."""
    assert {row.filename for row in VERIFIER_DETAIL_FORMATS} == set(ra_metrics.CRITERION_FILES)


def test_a_file_an_agent_wrote_is_no_criterion(suggested, analyzed, out):
    """An agent may write a file of the same name, so only the verifier's folder counts."""
    stray = {"quality": {"criteria": [{"description": "Words the agent wrote"}]}}
    for execution in analyzed["executions"]:
        for result in (out / execution["files"]["dir"]).rglob("result.json"):
            folder = result.parent / "agent" / "output"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "reward-details.json").write_text(json.dumps(stray))

    text = Path(_brief(out)).read_text()

    assert CRITERION in text and "Words the agent wrote" not in text


def test_a_changed_rule_asks_for_a_new_read(suggested, out, monkeypatch):
    """An answer filed before a rule was added or reworded never put that rule to the reader."""
    _answer(out, [{"id": suggested, "rule": None}])
    assert _brief(out) is None
    load = ra_common.load_config

    def with_new_rule(name: str) -> dict:
        """The rule registry with one more row, as an updated skill ships it."""
        config = load(name)
        if name != "suggestion-rules.toml":
            return config
        return {"rule": [*config["rule"], {"id": "new-rule", "ask": "Is it new?", "reason": "new"}]}

    monkeypatch.setattr(ra_common, "load_config", with_new_rule)

    assert _brief(out) is not None


def test_no_criteria_means_nothing_to_check(analyzed, out):
    """A run with no hidden criteria staged has nothing a suggestion could leak."""
    for name in ra_metrics.CRITERION_FILES:
        for path in out.rglob(name):
            path.unlink()
    _suggested(out, analyzed)

    assert _brief(out) is None


def test_a_run_with_no_criteria_plans_no_check_agent(analyzed, out, capsys):
    """The count shown before agents start leaves out a reader that cannot be sent."""
    for name in ra_metrics.CRITERION_FILES:
        for path in out.rglob(name):
            path.unlink()
    assert ra_plan.main(["--out", str(out), "--json"]) == 0
    empty = json.loads(capsys.readouterr().out)
    _staged_criteria(out, analyzed)
    assert ra_plan.main(["--out", str(out), "--json"]) == 0
    staged = json.loads(capsys.readouterr().out)

    assert (empty["check_agents"], staged["check_agents"]) == (0, 1)
    assert staged["total_agents"] - empty["total_agents"] == 1


def test_no_suggestion_means_nothing_to_check(analyzed, out):
    """A report with nothing to publish needs no reader."""
    _staged_criteria(out, analyzed)

    assert _brief(out) is None


def test_a_quoted_leak_is_held_back_with_no_suggestion_text(suggested, out, capsys):
    """The reason names the rule and never repeats the words that leaked."""
    _answer(out, [{"id": suggested, "rule": "answer-leak", "quote": LEAK, "criterion": CRITERION}])

    found = _published(out, capsys)

    assert found["suggestions"] == []
    (held,) = found["held_back"]
    assert held["id"] == suggested and held["reason"].startswith("answer-leak")
    assert LEAK not in json.dumps(found["held_back"])


def test_a_clean_answer_publishes_the_suggestion(suggested, out, capsys):
    """A row with no rule says the reader found nothing, so the suggestion goes out."""
    _answer(out, [{"id": suggested, "rule": None}])

    found = _published(out, capsys)

    assert [row["id"] for row in found["suggestions"]] == [suggested] and "held_back" not in found


def test_a_finish_before_the_check_does_not_outlast_it(suggested, out, capsys):
    """An eval's master step finishes before the check runs, and the later answer decides alone."""
    assert [row["id"] for row in _published(out, capsys)["suggestions"]] == [suggested]
    _answer(out, [{"id": suggested, "rule": "answer-leak", "quote": LEAK}])

    found = _published(out, capsys)

    assert found["suggestions"] == [] and [row["id"] for row in found["held_back"]] == [suggested]


def _publishes(found: dict, suggested: str) -> bool:
    """Whether the suggestion went out with nothing held back."""
    return [row["id"] for row in found["suggestions"]] == [suggested] and "held_back" not in found


def test_a_leak_it_cannot_quote_publishes(suggested, out, capsys):
    """Only a quote of the suggestion's own words proves a leak."""
    _answer(out, [{"id": suggested, "rule": "answer-leak", "quote": "words it never used"}])

    assert _publishes(_published(out, capsys), suggested)


def test_a_quote_across_the_two_fields_proves_nothing(suggested, out, capsys):
    """The reader sees change and expected result apart, so words spanning both were never there."""
    _answer(out, [{"id": suggested, "rule": "answer-leak", "quote": f"{LEAK} Scores"}])

    assert _publishes(_published(out, capsys), suggested)


def test_a_rule_no_row_names_publishes(suggested, out, capsys):
    """The rule rows say what counts, so a made-up rule name proves nothing."""
    _answer(out, [{"id": suggested, "rule": "made-up", "quote": LEAK}])

    assert _publishes(_published(out, capsys), suggested)


def test_no_answer_publishes_as_it_did_before_the_check(suggested, out, capsys):
    """A reader that timed out cannot take a whole report's suggestions with it."""
    assert _publishes(_published(out, capsys), suggested)


@pytest.mark.parametrize("text", ["not json", "[]", '{"suggestions": 3}', '{"suggestions": [{"id": [], "rule": []}]}'])
def test_an_answer_file_of_any_shape_cannot_fail_the_report(suggested, out, capsys, text):
    """The file is an agent's output, so a broken one is an answer that holds nothing back."""
    (out / ra_common.SUGGESTION_CHECK_NAME).write_text(text)

    assert _publishes(_published(out, capsys), suggested)


def test_a_rewritten_suggestion_is_no_longer_held_by_the_old_quote(suggested, analyzed, out, capsys):
    """Rewriting the words away clears it, with no hash to match; the quote is the evidence."""
    _answer(out, [{"id": suggested, "rule": "answer-leak", "quote": LEAK}])
    _suggested(out, analyzed, change="Compare the grader's bar with the rubric it states.")

    found = _published(out, capsys)

    assert len(found["suggestions"]) == 1 and "held_back" not in found


def test_a_hold_survives_the_apps_final_check(suggested, out, capsys):
    """The app copies only the report's files and runs finish again, so its answer file is gone."""
    _answer(out, [{"id": suggested, "rule": "answer-leak", "quote": LEAK}])
    _published(out, capsys)
    (out / ra_common.SUGGESTION_CHECK_NAME).unlink()

    found = _published(out, capsys)

    assert found["suggestions"] == [] and [row["id"] for row in found["held_back"]] == [suggested]


def test_a_rewrite_the_final_check_never_read_is_not_held(suggested, analyzed, out, capsys):
    """With no answer file left, the hold kept for the old words proves nothing about new ones."""
    _answer(out, [{"id": suggested, "rule": "answer-leak", "quote": LEAK}])
    _published(out, capsys)
    (out / ra_common.SUGGESTION_CHECK_NAME).unlink()
    _suggested(out, analyzed, change="Compare the grader's bar with the rubric it states.")

    found = _published(out, capsys)

    assert len(found["suggestions"]) == 1 and "held_back" not in found


def test_the_final_check_keeps_only_this_checks_holds(suggested, out, capsys):
    """A held row no rule names is another check's to decide again."""
    held = {"held_back": [{"id": suggested, "reason": "some other check: refused"}]}
    (out / ra_common.RECOMMENDATIONS_NAME).write_text(json.dumps(held))

    assert _publishes(_published(out, capsys), suggested)


def test_the_app_stops_at_finish_and_leaves_publish_to_the_platform():
    """The app's instruction names skill steps by number, so a renumbering must move it too."""
    source = Path(__file__).parents[1] / "src"
    skill = (source / "plugin/skills/analyze-runs/SKILL.md").read_text()
    instruction = (source / "app/instruction.md").read_text()
    publish = int(re.search(r"^(\d+)\. \*\*Publish\.\*\*", skill, re.M).group(1))

    assert f"through step {publish - 1} " in instruction and f"Skip step {publish}:" in instruction


def test_a_current_answer_needs_no_new_brief(suggested, out):
    """Running the skill again keeps an answer built from the same suggestions."""
    _answer(out, [{"id": suggested, "rule": None}])

    assert _brief(out) is None


def test_finish_names_the_problem_outside_an_app_run(suggested, out, capsys):
    """A person's own run hears what to fix instead of a quiet hold."""
    _answer(out, [{"id": suggested, "rule": "answer-leak", "quote": LEAK}])

    _, problems = _finish(out, capsys)

    assert any(p.startswith(f"{ra_common.SUGGESTION_CHECK_NAME}: {suggested}: answer-leak") for p in problems)


def test_a_run_suggestion_is_checked_like_a_task_suggestion(analyzed, out, capsys):
    """The master's run:N suggestions take the same check and go through the same list."""
    _staged_criteria(out, analyzed)
    tasks = list(analyzed["tasks"])
    for task_id in tasks:
        _with_habit(out, analyzed, task_id)
    habits = sorted(set(_ids(out).values()))
    _reports(out, capsys, {"suggestions": [{**AGENT_CHANGE, "habits": habits}], "verdicts": []})
    ra_report.Run(out)  # moves the master's draft to SUMMARY.md
    capsys.readouterr()
    assert "run:1" in Path(_brief(out)).read_text()
    _answer(out, [{"id": "run:1", "rule": "answer-leak", "quote": AGENT_CHANGE["change"][:40]}])

    found = _published(out, capsys)

    assert not [row for row in found["suggestions"] if row["id"] == "run:1"]
    assert [row["id"] for row in found["held_back"]] == ["run:1"]
    assert "run:1" in (out / "SUMMARY.md").read_text()


def test_a_rewritten_task_suggestion_sends_its_reports_back_to_an_agent(analyzed, out, capsys):
    """A group's reports hash its analyses, so a rewrite makes them stale; the commands skill step 8
    runs next each return the brief that rebuilds them, or the app's final check fails."""
    _staged_criteria(out, analyzed)
    _suggested(out, analyzed)
    _reports(out, capsys, {"suggestions": [], "verdicts": []})
    _suggested(out, analyzed, change="Compare the grader's bar with the rubric it states.")

    run = ra_report.Run(out)
    step = re.search(r"^8\. \*\*Finish\.\*\*.*$", SKILL.read_text(), re.M).group(0)

    assert ra_report.write_group_briefs(run)["briefs"]
    assert step.index("ra_report.py groups --out <out> --json") < step.index("go back to step 7")


def test_the_check_file_stays_out_of_the_filed_report():
    """A row may quote a leak, so the app must never record the file."""
    manifest = tomllib.loads((Path(__file__).parents[1] / "plugin.toml").read_text())

    assert ra_common.SUGGESTION_CHECK_NAME not in manifest["report"]["files"]


def test_every_rule_row_is_a_hazard_of_the_rubric():
    """The rule rows come from the rubric, so the two cannot drift apart."""
    rubric = tomllib.loads(RUBRIC.read_text())
    hazards = {name for name, row in rubric.items() if row.get("dimension") == "hazards"}

    assert {row["id"] for row in ra_common.load_config("suggestion-rules.toml")["rule"]} <= hazards
