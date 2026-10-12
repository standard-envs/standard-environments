#!/usr/bin/env python3
"""Validate each task analysis against the error-type registry and the index, and write ledger.tsv.
Exit 0 when every task that ran has a valid analysis, 1 with one numbered line per problem."""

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
LEDGER_COLUMNS = ("task_id", "task", "capability", "state", "problems", "analysis_path")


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


def check_loop(block: dict[str, Any], prior: list[dict[str, Any]]) -> list[str]:
    """Problems with the analysis's suggestions and its verdicts on the earlier ones."""
    problems: list[str] = []
    suggestions = block.get("suggestions", [])
    if not isinstance(suggestions, list) or not all(isinstance(s, dict) for s in suggestions):
        problems.append("suggestions must be a list of objects")
        suggestions = []
    if len(suggestions) > ra_common.MAX_SUGGESTIONS:
        problems.append(f"suggestions holds at most {ra_common.MAX_SUGGESTIONS}, most useful first")
    for number, suggestion in enumerate(suggestions, start=1):
        if suggestion.get("where") not in ra_common.SUGGESTION_WHERE:
            problems.append(f"suggestion {number}: where must be one of: {', '.join(ra_common.SUGGESTION_WHERE)}")
        for name in ("change", "expect"):
            if not str(suggestion.get(name) or "").strip():
                problems.append(f"suggestion {number}: {name} must be one sentence")
    verdicts = block.get("verdicts", [])
    if not isinstance(verdicts, list) or not all(isinstance(v, dict) for v in verdicts):
        return [*problems, "verdicts must be a list of objects, one per earlier suggestion"]
    expected = [item["id"] for item in prior]
    given = [verdict.get("id") for verdict in verdicts]
    problems += [f"needs a verdict on earlier suggestion {item}" for item in expected if item not in given]
    problems += [
        f"gives a verdict on {item}, which is not an earlier suggestion for this task"
        for item in given
        if item not in expected
    ]
    repeats = Counter(item for item in given if isinstance(item, str))
    problems += [f"verdict on {item} appears more than once" for item in sorted(repeats) if repeats[item] > 1]
    for verdict in verdicts:
        if verdict.get("verdict") not in ra_common.VERDICTS:
            problems.append(f"verdict on {verdict.get('id')} must be one of: {', '.join(ra_common.VERDICTS)}")
        elif not str(verdict.get("evidence") or "").strip():
            problems.append(f"verdict on {verdict.get('id')} needs evidence from this run")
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
        if not all(isinstance(observation.get(key), str) and observation[key].strip() for key in ("kind", "finding")):
            problems.append("observation needs kind and finding strings")
        if observation.get("basis") not in ("observed", "inferred"):
            problems.append("observation basis must be observed or inferred")
        evidence = observation.get("evidence")
        if not isinstance(evidence, list) or not evidence:
            problems.append("observation needs evidence locators")
            continue
        for ref in evidence:
            if not isinstance(ref, dict):
                problems.append("observation evidence must be an object")
                continue
            path = ref.get("path")
            if not isinstance(path, str) or not path.startswith(("raw/", "facts/")) or ".." in Path(path).parts:
                problems.append("observation evidence path must be relative to raw/ or facts/")
            else:
                try:
                    evidence_file = (out / path).resolve(strict=True)
                    retained = evidence_file.is_relative_to(out.resolve()) and evidence_file.is_file()
                except (OSError, ValueError, RuntimeError):
                    retained = False
                if not retained:
                    problems.append("observation evidence must identify a retained file under the analysis output")
            if not isinstance(ref.get("locator"), str) or not ref["locator"].strip():
                problems.append("observation evidence needs a locator")
    return problems


