"""The aggregator keeps every finding that passes its gates; findings at one place are grouped.
Fixtures: ge-x599 trial 2f15c9fa's correctness P1 and language P2, two problems on one quote."""

import json
import re
from pathlib import Path

import pytest
from code_review_fixtures import PACKAGE

from review_core.aggregator.gates import GitReader
from review_core.aggregator.pipeline import finalize, first_pass, rebuild
from review_core.aggregator.validate import VALIDATED_SEVERITIES
from review_core.contracts.models import REVIEWERS, ContractError, load_findings, salvage_findings

SKILL_CORE = PACKAGE / "src/plugin/skills/review-orchestrator/scripts/review_core"
META = {"runner": "t", "model": "t", "effort": "t", "cli_version": "t", "sandbox_mode": "t"}


def _by_reviewer(findings: list[dict]) -> dict[str, dict]:
    """Findings by reviewer."""
    return {f["reviewer"]: f for f in findings}


def test_two_problems_on_the_same_lines_both_reach_the_validator(same_lines):
    """A finding is never dropped because another reviewer reported on its lines."""
    out, repo, base, head = same_lines

    candidates = first_pass(out, repo, base, head)

    found = _by_reviewer(candidates["findings"])
    assert set(found) == {"correctness", "language"}
    assert candidates["dropped"]["duplicate"] == 0
    assert found["correctness"]["also_raised_by"] == ["language"]
    assert found["language"]["also_raised_by"] == ["correctness"]
    given = json.loads((out / "validator-input.json").read_text())["findings"]
    assert [f["title"] for f in given] == [found["correctness"]["title"]]  # P2 is not validated


def test_a_decline_names_one_of_two_findings_on_the_same_lines(same_lines):
    """Two P1 findings on one quote from two reviewers get two verdict ids; declining one
    removes only that one."""
    out, repo, base, head = same_lines
    language = out / "findings.language.json"
    doc = json.loads(language.read_text())
    doc["findings"][0]["severity"] = "P1"
    language.write_text(json.dumps(doc))
    first_pass(out, repo, base, head)
    given = json.loads((out / "validator-input.json").read_text())["findings"]
    declined_title = doc["findings"][0]["title"]
    verdicts = [{"id": f["id"], "verdict": "declined" if f["title"] == declined_title else
                 "upheld", "reason": "r"} for f in given]  # fmt: skip
    (out / "validation.json").write_text(json.dumps({"verdicts": verdicts}))

    run = finalize(out, META)

    assert [f["reviewer"] for f in run["findings"]] == ["correctness"]
    assert run["envelope"]["dropped"]["validator_declined"] == 1
    declined = json.loads((out / "declined.json").read_text())
    assert [row["reviewer"] for row in declined] == ["language"]


def test_a_declined_finding_is_not_named_beside_the_one_kept(same_lines):
    """Review (PR 1239): grouping ran before the verdicts, so the kept correctness finding still
    named the declined language reviewer as also on its lines, in findings.json and a rebuild."""
    out, repo, base, head = same_lines
    language = out / "findings.language.json"
    doc = json.loads(language.read_text())
    doc["findings"][0]["severity"] = "P1"
    language.write_text(json.dumps(doc))
    first_pass(out, repo, base, head)
    given = json.loads((out / "validator-input.json").read_text())["findings"]
    verdicts = [{"id": f["id"], "verdict": "declined" if f["title"] == doc["findings"][0]["title"]
                 else "upheld", "reason": "r"} for f in given]  # fmt: skip
    (out / "validation.json").write_text(json.dumps({"verdicts": verdicts}))

    final = finalize(out, META)
    rebuilt, _ = rebuild(out, GitReader(repo, base, head), META)

    for run in (final, rebuilt):
        assert [(f["reviewer"], f["also_raised_by"]) for f in run["findings"]] == [
            ("correctness", [])
        ]


