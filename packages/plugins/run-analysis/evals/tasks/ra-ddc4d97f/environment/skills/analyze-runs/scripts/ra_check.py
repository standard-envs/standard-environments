#!/usr/bin/env python3
"""Validate each task analysis against the error-type and diagnosis registries and the index, and
write ledger.tsv. Exit 0 when every task that ran has a valid analysis, 1 with one numbered line per problem."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import ra_common
from ra_common import EXIT_FINDINGS, EXIT_OK, cli, emit

FENCED_JSON_RE = re.compile(r"^```json[ \t]*\n(.*?)^```[ \t]*$", re.MULTILINE | re.DOTALL)
#: Facts a script owns; an analysis that states one could disagree with the index.
SCRIPT_FACTS = ("reward", "outcome", "passed", "round", "task_status")
LEDGER_COLUMNS = ("task_id", "task", "configuration", "capability", "state", "problems", "analysis_path")


def parse_block(text: str) -> dict[str, Any]:
    """The last fenced json block of an analysis, or a ValueError saying what to fix."""
    blocks = FENCED_JSON_RE.findall(text)
    if not blocks:
        raise ValueError("has no fenced json block: end the file with ```json ... ``` holding the typed fields")
    try:
        block = json.loads(blocks[-1])
    except json.JSONDecodeError as exc:
        raise ValueError(f"last json block is not valid JSON ({exc.msg} at line {exc.lineno} of the block)") from None
    if not isinstance(block, dict):
        raise ValueError("last json block must be a JSON object")  # noqa: TRY004 - callers report every parse problem as ValueError
    return block


def _strings(value: Any) -> bool:
    """Whether *value* is a list of strings."""
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _text(value: Any) -> bool:
    """Whether *value* is a string with words in it."""
    return isinstance(value, str) and bool(value.strip())


def _objects(block: dict[str, Any], name: str) -> list[dict[str, Any]] | None:
    """The block's list of objects under *name*, or None when it is absent or not one."""
    value = block.get(name)
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        return None
    return value


def check_evidence(evidence: Any, out: Path, label: str) -> list[str]:
    """Problems with one finding's evidence: at least one locator, each naming a file retained
    under raw/ or facts/ of the analysis output."""
    if not isinstance(evidence, list) or not evidence:
        return [f"{label} needs evidence locators"]
    problems = []
    for ref in evidence:
        if not isinstance(ref, dict):
            problems.append(f"{label} evidence must be an object")
            continue
        path = ref.get("path")
        if not isinstance(path, str) or not path.startswith(("raw/", "facts/")) or ".." in Path(path).parts:
            problems.append(f"{label} evidence path must be relative to raw/ or facts/")
        else:
            try:
                evidence_file = (out / path).resolve(strict=True)
                retained = evidence_file.is_relative_to(out.resolve()) and evidence_file.is_file()
            except (OSError, ValueError, RuntimeError):
                retained = False
            if not retained:
                problems.append(f"{label} evidence must identify a retained file under the analysis output")
        if not _text(ref.get("locator")):
            problems.append(f"{label} evidence needs a locator")
    return problems


def check_observations(entry: dict[str, Any], out: Path) -> list[str]:
    """Validate optional behavior metadata and require explicit evidence locators."""
    observations = entry.get("observations", [])
    if not isinstance(observations, list):
        return ["observations must be a list"]
    problems = []
    for observation in observations:
        if not isinstance(observation, dict):
            problems.append("observation must be an object")
            continue
        if not all(_text(observation.get(key)) for key in ("kind", "finding")):
            problems.append("observation needs kind and finding strings")
        if observation.get("basis") not in ("observed", "inferred"):
            problems.append("observation basis must be observed or inferred")
        problems += check_evidence(observation.get("evidence"), out, "observation")
    return problems


