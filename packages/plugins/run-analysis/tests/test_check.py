"""ra_check: an analysis is valid only with registry error types, a Task QA diagnosis the registry
allows, and exactly the executions the index holds."""

from __future__ import annotations

import json

import pytest
import ra_check
import ra_common
from ra_test_support import (
    LATE,
    TASK_FAILED_THEN_PASSED,
    TASK_PASSED_ONCE,
    TASK_THREE_FAILURES,
    block_for,
    fenced,
    fetch,
    summary_of,
    task_units,
    write_analysis,
)


def check(out, capsys):
    """Run ra_check and return (exit code, printed JSON, ledger rows by task id)."""
    capsys.readouterr()
    code = ra_check.main(["--out", str(out), "--json"])
    printed = json.loads(capsys.readouterr().out)
    rows = [line.split("\t") for line in (out / "ledger.tsv").read_text().splitlines()]
    return code, printed, {row[0]: dict(zip(rows[0], row, strict=False)) for row in rows[1:]}


def problems_for(out, capsys, index, task_id, change):
    """The checker's messages for one task after changing its otherwise correct block."""
    block = block_for(index, task_id)
    change(block)
    write_analysis(out, index, task_id, block)
    code, printed, ledger = check(out, capsys)
    assert code == 1 and ledger[task_id]["state"] == "invalid"
    return " | ".join(p["message"] for p in printed["problems"] if p["task_id"] == task_id)


def test_valid_analyses_pass_and_the_ledger_says_so(analyzed, out, capsys):
    """Valid analyses pass and the ledger says so."""
    code, printed, ledger = check(out, capsys)
    assert code == 0 and printed["problems"] == []
    assert len([e for e in analyzed["executions"] if e["task_id"] == TASK_FAILED_THEN_PASSED]) == 2
    assert {row["state"] for row in ledger.values()} == {"valid"}
    assert ledger[TASK_FAILED_THEN_PASSED]["analysis_path"] == summary_of(analyzed, TASK_FAILED_THEN_PASSED)


def test_task_without_a_file_is_pending(analyzed, out, capsys):
    """Task without a file is pending."""
    (out / summary_of(analyzed, TASK_PASSED_ONCE)).unlink()
    code, printed, ledger = check(out, capsys)
    assert code == 1 and ledger[TASK_PASSED_ONCE]["state"] == "pending"
    assert [p["task_id"] for p in printed["problems"]] == [TASK_PASSED_ONCE]


def test_error_type_outside_the_registry_lists_the_allowed_keys(analyzed, out, capsys):
    """Error type outside the registry lists the allowed keys."""

    def change(block):
        """Give the first failed execution an error type outside the registry."""
        block["executions"][0]["error_type"] = "void"

    message = problems_for(out, capsys, analyzed, TASK_FAILED_THEN_PASSED, change)
    assert (
        "void" in message and "infra_error" in message and "task_authoring_issue" in message and "unsolvable" in message
    )


def test_passed_execution_with_an_error_type_and_failed_one_without_both_fail(analyzed, out, capsys):
    """Passed execution with an error type and failed one without both fail."""

    def swap(block):
        """Give the passed execution an error type and the failed one none."""
        failed, passed = block["executions"]
        failed["error_type"], passed["error_type"] = None, "agent_wrong_output"

    message = problems_for(out, capsys, analyzed, TASK_FAILED_THEN_PASSED, swap)
    assert "has no recorded pass and needs an error_type" in message
    assert "unknown with an error_reason for missing grading evidence" in message
    assert "passed, so its error_type must be empty" in message


