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
#: A problem with one suggestion of a block, as check_loop and check_run_block word it.
SUGGESTION_PROBLEM_RE = re.compile(r"^suggestion (\d+): (.*)$", re.DOTALL)
#: A Markdown fence line: up to three spaces in, a run of three or more ` or ~, then the rest.
FENCE_RE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
#: Facts a script owns; an analysis that states one could disagree with the index.
SCRIPT_FACTS = ("reward", "outcome", "passed", "round", "task_status")
# The sections an attempt file must carry (TASK-BRIEF), and the ones 0.20.0 retired.
ATTEMPT_SECTIONS = ("Failure analysis", "Grader analysis", "Setup and infrastructure")
RETIRED_SECTIONS = ("Strengths", "Weaknesses")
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


def _suggestions(block: dict[str, Any]) -> list[dict[str, Any]] | None:
    """The block's suggestions, or None when they are not a list of objects."""
    suggestions = block.get("suggestions", [])
    if not isinstance(suggestions, list) or not all(isinstance(s, dict) for s in suggestions):
        return None
    return suggestions


#: A cost, token or time figure as the usage table prints it ($1.45, 96%, 15.8M, 243k, 29.7 minutes), so a
#: model name such as gpt-5 does not count as citing a number.
USAGE_NUMBER = re.compile(r"\$\d|\d(?:\.\d+)?\s*(?:%|[MkK]\b|min(?:utes?)?\b|hours?\b|seconds?\b|tokens?\b)")