def check_invented_claim(entry: dict[str, Any], out: Path) -> list[str]:
    """Validate optional invented_claim assessment; absent stays valid on old reports."""
    if "invented_claim" not in entry:
        return []
    ic = entry["invented_claim"]
    if not isinstance(ic, dict):
        return ['invented_claim must be an object: {"assessment": true | false | null, ...}']
    if "assessment" not in ic:
        return ["invented_claim.assessment must be true, false, or null"]
    assessment = ic["assessment"]
    if assessment is not None and not isinstance(assessment, bool):
        return ["invented_claim.assessment must be true, false, or null"]
    problems: list[str] = []
    if assessment is True:
        # A review asked for a sentence count: the brief and ADR-0034 require claim and
        # source_says, not one sentence, so none is added (on the failures fields too).
        # Counting text would refuse claims the contract allows.
        problems += [
            f"invented_claim.{name} must be a non-empty string"
            for name in ("claim", "source_says")
            if not _text(ic.get(name))
        ]
        problems += check_evidence(ic.get("evidence"), out, "invented_claim")
        return problems
    for name in ("claim", "source_says"):
        if name in ic and not isinstance(ic[name], str):
            problems.append(f"invented_claim.{name} must be a string")
    if "evidence" in ic:
        if not isinstance(ic["evidence"], list):
            problems.append("invented_claim evidence must be a list")
        elif ic["evidence"]:
            problems += check_evidence(ic["evidence"], out, "invented_claim")
    return problems


def own_score(entry: dict[str, Any]) -> tuple[float | None, list[str]]:
    """The attempt's own score, or None when the analyst could not score it, with any problem."""
    score = entry.get("own_score", "missing")
    if score is None:
        return None, []
    number = isinstance(score, (int, float)) and not isinstance(score, bool)
    if number and 0 <= score <= 1 and abs(round(score, 2) - score) < 1e-9:
        return float(score), []
    return None, ["own_score must be a number from 0 to 1 with at most two decimals, or null when unscorable"]


def check_failures(entry: dict[str, Any], score: float | None, diagnosis: dict[str, Any], out: Path) -> list[str]:
    """Problems with the attempt's failures: each a registry tier, its item, both sides and evidence,
    and at least one whenever the analyst's own score fails the output."""
    failures = _objects(entry, "failures")
    if failures is None:
        return ["failures must be a list of objects, empty when there is none"]
    tiers = diagnosis["tiers"]
    problems: list[str] = []
    for number, failure in enumerate(failures, start=1):
        tier = failure.get("tier")
        if not isinstance(tier, int) or isinstance(tier, bool) or str(tier) not in tiers:
            problems.append(f"failure {number}: tier must be one of: {', '.join(tiers)}")
        problems += [
            f"failure {number}: {name} must be a non-empty string"
            for name in ("item", "output_said", "source_says")
            if not _text(failure.get(name))
        ]
        problems += check_evidence(failure.get("evidence"), out, f"failure {number}")
    line = diagnosis["pass_line"]
    if score is not None and score <= line and not failures:
        problems.append(
            f"own_score {score:g} fails the output (at or below {line:g}), so failures must name at least one"
        )
    return problems


def check_grader(
    entry: dict[str, Any], score: float | None, reward: float | None, diagnosis: dict[str, Any]
) -> list[str]:
    """Problems with the grader rating: one the gap between the two scores allows, never one the
    registry refuses on a false pass (the grader passed what the analyst fails), null when a score is unknown."""
    grader = entry.get("grader")
    if not isinstance(grader, dict):
        return ['grader must be an object: {"rating": ..., "missed": [...]}']
    ratings = diagnosis["ratings"]
    problems = [] if _strings(grader.get("missed", [])) else ["grader.missed must be a list of strings"]
    rating = grader.get("rating")
    if rating is None and "rating" in grader:
        return problems
    if not isinstance(rating, str) or rating not in ratings:
        return [*problems, f"grader.rating must be one of: {', '.join(ratings)}, or null"]
    if score is None or reward is None:
        return [*problems, "grader.rating must be null while own_score or the grader's score is unknown"]
    gap = ra_common.grader_gap(score, reward)
    best = ra_common.best_rating(ratings, gap)
    order = list(ratings)
    if order.index(rating) < order.index(best):
        problems.append(f"grader.rating `{rating}` is better than a gap of {gap:.2f} allows: at best `{best}`")
    line = diagnosis["pass_line"]
    if ratings[rating].get("refused_on_false_pass") and reward > line >= score:
        problems.append(
            f"grader.rating cannot be `{rating}`: the grader passed (above {line:g}) an output your own_score fails"
        )
    return problems