def test_unknown_needs_a_written_reason(analyzed, out, capsys):
    """Unknown needs a written reason."""

    def unknown(block):
        """Mark an execution unknown without a written reason."""
        block["executions"][0]["error_type"] = "unknown"

    assert "error_reason" in problems_for(out, capsys, analyzed, TASK_FAILED_THEN_PASSED, unknown)
    block = block_for(analyzed, TASK_FAILED_THEN_PASSED)
    block["executions"][0].update(error_type="unknown", error_reason="No transcript or log was written.")
    write_analysis(out, analyzed, TASK_FAILED_THEN_PASSED, block)
    assert check(out, capsys)[0] == 0


def test_an_attempt_file_naming_another_execution_and_a_summary_missing_one_both_fail(analyzed, out, capsys):
    """Each attempt file names its own execution, and the summary lists every attempt it compares."""
    unit = task_units(analyzed, TASK_FAILED_THEN_PASSED)[0]
    first, second = unit["executions"]
    attempt = out / ra_common.attempt_path(analyzed, unit, second)
    attempt.write_text(attempt.read_text().replace(second["execution_id"], first["execution_id"]))
    summary = out / summary_of(analyzed, TASK_FAILED_THEN_PASSED)
    unheld = '"00000000-0000-0000-0000-000000000000"'
    summary.write_text(summary.read_text().replace(f'"{second["execution_id"]}"', unheld))
    code, printed, ledger = check(out, capsys)
    message = " | ".join(p["message"] for p in printed["problems"] if p["task_id"] == TASK_FAILED_THEN_PASSED)
    assert code == 1 and ledger[TASK_FAILED_THEN_PASSED]["state"] == "invalid"
    assert f"execution_id must be {second['execution_id']}" in message
    assert f"attempts is missing {second['execution_id']}" in message and "not an attempt of this task" in message


def test_a_new_attempt_leaves_its_task_pending_until_it_has_a_file_and_the_summary_names_it(analyzed, out, capsys):
    """A new execution needs its own attempt file, and the summary must then compare it too."""
    assert check(out, capsys)[0] == 0
    fetch(out, LATE)
    code, printed, ledger = check(out, capsys)
    assert code == 1
    assert {task_id for task_id, row in ledger.items() if row["state"] == "pending"} == {TASK_THREE_FAILURES}
    assert "no analysis file yet" in printed["problems"][0]["message"]
    index = ra_common.load_index(out)
    unit = task_units(index, TASK_THREE_FAILURES)[0]
    newest = unit["executions"][-1]
    entry = next(
        e for e in block_for(index, TASK_THREE_FAILURES)["executions"] if e["execution_id"] == newest["execution_id"]
    )
    (out / ra_common.attempt_path(index, unit, newest)).write_text(fenced(entry))
    code, printed, ledger = check(out, capsys)
    assert ledger[TASK_THREE_FAILURES]["state"] == "invalid"
    assert f"attempts is missing {newest['execution_id']}" in printed["problems"][0]["message"]


@pytest.mark.parametrize(
    "text, expected",
    [
        ("No typed fields here.\n", "no fenced json block"),
        ('```json\n{"task_id": \n```\n', "is not valid JSON"),
        ("```json\n[1, 2]\n```\n", "must be a JSON object"),
    ],
)
def test_unreadable_block_says_what_to_fix(analyzed, out, capsys, text, expected):
    """Unreadable block says what to fix."""
    path = out / summary_of(analyzed, TASK_PASSED_ONCE)
    path.write_text("# Analysis\n\n" + text)
    code, printed, _ = check(out, capsys)
    assert code == 1 and expected in printed["problems"][0]["message"]


def test_block_stating_a_script_fact_is_rejected(analyzed, out, capsys):
    """Block stating a script fact is rejected."""

    def add_facts(block):
        """Add a field the scripts compute, which an analysis may not state."""
        block["executions"][0]["reward"] = 1.0
        block["outcome"] = "scored"

    message = problems_for(out, capsys, analyzed, TASK_FAILED_THEN_PASSED, add_facts)
    assert "reward" in message and "outcome" in message and "script" in message