def check_analysis(
    text: str,
    task_id: str,
    executions: list[dict[str, Any]],
    registry: dict[str, Any],
    prior: list[dict[str, Any]] | None = None,
    *,
    out: Path,
) -> list[str]:
    """Every problem in one task's analysis; an empty list means it is valid."""
    try:
        block = parse_block(text)
    except ValueError as exc:
        return [str(exc)]
    problems = [f"states `{name}`, which is a script fact: remove it" for name in SCRIPT_FACTS if name in block]
    if block.get("task_id") != task_id:
        problems.append(f"task_id must be {task_id}")
    for name in ("what_changed", "improvement"):
        if not isinstance(block.get(name), str):
            problems.append(f"{name} must be a string")
    problems += check_loop(block, prior or [])
    entries = block.get("executions")
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        return [*problems, "executions must be a list of objects, one per execution"]
    held = {e["execution_id"]: e for e in executions}
    ids = [entry.get("execution_id") for entry in entries]
    named = {execution_id for execution_id in ids if isinstance(execution_id, str)}
    problems += [f"missing execution {execution_id}" for execution_id in held if execution_id not in named]
    counts = Counter(execution_id for execution_id in ids if isinstance(execution_id, str))
    problems += [
        f"execution {execution_id} appears more than once" for execution_id in sorted(named) if counts[execution_id] > 1
    ]
    for entry in entries:
        execution_id = entry.get("execution_id")
        if not isinstance(execution_id, str):
            problems.append(f"execution_id must be a string, got {json.dumps(execution_id)}")
            continue
        if execution_id not in held:
            problems.append(f"names execution {execution_id}, which the index does not hold for this task")
            continue
        where = f"execution {execution_id}"
        problems += [f"{where}: {message}" for message in check_observations(entry, out)]
        problems += [
            f"{where} states `{name}`, which is a script fact: remove it" for name in SCRIPT_FACTS if name in entry
        ]
        error_type = entry.get("error_type") or None
        if error_type is not None and not isinstance(error_type, str):
            problems.append(f"{where}: error_type must be a string naming one cause, one of: {', '.join(registry)}")
        elif held[execution_id]["passed"]:
            if error_type:
                problems.append(f"{where} passed, so its error_type must be empty")
        elif error_type is None:
            problems.append(
                f"{where} has no recorded pass and needs an error_type "
                f"(unknown with an error_reason for missing grading evidence), one of: {', '.join(registry)}"
            )
        elif error_type not in registry:
            problems.append(f"{where} has error_type `{error_type}`, which is not one of: {', '.join(registry)}")
        elif error_type == "unknown" and not str(entry.get("error_reason") or "").strip():
            problems.append(f"{where} uses `unknown`, which needs an error_reason saying what was checked")
        for name in ("strengths", "weaknesses"):
            if not _strings(entry.get(name)):
                problems.append(f"{where}: {name} must be a list of strings")
        if not isinstance(entry.get("failure_mode", ""), str):
            problems.append(f"{where}: failure_mode must be a string")
    return problems


def check_all(out: Path, index: dict[str, Any]) -> dict[str, tuple[str, list[str]]]:
    """Each task that ran mapped to its state (pending, valid or invalid) and its problems;
    drafts are promoted first, since every reader passes through here."""
    ra_common.promote_drafts(out, index)
    registry = ra_common.load_config("error-types.toml")
    prior = ra_common.prior_suggestions(out)
    results: dict[str, tuple[str, list[str]]] = {}
    for task_id, executions in ra_common.rounds(index).items():
        if not executions:
            continue
        path = out / ra_common.analysis_path(index, task_id)
        if not path.is_file():
            results[task_id] = ("pending", ["no analysis file yet"])
            continue
        earlier = prior.get(index["tasks"][task_id]["name"], [])
        problems = check_analysis(path.read_text(encoding="utf-8"), task_id, executions, registry, earlier, out=out)
        results[task_id] = ("invalid" if problems else "valid", problems)
    return results


def write_ledger(out: Path, index: dict[str, Any], results: dict[str, tuple[str, list[str]]]) -> None:
    """Record each task's state as of this check."""
    lines = ["\t".join(LEDGER_COLUMNS)]
    for task_id, (state, problems) in results.items():
        task = index["tasks"][task_id]
        row = (
            task_id,
            task["name"],
            task["capability_key"],
            state,
            str(len(problems) if state == "invalid" else 0),
            ra_common.analysis_path(index, task_id),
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
    problems = [
        {"task_id": task_id, "analysis_path": ra_common.analysis_path(index, task_id), "message": message}
        for task_id, (_, messages) in results.items()
        for message in messages
    ]
    states = [state for state, _ in results.values()]
    payload = {state: states.count(state) for state in ("valid", "invalid", "pending")} | {"problems": problems}
    lines = [f"{number}. {p['analysis_path']}: {p['message']}" for number, p in enumerate(problems, start=1)]
    emit(payload, args.json, lines or [f"{len(states)} task analyses are valid"])
    return EXIT_FINDINGS if problems else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