def check_issues(entry: dict[str, Any], diagnosis: dict[str, Any], out: Path) -> list[str]:
    """Problems with the issues the analyst met: each a registry kind, an owner that kind allows,
    one sentence and its evidence."""
    issues = _objects(entry, "issues")
    if issues is None:
        return ["issues must be a list of objects, empty when there is none"]
    kinds = diagnosis["issues"]
    problems: list[str] = []
    for number, issue in enumerate(issues, start=1):
        kind = issue.get("kind")
        if not isinstance(kind, str) or kind not in kinds:
            problems.append(f"issue {number}: kind must be one of: {', '.join(kinds)}")
        elif issue.get("owner") not in kinds[kind]["owners"]:
            problems.append(f"issue {number}: owner of `{kind}` must be one of: {', '.join(kinds[kind]['owners'])}")
        if not _text(issue.get("finding")):
            problems.append(f"issue {number}: finding must be one sentence")
        problems += check_evidence(issue.get("evidence"), out, f"issue {number}")
    return problems


def check_realism(block: dict[str, Any], diagnosis: dict[str, Any], out: Path) -> list[str]:
    """Problems with the realism points a summary says the task misses: each a registry point,
    one sentence and its evidence."""
    realism = _objects(block, "realism")
    if realism is None:
        return ["realism must be a list of objects, empty when the task meets every point"]
    points = diagnosis["realism"]
    problems: list[str] = []
    for number, miss in enumerate(realism, start=1):
        point = miss.get("point")
        if not isinstance(point, str) or point not in points:
            problems.append(f"realism {number}: point must be one of: {', '.join(points)}")
        if not _text(miss.get("finding")):
            problems.append(f"realism {number}: finding must be one sentence")
        problems += check_evidence(miss.get("evidence"), out, f"realism {number}")
    return problems


def check_summary(text: str, unit: dict[str, Any], *, out: Path, diagnosis: dict[str, Any]) -> list[str]:
    """Every problem in one page's summary; an empty list means it is valid."""
    try:
        block = parse_block(text)
    except ValueError as exc:
        return [str(exc)]
    problems = [f"states `{name}`, which is a script fact: remove it" for name in SCRIPT_FACTS if name in block]
    if block.get("task_id") != unit["task_id"]:
        problems.append(f"task_id must be {unit['task_id']}")
    if block.get("configuration") != unit["configuration"]:
        problems.append(f"configuration must be {unit['configuration']}")
    if "executions" in block:
        problems.append("executions belong in the attempt files, not the summary: remove it")
    held = [e["execution_id"] for e in unit["executions"]]
    named = block.get("attempts")
    if not isinstance(named, list) or not _strings(named):
        problems.append("attempts must list the execution id of each attempt this summary compares")
    else:
        listed, ran = set(named), set(held)
        problems += [f"attempts is missing {execution_id}" for execution_id in held if execution_id not in listed]
        problems += [
            f"attempts names {execution_id}, which is not an attempt of this task and configuration"
            for execution_id in dict.fromkeys(named)
            if execution_id not in ran
        ]
        problems += [f"attempt {i} appears more than once" for i, n in Counter(named).items() if n > 1]
    if not isinstance(block.get("what_changed"), str):
        problems.append("what_changed must be a string")
    problems += check_realism(block, diagnosis, out)
    return problems


def check_attempt(
    text: str, execution: dict[str, Any], registry: dict[str, Any], *, out: Path, diagnosis: dict[str, Any]
) -> list[str]:
    """Every problem in one attempt's analysis; an empty list means it is valid."""
    try:
        entry = parse_block(text)
    except ValueError as exc:
        return [str(exc)]
    problems = [f"states `{name}`, which is a script fact: remove it" for name in SCRIPT_FACTS if name in entry]
    if entry.get("execution_id") != execution["execution_id"]:
        problems.append(f"execution_id must be {execution['execution_id']}")
    problems += check_observations(entry, out)
    problems += check_invented_claim(entry, out)
    error_type = entry.get("error_type") or None
    if error_type is not None and not isinstance(error_type, str):
        problems.append(f"error_type must be a string naming one cause, one of: {', '.join(registry)}")
    elif execution["passed"]:
        if error_type:
            problems.append("this execution passed, so its error_type must be empty")
    elif error_type is None:
        problems.append(
            "this execution has no recorded pass and needs an error_type "
            f"(unknown with an error_reason for missing grading evidence), one of: {', '.join(registry)}"
        )
    elif error_type not in registry:
        problems.append(f"error_type `{error_type}` is not one of: {', '.join(registry)}")
    elif error_type == "unknown" and not str(entry.get("error_reason") or "").strip():
        problems.append("`unknown` needs an error_reason saying what was checked")
    if not isinstance(entry.get("failure_mode", ""), str):
        problems.append("failure_mode must be a string")
    score, found = own_score(entry)
    problems += found
    problems += check_failures(entry, score, diagnosis, out)
    problems += check_grader(entry, score, execution.get("reward"), diagnosis)
    problems += check_issues(entry, diagnosis, out)
    return problems