def test_wrong_field_types_are_named(analyzed, out, capsys):
    """Wrong field types are named."""

    def break_types(block):
        """Give typed fields values of the wrong type."""
        block["executions"][0]["issues"] = "none"
        block["what_changed"] = None

    message = problems_for(out, capsys, analyzed, TASK_FAILED_THEN_PASSED, break_types)
    assert "issues must be a list of objects" in message and "what_changed must be a string" in message


def test_a_new_registry_row_is_valid_without_a_code_change(analyzed, out, capsys, monkeypatch):
    """A new registry row is valid without a code change."""
    registry = {
        **ra_common.load_config("error-types.toml"),
        "model_refusal": {"label": "Model refusal", "definition": "x", "signals": []},
    }
    original = ra_common.load_config
    monkeypatch.setattr(
        ra_common, "load_config", lambda name: registry if name == "error-types.toml" else original(name)
    )
    block = block_for(analyzed, TASK_FAILED_THEN_PASSED)
    block["executions"][0]["error_type"] = "model_refusal"
    write_analysis(out, analyzed, TASK_FAILED_THEN_PASSED, block)
    assert check(out, capsys)[0] == 0


def test_text_output_numbers_each_problem(analyzed, out, capsys):
    """Text output numbers each problem."""
    (out / summary_of(analyzed, TASK_PASSED_ONCE)).write_text("nothing\n")
    assert ra_check.main(["--out", str(out)]) == 1
    assert capsys.readouterr().out.startswith(f"1. {summary_of(analyzed, TASK_PASSED_ONCE)}: ")


def test_a_list_where_a_string_belongs_is_named_instead_of_crashing(analyzed, out, capsys):
    """A list where a string belongs is named instead of crashing."""
    unit = task_units(analyzed, TASK_FAILED_THEN_PASSED)[0]
    failed = next(e for e in unit["executions"] if not e["passed"])
    attempt = out / ra_common.attempt_path(analyzed, unit, failed)
    entry = {"execution_id": ["not", "a", "string"], "error_type": ["agent_timeout", "infra_error"],
             "strengths": [], "weaknesses": []}  # fmt: skip
    attempt.write_text(fenced(entry))
    code, printed, _ = check(out, capsys)
    message = " | ".join(p["message"] for p in printed["problems"])
    assert code == 1 and "error_type must be a string" in message and "execution_id must be" in message


def test_an_attempt_listed_twice_in_the_summary_is_named(analyzed, out, capsys):
    """An attempt listed twice in the summary is named."""

    def twice(block):
        """List the first attempt a second time."""
        unit = task_units(analyzed, TASK_FAILED_THEN_PASSED)[0]
        ids = [e["execution_id"] for e in unit["executions"]]
        block["attempts"] = [*ids, ids[0]]

    assert "appears more than once" in problems_for(out, capsys, analyzed, TASK_FAILED_THEN_PASSED, twice)


def evidence(out, path="raw/evidence.json"):
    """A file retained under the analysis output, and the evidence list that cites it."""
    target = out / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("{}")
    return [{"path": path, "locator": "line 3"}]


def test_a_rating_better_than_the_gap_allows_names_the_best_one(analyzed, out, capsys):
    """Task QA's table: a 0.12 gap between the analyst's score and the grader's 1.0 is Fair at best."""

    def good(block):
        """Score the output 0.88 and rate the grader Good."""
        block["executions"][0].update(own_score=0.88, grader={"rating": "good", "missed": []})

    message = problems_for(out, capsys, analyzed, TASK_PASSED_ONCE, good)
    assert "grader.rating `good` is better than a gap of 0.12 allows: at best `fair`" in message
    block = block_for(analyzed, TASK_PASSED_ONCE)
    block["executions"][0].update(own_score=0.88, grader={"rating": "fair", "missed": []})
    write_analysis(out, analyzed, TASK_PASSED_ONCE, block)
    assert check(out, capsys)[0] == 0


