"""ra_check: an analysis is valid only with registry error types and exactly the executions the index holds."""

from __future__ import annotations

import json

import pytest
import ra_check
import ra_common
from ra_test_support import (
    ATTEMPT_PROSE,
    ATTEMPT_PROSE_0_19,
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
    (out / ra_common.attempt_path(index, unit, newest)).write_text(ATTEMPT_PROSE + fenced(entry))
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
        block["executions"][0]["strengths"] = "fast"
        block["improvement"] = None

    message = problems_for(out, capsys, analyzed, TASK_FAILED_THEN_PASSED, break_types)
    assert "strengths must be a list of strings" in message and "improvement must be a string" in message


def test_a_new_registry_row_is_valid_without_a_code_change(analyzed, out, capsys, monkeypatch):
    """A new registry row is valid without a code change."""
    registry = {
        **ra_common.load_config("error-types.toml"),
        "model_refusal": {"label": "Model refusal", "definition": "x", "signals": []},
    }
    monkeypatch.setattr(ra_common, "load_config", lambda name: registry)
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


def test_an_attempt_without_the_failure_and_grader_analyses_is_refused(analyzed, out, capsys):
    """A 0.19.0-shaped attempt (Strengths and Weaknesses, no analyses) is refused; a 0.20.0 one passes."""
    unit = task_units(analyzed, TASK_FAILED_THEN_PASSED)[0]
    failed = next(e for e in unit["executions"] if not e["passed"])
    attempt = out / ra_common.attempt_path(analyzed, unit, failed)
    entries = block_for(analyzed, TASK_FAILED_THEN_PASSED)["executions"]
    block = fenced(next(e for e in entries if e["execution_id"] == failed["execution_id"]))
    attempt.write_text(ATTEMPT_PROSE_0_19 + block)
    code, printed, ledger = check(out, capsys)
    message = " | ".join(p["message"] for p in printed["problems"] if p["task_id"] == TASK_FAILED_THEN_PASSED)
    assert code == 1 and ledger[TASK_FAILED_THEN_PASSED]["state"] == "invalid"
    for name in ("Failure analysis", "Grader analysis", "Setup and infrastructure"):
        assert f"needs a `## {name}` section" in message
    assert "`## Strengths`" in message and "`## Weaknesses`" in message
    attempt.write_text(ATTEMPT_PROSE + block)
    assert check(out, capsys)[0] == 0


def test_a_heading_inside_a_quoted_fence_is_not_a_section():
    """A grader report quoted in a fence may hold `## Weaknesses`; a heading only inside a fence is no section."""
    quoted = "```\n## Weaknesses\n- the total is wrong\n```\n"
    assert ra_check.check_sections(ATTEMPT_PROSE + quoted) == []
    fenced_only = ATTEMPT_PROSE.replace("## Grader analysis\n", "```\n## Grader analysis\n```\n")
    assert ra_check.check_sections(fenced_only) == ["needs a `## Grader analysis` section"]


def test_a_tilde_or_indented_fence_hides_its_headings():
    """Review (PR 2356): a `~~~` quote, or a fence opened up to three spaces in, keeps its
    `## Weaknesses` out of the sections."""
    tilde = "~~~markdown\n## Weaknesses\n- the total is wrong\n~~~\n"
    assert ra_check.check_sections(ATTEMPT_PROSE + tilde) == []
    indented = "   ```\n## Weaknesses\n   ```\n"
    assert ra_check.check_sections(ATTEMPT_PROSE + indented) == []


def test_only_a_bare_fence_at_least_as_long_closes_a_quote():
    """Review (PR 2356): a three-backtick block inside a four-backtick quote, or a fence line naming
    a language, leaves the quote open, so its `## Weaknesses` is no section."""
    longer = "````markdown\n```\n## Weaknesses\n- the total is wrong\n```\n````\n"
    assert ra_check.check_sections(ATTEMPT_PROSE + longer) == []
    named = "```\nlog\n```text\n## Weaknesses\n```\n"
    assert ra_check.check_sections(ATTEMPT_PROSE + named) == []


def test_an_attempt_listed_twice_in_the_summary_is_named(analyzed, out, capsys):
    """An attempt listed twice in the summary is named."""

    def twice(block):
        """List the first attempt a second time."""
        unit = task_units(analyzed, TASK_FAILED_THEN_PASSED)[0]
        ids = [e["execution_id"] for e in unit["executions"]]
        block["attempts"] = [*ids, ids[0]]

    assert "appears more than once" in problems_for(out, capsys, analyzed, TASK_FAILED_THEN_PASSED, twice)


def test_a_verdict_given_twice_for_one_earlier_suggestion_is_named():
    """The contract is one verdict per earlier suggestion; a repeat would be counted twice."""
    prior = [{"id": "s1"}]
    block = {
        "suggestions": [],
        "verdicts": [
            {"id": "s1", "verdict": ra_common.VERDICTS[0], "evidence": "seen"},
            {"id": "s1", "verdict": ra_common.VERDICTS[0], "evidence": "seen again"},
        ],
    }

    problems = ra_check.check_loop(block, prior)

    assert any("more than once" in problem for problem in problems), problems


def test_a_known_issue_needs_no_verdict_and_may_take_one():
    """A known issue is memory: silence is fine, and a verdict on it is kept like any other."""
    known = [{"id": "issue:a"}]
    said = {"verdict": "no_change", "evidence": "Step 4 still skips it."}
    silent = {"suggestions": [], "verdicts": []}
    heard = {"suggestions": [], "verdicts": [{"id": "issue:a", **said}]}
    stray = {"suggestions": [], "verdicts": [{"id": "issue:b", **said}]}

    assert ra_check.check_loop(silent, [], known=known) == []
    assert ra_check.check_loop(heard, [], known=known) == []
    assert "issue:b" in " ".join(ra_check.check_loop(stray, [], known=known))


def test_a_verdict_whose_id_is_not_text_is_named_beside_known_issues():
    """A list id cannot be looked up in a set, and a bad block is a problem, never a crash."""
    block = {"suggestions": [], "verdicts": [{"id": ["issue:a"], "verdict": "no_change", "evidence": "Seen."}]}

    assert "is not an earlier suggestion" in " ".join(ra_check.check_loop(block, [], known=[{"id": "issue:a"}]))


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