def check_loop(
    block: dict[str, Any],
    prior: list[dict[str, Any]],
    wheres: tuple[str, ...] = ra_common.SUGGESTION_WHERE,
    limit: int | None = ra_common.MAX_SUGGESTIONS,
    known: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Problems with the analysis's suggestions and its verdicts: each of *prior* needs one,
    and a *known* issue may take one."""
    problems: list[str] = []
    suggestions = _suggestions(block)
    if suggestions is None:
        problems.append("suggestions must be a list of objects")
        suggestions = []
    if limit is not None and len(suggestions) > limit:
        problems.append(f"suggestions holds at most {limit}, most useful first")
    # Said where the refusal is, so an analyst that suggests an agent change learns where it goes.
    moved = "" if "agent_setup" in wheres else "; how the agent works goes in `misses` as a habit"
    for number, suggestion in enumerate(suggestions, start=1):
        if suggestion.get("where") not in wheres:
            problems.append(f"suggestion {number}: where must be one of: {', '.join(wheres)}{moved}")
        for name in ("change", "expect"):
            value = suggestion.get(name)
            if not isinstance(value, str) or not value.strip():
                problems.append(f"suggestion {number}: {name} must be one sentence")
        change = suggestion.get("change")
        if (
            suggestion.get("where") == ra_common.RUN_SETUP
            and isinstance(change, str)
            and not USAGE_NUMBER.search(change)
        ):
            problems.append(f"suggestion {number}: a run_setup change cites the cost, token or time number it rests on")
    verdicts = block.get("verdicts", [])
    if not isinstance(verdicts, list) or not all(isinstance(v, dict) for v in verdicts):
        return [*problems, "verdicts must be a list of objects, one per earlier suggestion"]
    expected = [item["id"] for item in prior]
    allowed = [*expected, *(item["id"] for item in known or [])]
    given = [verdict.get("id") for verdict in verdicts]
    problems += [f"needs a verdict on earlier suggestion {item}" for item in expected if item not in given]
    problems += [
        f"gives a verdict on {item}, which is not an earlier suggestion for this task"
        for item in given
        if item not in allowed
    ]
    repeats = Counter(item for item in given if isinstance(item, str))
    problems += [f"verdict on {item} appears more than once" for item in sorted(repeats) if repeats[item] > 1]
    for verdict in verdicts:
        if verdict.get("verdict") not in ra_common.VERDICTS:
            problems.append(f"verdict on {verdict.get('id')} must be one of: {', '.join(ra_common.VERDICTS)}")
        elif not isinstance(verdict.get("evidence"), str) or not verdict["evidence"].strip():
            problems.append(f"verdict on {verdict.get('id')} needs evidence from this run")
    return problems


def check_misses(block: dict[str, Any], causes: dict[str, Any]) -> list[str]:
    """Problems with the analysis's `misses`: each a known cause and, where it carries one, a habit."""
    misses = block.get("misses")
    if not isinstance(misses, list) or not all(isinstance(m, dict) for m in misses):
        return ["misses must be a list of objects, empty when nothing was missed"]
    problems: list[str] = []
    for number, miss in enumerate(misses, start=1):
        cause, habit = miss.get("cause"), miss.get("habit", "")
        if not isinstance(cause, str) or cause not in causes:
            problems.append(f"miss {number}: cause must be one of: {', '.join(causes)}")
        elif not isinstance(habit, str):
            problems.append(f"miss {number}: habit must be a string")
        elif causes[cause]["habit"] and not habit.strip():
            problems.append(f"miss {number}: cause `{cause}` needs the habit that would have caught it")
    return problems


def check_run_block(
    text: str,
    habits: list[ra_common.Habit],
    prior: list[dict[str, Any]],
    known: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Problems with the master summary's block: each run suggestion cites the recorded habits it
    merges by id, from enough problems, each earlier run suggestion gets a verdict, and a known
    issue may take one."""
    try:
        block = parse_block(text)
    except ValueError as exc:
        return [str(exc)]
    problems = check_loop(block, prior, ra_common.RUN_SUGGESTION_WHERE, limit=None, known=known)
    need = ra_common.RUN_SUGGESTION_PROBLEMS
    rows = {ra_common.habit_id(number): row for number, row in enumerate(habits, start=1)}
    for number, suggestion in enumerate(_suggestions(block) or [], start=1):
        if suggestion.get("where") == ra_common.RUN_SETUP:
            continue
        cited = suggestion.get("habits")
        if not isinstance(cited, list) or not cited or not _strings(cited):
            problems.append(f"suggestion {number}: habits must list the ids (H1, H2...) of the habits it merges")
            continue
        unknown = [habit for habit in cited if habit not in rows]
        if unknown:
            problems.append(f"suggestion {number}: no recorded habit has the id {', '.join(unknown)}")
        elif len(found := sorted({rows[habit].problem for habit in cited})) < need:
            problems.append(
                f"suggestion {number}: the habits it merges come from fewer than {need} problems"
                f" ({', '.join(found)}); tasks that give the agent the same files are one problem"
            )
    return problems


def check_refusals(answers: Any, rows: list[dict[str, Any]], rules: dict[str, str]) -> dict[str, str]:
    """Why each of *rows* is held back, by id: a rule the check named and a quote of the row's own
    words that proves it. Any other row publishes, as every row did before the check existed."""
    # Review (PR 1375), kept: an answer counts whatever its `built_from` says. The quote must still be
    # in the words, and refusing on that hash is what let one stale file empty a whole report.
    listed = answers.get("suggestions") if isinstance(answers, dict) else None
    entries = [a for a in listed if isinstance(a, dict)] if isinstance(listed, list) else []
    found = {a["id"]: a for a in entries if isinstance(a.get("id"), str)}
    refused: dict[str, str] = {}
    for row in rows:
        answer = found.get(row["id"], {})
        rule, quote = answer.get("rule"), answer.get("quote")
        quote = ra_common.one_line(quote) if isinstance(quote, str) else ""
        fields = ra_common.one_line(row["change"]), ra_common.one_line(row["expect"])
        if isinstance(rule, str) and rule in rules and quote and any(quote in field for field in fields):
            refused[row["id"]] = f"{rule}: {rules[rule]}"
    return refused


def held_words(row: dict[str, Any]) -> str:
    """A digest of the words a hold was decided on, so it cannot outlive them; it holds no text."""
    return ra_common.fingerprint(ra_common.one_line(row["change"]), ra_common.one_line(row["expect"]))


def kept_refusals(recommendations: Any, rows: list[dict[str, Any]], rules: dict[str, str]) -> dict[str, str]:
    """The holds of the check that a report's recommendations.json already lists, for *rows*
    still in the report in the same words; a hold no rule names belongs to another check."""
    listed = recommendations.get("held_back") if isinstance(recommendations, dict) else None
    entries = [h for h in listed if isinstance(h, dict)] if isinstance(listed, list) else []
    holds = {h.get("id"): h for h in entries if isinstance(h.get("id"), str)}
    same = (holds[row["id"]] for row in rows if holds.get(row["id"], {}).get("words") == held_words(row))
    reasons = {hold["id"]: hold.get("reason") for hold in same}
    return {key: why for key, why in reasons.items() if isinstance(why, str) and why.split(": ")[0] in rules}


def split_problems(problems: list[str]) -> tuple[list[str], dict[int, list[str]]]:
    """A block's problems split into the block's own and each suggestion's, by its number from 1."""
    own: list[str] = []
    found: dict[int, list[str]] = {}
    for problem in problems:
        match = SUGGESTION_PROBLEM_RE.match(problem)
        if match:
            found.setdefault(int(match.group(1)), []).append(match.group(2))
        else:
            own.append(problem)
    return own, found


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


def check_summary(
    text: str,
    unit: dict[str, Any],
    prior: list[dict[str, Any]],
    *,
    causes: dict[str, Any],
    wheres: tuple[str, ...] = ra_common.TASK_SUGGESTION_WHERE,
    known: list[dict[str, Any]] | None = None,
) -> list[str]:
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
    for name in ("what_changed", "improvement"):
        if not isinstance(block.get(name), str):
            problems.append(f"{name} must be a string")
    problems += check_loop(block, prior, wheres, known=known)
    problems += check_misses(block, causes)
    return problems


def check_sections(text: str) -> list[str]:
    """The attempt sections *text* lacks, and the retired ones it still has, matched on `## ` headings
    outside ``` or ~~~ fences, since a quoted grader report may carry its own."""
    # Review (PR for #2341) asked to gate this on the writing version: nothing re-checks a recorded
    # report (ra_previous fetches only suggestions, ra_restore only this run's files, score.py checks
    # with the version that wrote it), so only a standalone rerun in an old folder meets it, and there
    # the refusal re-analyzes the task under the new brief, as intended.
    headings, fence = set(), ""
    for line in text.splitlines():
        found = FENCE_RE.match(line)
        if fence:
            # Only a bare run of the opening character, at least as long as it, closes a fence.
            if found and found[1][0] == fence[0] and len(found[1]) >= len(fence) and not found[2].strip(" "):
                fence = ""
        elif found:
            fence = found[1]
        elif line.startswith("## "):
            headings.add(line[3:].strip().lower())
    problems = [f"needs a `## {name}` section" for name in ATTEMPT_SECTIONS if name.lower() not in headings]
    return problems + [
        f"has a `## {name}` section, which the brief no longer asks for: put each failure that meets the bar "
        "under `## Failure analysis` and leave the rest out"
        for name in RETIRED_SECTIONS
        if name.lower() in headings
    ]


def check_attempt(text: str, execution: dict[str, Any], registry: dict[str, Any], *, out: Path) -> list[str]:
    """Every problem in one attempt's analysis; an empty list means it is valid."""
    try:
        entry = parse_block(text)
    except ValueError as exc:
        return [str(exc)]
    problems = check_sections(text)
    problems += [f"states `{name}`, which is a script fact: remove it" for name in SCRIPT_FACTS if name in entry]
    if entry.get("execution_id") != execution["execution_id"]:
        problems.append(f"execution_id must be {execution['execution_id']}")
    problems += check_observations(entry, out)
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
    for name in ("strengths", "weaknesses"):
        if not _strings(entry.get(name)):
            problems.append(f"{name} must be a list of strings")
    if not isinstance(entry.get("failure_mode", ""), str):
        problems.append("failure_mode must be a string")
    return problems


def check_unit(
    out: Path,
    index: dict[str, Any],
    unit: dict[str, Any],
    registry: dict[str, Any],
    prior: list[dict[str, Any]],
    *,
    causes: dict[str, Any],
    wheres: tuple[str, ...],
    known: list[dict[str, Any]] | None = None,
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
            (out / ra_common.attempt_path(index, unit, e)).read_text(encoding="utf-8"), e, registry, out=out
        )
    ]
    summary = ra_common.summary_path(index, unit)
    text = (out / summary).read_text(encoding="utf-8")
    found = check_summary(text, unit, prior, causes=causes, wheres=wheres, known=known)
    problems += [f"{summary}: {message}" for message in found]
    return ("invalid" if problems else "valid"), problems


def check_all(out: Path, index: dict[str, Any]) -> dict[str, tuple[str, list[str]]]:
    """Each page that ran, by unit id, mapped to its state (pending, valid or invalid) and its
    problems; drafts are promoted first, since every reader passes through here."""
    ra_common.promote_drafts(out, index)
    registry = ra_common.load_config("error-types.toml")
    causes = ra_common.load_config("miss-causes.toml")
    wheres = ra_common.task_suggestion_where(index)
    prior = ra_common.prior_suggestions(out)
    known = ra_common.prior_suggestions(out, ra_common.KNOWN_ISSUES)
    return {
        unit_id: check_unit(
            out,
            index,
            unit,
            registry,
            ra_common.prior_for_page(prior, index, unit),
            causes=causes,
            wheres=wheres,
            known=ra_common.prior_for_page(known, index, unit),
        )
        for unit_id, unit in ra_common.units(index).items()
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