def test_great_is_refused_when_the_grader_passes_an_output_the_analyst_fails():
    """Rule 2 of the grader analysis: a gap small enough for Great still cannot excuse a passed failure."""
    diagnosis = ra_common.diagnosis()
    entry = {"grader": {"rating": "great", "missed": []}}

    assert "cannot be `great`" in " ".join(ra_check.check_grader(entry, 0.58, 0.62, diagnosis))
    assert ra_check.check_grader(entry, 0.62, 0.64, diagnosis) == []
    assert ra_check.check_grader({"grader": {"rating": "good", "missed": []}}, 0.58, 0.62, diagnosis) == []


def test_the_false_pass_refusal_is_the_registry_rows_flag_for_the_check_and_the_brief():
    """Review (Gitar, PR B): the rule was the check's first rating and hand-written brief prose, so
    moving the flag to another row must move both the refusal and the brief's sentence."""
    import ra_plan

    diagnosis = ra_common.diagnosis()
    diagnosis["ratings"]["great"]["refused_on_false_pass"] = False
    diagnosis["ratings"]["good"]["refused_on_false_pass"] = True

    assert ra_check.check_grader({"grader": {"rating": "great", "missed": []}}, 0.60, 0.62, diagnosis) == []
    good = ra_check.check_grader({"grader": {"rating": "good", "missed": []}}, 0.58, 0.62, diagnosis)
    assert "cannot be `good`" in " ".join(good)
    rule = ra_plan.diagnosis_slots(diagnosis)["false_pass_rule"]
    assert "`good` is refused" in rule and "`great`" not in rule


def test_a_rating_needs_both_scores_and_null_is_always_allowed():
    """With no reward or no own score there is no gap, so only a null rating can be right."""
    diagnosis = ra_common.diagnosis()

    assert "must be null" in " ".join(ra_check.check_grader({"grader": {"rating": "good"}}, 0.7, None, diagnosis))
    assert "must be null" in " ".join(ra_check.check_grader({"grader": {"rating": "good"}}, None, 0.7, diagnosis))
    assert ra_check.check_grader({"grader": {"rating": None, "missed": []}}, None, None, diagnosis) == []
    assert "grader must be an object" in " ".join(ra_check.check_grader({}, 0.7, 0.7, diagnosis))


def test_a_rating_or_realism_point_written_as_a_list_is_named_not_raised(tmp_path):
    """Review (Sonnet, PR B): a list where a registry key belongs reached a dict membership test and
    raised TypeError, so the analyst got a traceback instead of the problem to fix."""
    diagnosis = ra_common.diagnosis()

    rating = ra_check.check_grader({"grader": {"rating": ["good"], "missed": []}}, 0.7, 0.7, diagnosis)
    assert rating == [f"grader.rating must be one of: {', '.join(diagnosis['ratings'])}, or null"]
    realism = ra_check.check_realism({"realism": [{"point": ["stacked_prompt"], "finding": "x"}]}, diagnosis, tmp_path)
    assert realism[0] == f"realism 1: point must be one of: {', '.join(diagnosis['realism'])}"


def test_a_left_out_failures_issues_or_realism_list_is_named_not_read_as_empty(tmp_path):
    """Review (Sonnet, PR B round 5): an absent list passed as empty, so an analyst that wrote an
    Issues found section but left `issues` out of the block had its issues dropped from findings.json."""
    diagnosis = ra_common.diagnosis()

    assert ra_check.check_failures({}, None, diagnosis, tmp_path) == [
        "failures must be a list of objects, empty when there is none"
    ]
    assert ra_check.check_issues({}, diagnosis, tmp_path) == [
        "issues must be a list of objects, empty when there is none"
    ]
    assert ra_check.check_realism({}, diagnosis, tmp_path) == [
        "realism must be a list of objects, empty when the task meets every point"
    ]
    assert ra_check.check_issues({"issues": []}, diagnosis, tmp_path) == []