def check_unit(
    out: Path, index: dict[str, Any], unit: dict[str, Any], registry: dict[str, Any], diagnosis: dict[str, Any]
) -> tuple[str, list[str]]:
    """A unit's state (pending, valid or invalid) and its problems, each prefixed by its file;
    pending while any of its files is missing."""
    missing = [path for path in ra_common.unit_files(index, unit) if not (out / path).is_file()]
    if missing:
        return "pending", [f"{path}: no analysis file yet" for path in missing]
    problems = [
        f"{ra_common.attempt_path(index, unit, e)}: {message}"
        for e in unit["executions"]
        for message in check_attempt(
            (out / ra_common.attempt_path(index, unit, e)).read_text(encoding="utf-8"),
            e,
            registry,
            out=out,
            diagnosis=diagnosis,
        )
    ]
    summary = ra_common.summary_path(index, unit)
    text = (out / summary).read_text(encoding="utf-8")
    problems += [f"{summary}: {message}" for message in check_summary(text, unit, out=out, diagnosis=diagnosis)]
    return ("invalid" if problems else "valid"), problems


def check_all(out: Path, index: dict[str, Any]) -> dict[str, tuple[str, list[str]]]:
    """Each page that ran, by unit id, mapped to its state (pending, valid or invalid) and its
    problems; drafts are promoted first, since every reader passes through here."""
    ra_common.promote_drafts(out, index)
    registry = ra_common.load_config("error-types.toml")
    diagnosis = ra_common.diagnosis()
    return {
        unit_id: check_unit(out, index, unit, registry, diagnosis) for unit_id, unit in ra_common.units(index).items()
    }


def write_ledger(out: Path, index: dict[str, Any], results: dict[str, tuple[str, list[str]]]) -> None:
    """Record each unit's state as of this check."""
    lines = ["\t".join(LEDGER_COLUMNS)]
    units = ra_common.units(index)
    for unit_id, (state, problems) in results.items():
        unit = units[unit_id]
        task = index["tasks"][unit["task_id"]]
        row = (
            unit["task_id"],
            ra_common.page_name(index, unit),
            unit["configuration"],
            task["capability_key"],
            state,
            str(len(problems) if state == "invalid" else 0),
            ra_common.summary_path(index, unit),
        )
        lines.append("\t".join(row))
    ra_common.write_text(out / "ledger.tsv", "\n".join(lines) + "\n")


@cli
def main(argv: list[str] | None = None) -> int:
    """Check every task analysis under an output folder."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", required=True, type=Path, help="output folder holding run.json")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    index = ra_common.load_index(args.out)
    results = check_all(args.out, index)
    write_ledger(args.out, index, results)
    units = ra_common.units(index)
    problems = [
        {
            "task_id": units[unit_id]["task_id"],
            "configuration": units[unit_id]["configuration"],
            "analysis_path": ra_common.summary_path(index, units[unit_id]),
            "message": message,
        }
        for unit_id, (_, messages) in results.items()
        for message in messages
    ]
    states = [state for state, _ in results.values()]
    payload = {state: states.count(state) for state in ("valid", "invalid", "pending")} | {"problems": problems}
    lines = [f"{number}. {p['message']}" for number, p in enumerate(problems, start=1)]
    emit(payload, args.json, lines or [f"{len(states)} task analyses are valid"])
    return EXIT_FINDINGS if problems else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