def test_the_skill_bundles_review_core_unchanged():
    """The orchestrator skill's copy of review_core is the package's own, byte for byte, so a
    fix to one cannot ship without the other."""
    copied = [p for p in SKILL_CORE.rglob("*") if p.is_file() and "__pycache__" not in p.parts]
    assert copied
    for path in copied:
        rel = path.relative_to(SKILL_CORE)
        source: Path = PACKAGE / "src" / "review_core" / rel
        assert path.read_bytes() == source.read_bytes(), rel


def _finding(**changes: object) -> dict:
    """One security finding as the contract has it, with `changes` applied."""
    return {"file": "calc.py", "line_start": 1, "line_end": 1, "side": "new", "quote": "x",
            "title": "t", "description": "d", "severity": "P2", "confidence": 75,
            "category": "security", "reviewer": "security", "scope": "in_diff",
            "fingerprint": None, **changes}  # fmt: skip


def test_a_finding_filed_under_another_reviewers_category_is_dropped() -> None:
    """The report files a finding under its category, so one must name its own reviewer."""
    wrong = _finding(category="tests")
    doc, dropped = salvage_findings({"findings": [wrong, _finding()]}, "security")
    assert dropped == 1
    assert [f.category for f in doc.findings] == ["security"]
    with pytest.raises(ContractError, match="category"):
        load_findings({"schema_version": 1, "reviewer": "security", "findings": [wrong]})


def test_the_schemas_hold_that_a_findings_category_is_its_own_reviewer() -> None:
    """For every reviewer, the run's schema rejects a finding filed under another's category, as its
    loader does; the reviewer's own schema, a Codex output schema, can only say so."""
    import jsonschema

    contracts = PACKAGE / "src/review_core/contracts"
    findings = json.loads((contracts / "findings.schema.json").read_text())
    category = findings["properties"]["findings"]["items"]["properties"]["category"]
    assert "the finding's own reviewer" in category["description"]
    run = json.loads((contracts / "run_envelope.schema.json").read_text())
    check = jsonschema.Draft7Validator(run["properties"]["findings"]["items"])
    for name in REVIEWERS:
        finding = _finding(category=name, reviewer=name, fingerprint="f", also_raised_by=[])
        assert not list(check.iter_errors(finding)), name
        for other in set(REVIEWERS) - {name}:
            assert list(check.iter_errors({**finding, "category": other})), (name, other)


def test_no_reviewer_skill_asks_for_a_field_the_findings_contract_lacks() -> None:
    """These fields come from the format the skills were ported from; a file using one fails."""
    absent = ("suggested_fix", "autofix_class", "residual_risks", "testing_gaps")
    for skill in sorted((PACKAGE / "src/plugin/skills").glob("review-*/SKILL.md")):
        text = skill.read_text(encoding="utf-8")
        assert not [name for name in absent if name in text], skill.parent.name


def test_no_reviewer_reference_tells_the_reviewer_to_edit_test_or_commit() -> None:
    """A reviewer writes only its findings file, so a reference it reads has it recommend a change,
    never make, test, commit or revert one."""
    edits = re.compile(r"make the change|\brun (the )?tests?\b|apply refinements"
                       r"|→ (commit|revert)\b", re.IGNORECASE)  # fmt: skip
    for ref in sorted((PACKAGE / "src/plugin/skills").glob("review-*/references/*.md")):
        lines = ref.read_text(encoding="utf-8").splitlines()
        found = [line for line in lines if edits.search(line)]
        assert not found, (str(ref.relative_to(PACKAGE)), found)


def test_a_reviewer_skill_names_the_severities_the_validator_checks() -> None:
    """A skill sentence on the validator's findings states `validator_input`'s rule: only these
    severities go on. The two skills that state it must keep it, so the check never empties."""
    rule = f"only a {' or '.join(VALIDATED_SEVERITIES)} finding goes on to the validator"
    claims = set()
    for name in REVIEWERS:
        skill = PACKAGE / f"src/plugin/skills/review-{name.replace('_', '-')}/SKILL.md"
        for sentence in re.split(r"(?<=[.;?!])\s+", skill.read_text(encoding="utf-8")):
            if re.search(r"\bthe validator\b", sentence) and "finding" in sentence:
                assert rule in sentence, (name, sentence[:120])
                claims.add(name)
    assert claims >= {"tests", "language"}