def test_a_grader_left_unrated_is_named_and_only_an_explicit_null_passes():
    """Review (Sonnet, PR B round 5): an absent `grader.rating` read as null, so a grader the analyst
    could rate from two known scores went unrated without the analyst saying so."""
    diagnosis = ra_common.diagnosis()

    left_out = ra_check.check_grader({"grader": {"missed": []}}, 0.3, 0.9, diagnosis)
    assert left_out == [f"grader.rating must be one of: {', '.join(diagnosis['ratings'])}, or null"]
    assert ra_check.check_grader({"grader": {"rating": None, "missed": []}}, 0.3, 0.9, diagnosis) == []


@pytest.mark.parametrize("last_gap", [0.5, 1.0])
def test_a_registry_whose_last_rating_leaves_a_gap_uncovered_is_refused(monkeypatch, last_gap):
    """Review (Sonnet, then Devin on #2608): a finite last `max_gap`, 1.0 included since a recorded
    reward has no upper bound, left a wider gap no rating and `best_rating` a bare StopIteration."""
    text = ra_common.shared_file("failure-analysis", "METHOD.md")
    row = "| Poor (`poor`) | more than 0.15 |"
    assert row in text
    edited = text.replace(row, f"| Poor (`poor`) | {last_gap:.2f} or less |")
    monkeypatch.setattr(ra_common, "shared_file", lambda component, name: edited)

    with pytest.raises(ra_common.Fatal, match="max_gap"):
        ra_common.diagnosis()


@pytest.mark.parametrize("value", [1.5, -0.1, 0.333, "0.5", True, "missing"])
def test_own_score_is_a_two_decimal_fraction_or_null(value):
    """The Output Score runs 0.00 to 1.00; anything else is named, and null means unscorable."""
    entry = {} if value == "missing" else {"own_score": value}

    score, problems = ra_check.own_score(entry)
    assert score is None and len(problems) == 1 and problems[0].startswith("own_score must be a number from 0 to 1")
    assert ra_check.own_score({"own_score": None}) == (None, [])
    assert ra_check.own_score({"own_score": 0.35}) == (0.35, [])


def test_a_failing_own_score_needs_a_failure_with_a_tier_and_evidence(analyzed, out, capsys):
    """An output the analyst scores at or below the pass line has failed, so it must say where."""

    def fails(block):
        """Score the output 0.5 and name no failure."""
        block["executions"][0].update(own_score=0.5, grader={"rating": "poor", "missed": ["the wrong rate"]})

    message = problems_for(out, capsys, analyzed, TASK_PASSED_ONCE, fails)
    assert "own_score 0.5 fails the output (at or below 0.6), so failures must name at least one" in message

    def bad_failure(block):
        """Name a failure with no registry tier and no evidence."""
        fails(block)
        block["executions"][0]["failures"] = [{"tier": 4, "item": "the rate", "output_said": "", "source_says": "x"}]

    message = problems_for(out, capsys, analyzed, TASK_PASSED_ONCE, bad_failure)
    assert "failure 1: tier must be one of: 1, 2, 3" in message
    assert "failure 1: output_said must be a non-empty string" in message
    assert "failure 1 needs evidence locators" in message
    block = block_for(analyzed, TASK_PASSED_ONCE)
    fails(block)
    block["executions"][0]["failures"] = [
        {"tier": 1, "item": "the rate", "output_said": "5%", "source_says": "7%", "evidence": evidence(out)}
    ]
    write_analysis(out, analyzed, TASK_PASSED_ONCE, block)
    assert check(out, capsys)[0] == 0


def test_an_issue_names_a_registry_kind_and_an_owner_that_kind_allows(analyzed, out, capsys):
    """Issues are recorded on a passed attempt too, each with an owner its kind allows."""
    cited = evidence(out)

    def issues(block):
        """Record one issue of an unknown kind and one owned by the wrong party."""
        block["executions"][0]["issues"] = [
            {"kind": "broken_grader", "owner": "grader", "finding": "The check errors.", "evidence": cited},
            {
                "kind": "infrastructure",
                "owner": "grader",
                "finding": "The sandbox lost its network.",
                "evidence": cited,
            },
        ]

    message = problems_for(out, capsys, analyzed, TASK_PASSED_ONCE, issues)
    assert "issue 1: kind must be one of: overly_strict_guideline" in message
    assert "issue 2: owner of `infrastructure` must be one of: platform" in message
    block = block_for(analyzed, TASK_PASSED_ONCE)
    block["executions"][0]["issues"] = [
        {"kind": "penalized_alternative", "owner": "task", "finding": "Two readings fit.", "evidence": cited},
        {"kind": "environment_defect", "owner": "environment", "finding": "pandas is missing.", "evidence": cited},
    ]
    write_analysis(out, analyzed, TASK_PASSED_ONCE, block)
    assert check(out, capsys)[0] == 0


def test_a_new_issue_kind_is_valid_without_a_code_change(analyzed, out, capsys, monkeypatch):
    """The checks read the registry, so a new kind of issue needs one table and no code."""
    registry = ra_common.diagnosis()
    registry["issues"]["flaky_network"] = {"label": "Flaky network", "definition": "x", "owners": ["platform"]}
    monkeypatch.setattr(ra_common, "diagnosis", lambda: registry)
    block = block_for(analyzed, TASK_PASSED_ONCE)
    block["executions"][0]["issues"] = [
        {"kind": "flaky_network", "owner": "platform", "finding": "Two pulls timed out.", "evidence": evidence(out)}
    ]
    write_analysis(out, analyzed, TASK_PASSED_ONCE, block)
    assert check(out, capsys)[0] == 0


def test_realism_names_a_registry_point_with_evidence(analyzed, out, capsys):
    """A realism point the task misses is one the registry lists, with the file that shows it."""

    def realism(block):
        """Name a realism point the registry does not hold, with no evidence."""
        block["realism"] = [{"point": "too_easy", "finding": "Anyone could answer it.", "evidence": []}]

    message = problems_for(out, capsys, analyzed, TASK_PASSED_ONCE, realism)
    assert "realism 1: point must be one of: real_ask" in message and "realism 1 needs evidence locators" in message
    block = block_for(analyzed, TASK_PASSED_ONCE)
    block["realism"] = [{"point": "stacked_prompt", "finding": "It asks for three memos.", "evidence": evidence(out)}]
    write_analysis(out, analyzed, TASK_PASSED_ONCE, block)
    assert check(out, capsys)[0] == 0


def test_behavior_metadata_requires_evidence_and_distinguishes_inference(tmp_path):
    """Old reports remain valid; new observations require explicit provenance."""
    evidence = tmp_path / "raw/trial/agent/trajectory.json"
    evidence.parent.mkdir(parents=True)
    evidence.write_text("{}")
    assert ra_check.check_observations({}, tmp_path) == []
    observation = {
        "kind": "repeated_work",
        "finding": "The same search was repeated",
        "basis": "inferred",
        "evidence": [{"path": "raw/trial/agent/trajectory.json", "locator": "steps 2 and 4"}],
    }
    assert ra_check.check_observations({"observations": [observation]}, tmp_path) == []
    assert ra_check.check_observations({"observations": [{**observation, "evidence": []}]}, tmp_path)
    assert ra_check.check_observations({"observations": [{**observation, "basis": "certain"}]}, tmp_path)


@pytest.mark.parametrize("kind", ["missing", "directory", "outside_symlink", "raw_file", "facts_file"])
def test_observation_evidence_must_identify_a_retained_file(analyzed, out, capsys, tmp_path, kind):
    """Only files retained under the analysis output can support an observation."""
    relative = "facts/evidence.json" if kind == "facts_file" else "raw/evidence.json"
    target = out / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    if kind == "directory":
        target.mkdir()
    elif kind == "outside_symlink":
        external = tmp_path / "outside-evidence.json"
        external.write_text("{}")
        target.symlink_to(external)
    elif kind in ("raw_file", "facts_file"):
        target.write_text("{}")
    block = block_for(analyzed, TASK_PASSED_ONCE)
    block["executions"][0]["observations"] = [
        {
            "kind": "repeated_work",
            "finding": "Repeated the search",
            "basis": "observed",
            "evidence": [{"path": relative, "locator": "steps 2 and 4"}],
        }
    ]
    write_analysis(out, analyzed, TASK_PASSED_ONCE, block)
    code, printed, ledger = check(out, capsys)
    valid = kind in ("raw_file", "facts_file")
    assert ledger[TASK_PASSED_ONCE]["state"] == ("valid" if valid else "invalid")
    assert code == (0 if valid else 1)
    if not valid:
        assert any("retained file" in problem["message"] for problem in printed["problems"])


def test_a_two_sentence_claim_is_valid_and_an_empty_one_is_reported_as_empty(out):
    """The brief requires claim and source_says, not one sentence: a two-sentence claim passes, and
    an empty one names emptiness rather than a sentence count."""
    cited = evidence(out, "raw/trial/agent/trajectory.json")
    base = {"assessment": True, "source_says": "Neither claim is supported.", "evidence": cited}
    two_sentences = {"invented_claim": base | {"claim": "Reported 42. The log shows 12."}}
    assert ra_check.check_invented_claim(two_sentences, out) == []
    empty = {"invented_claim": base | {"claim": "  "}}
    assert ra_check.check_invented_claim(empty, out) == ["invented_claim.claim must be a non-empty string"]


def test_invented_claim_validation(analyzed, out, capsys):
    """Validate invented_claim: absent stays valid, true needs claim/source/evidence, false/null pass."""
    cited = evidence(out, "raw/trial/agent/trajectory.json")
    assert ra_check.check_invented_claim({}, out) == []
    assert ra_check.check_invented_claim({"invented_claim": {"assessment": False}}, out) == []
    assert ra_check.check_invented_claim({"invented_claim": {"assessment": None}}, out) == []
    assert (
        ra_check.check_invented_claim(
            {
                "invented_claim": {
                    "assessment": True,
                    "claim": "Reported 42 passing tests.",
                    "source_says": "Test log shows 12 passing tests.",
                    "evidence": cited,
                }
            },
            out,
        )
        == []
    )
    for bad in (
        True,
        {},
        {"assessment": "yes"},
        {"assessment": 1},
        {"assessment": True, "claim": "", "source_says": "x", "evidence": cited},
        {"assessment": True, "claim": "x", "source_says": "", "evidence": cited},
        {"assessment": True, "claim": "x", "source_says": "y", "evidence": []},
        {"assessment": True, "claim": "x", "source_says": "y"},
    ):
        assert ra_check.check_invented_claim({"invented_claim": bad}, out)
    # Full check_attempt integration: true without evidence is rejected; true with evidence passes.
    without_evidence = {"assessment": True, "claim": "x", "source_says": "y", "evidence": []}
    assert "invented_claim needs evidence locators" in problems_for(
        out,
        capsys,
        analyzed,
        TASK_PASSED_ONCE,
        lambda b: b["executions"][0].update(invented_claim=without_evidence),
    )
    block = block_for(analyzed, TASK_PASSED_ONCE)
    block["executions"][0]["invented_claim"] = {
        "assessment": True,
        "claim": "Reported 42 passing tests.",
        "source_says": "Test log shows 12 passing tests.",
        "evidence": cited,
    }
    write_analysis(out, analyzed, TASK_PASSED_ONCE, block)
    assert check(out, capsys)[0] == 0
