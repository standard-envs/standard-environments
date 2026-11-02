"""Shared pieces of the run-analysis scripts: exit codes, the index and the registries.
Stdlib only, so every script runs under a bare `python3`."""

from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import sys
import tempfile
import tomllib
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, NamedTuple, cast

EXIT_OK = 0
EXIT_FINDINGS = 1
EXIT_FATAL = 2

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def plugin_version() -> str:
    """This plugin's version: the app's `plugin.toml` beside `src/`, or a packed skill folder's VERSION."""
    manifest = PLUGIN_ROOT.parent / "plugin.toml"
    if manifest.is_file():
        return tomllib.loads(manifest.read_text(encoding="utf-8"))["version"]
    return (PLUGIN_ROOT / "VERSION").read_text(encoding="utf-8").strip()


INDEX_NAME = "run.json"
#: The improve loop: each analysis suggests changes, and the next one judges them.
RECOMMENDATIONS_NAME = "recommendations.json"
#: The suggestion check's answers, beside the report and never filed: a row may quote a leak.
SUGGESTION_CHECK_NAME = "suggestion-check.json"
PREVIOUS_DIR = "previous"
#: The staged list a person picked, each entry owed one verdict.
EARLIER_SUGGESTIONS = "suggestions"
#: The app's staged list of a benchmark's issues: memory, owed nothing.
KNOWN_ISSUES = "known_issues"
#: Where a suggested change lands; the task's page shows `task_prompt` ones beside the prompt.
#: A task analysis suggests changes to its own task. How the agent works is suggested once for
#: the run by the master summary, from habits several task analyses recorded (2026-10-15).
TASK_SUGGESTION_WHERE = ("grader", "environment")
#: How the run is configured (model, effort, harness, caching); it rests on the usage table, not on habits.
RUN_SETUP = "run_setup"
RUN_SUGGESTION_WHERE = ("agent_setup", "task_prompt", RUN_SETUP)
#: One job has no master, so every kind stays task-scoped there, run_setup as agent_setup has since
#: 0.5.0; the next one-job analysis judges it by task name (prior_suggestions), so none is lost.
SUGGESTION_WHERE = ("task_prompt", *TASK_SUGGESTION_WHERE, "agent_setup", RUN_SETUP)
#: A run suggestion merges habits from this many problems, so one problem's key never becomes run advice.
RUN_SUGGESTION_PROBLEMS = 2
#: The `task` a verdict on an earlier run suggestion is listed under.
WHOLE_RUN = "whole run"
VERDICTS = ("improved", "no_change", "worse", "cant_tell")
MAX_SUGGESTIONS = 3


def tools_phrase(offered: list[str] | None, called: str, recorded_as: str | None, programs: str) -> str:
    """What transcripts show agents could do, as every brief words it: the tools offered (None when not
    recorded), the ones called, what the trace recorded them as when that differs, and the programs run."""
    shown = ", ".join(offered) if offered is not None else "not recorded"
    recorded = f" (recorded as {recorded_as})" if recorded_as else ""
    return f"offered {shown}; called {called or 'none'}{recorded}; programs run: {programs or 'none'}"


class Habit(NamedTuple):
    """A habit the task analyses recorded on one problem, with who recorded it."""

    problem: str
    tasks: tuple[str, ...]
    cause: str
    habit: str
    configurations: tuple[str, ...]


class Fatal(Exception):
    """A usage or environment error: the script prints it and exits 2."""


def cli[M: Callable[..., int]](main: M) -> M:
    """Wrap a script's main so a Fatal becomes one stderr line and exit 2; it keeps main's
    signature, so `main()` with argv defaulted still type-checks."""

    @functools.wraps(main)
    def wrapper(argv: list[str] | None = None) -> int:
        """Run main, turning a Fatal into one stderr line and exit 2."""
        try:
            return main(argv)
        except Fatal as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_FATAL

    return cast(M, wrapper)


def emit(payload: dict[str, Any], as_json: bool, lines: list[str]) -> None:
    """Print a result as JSON for a caller or as plain lines for a person."""
    print(json.dumps(payload, indent=1) if as_json else "\n".join(lines))


def load_config(name: str) -> dict[str, Any]:
    """One registry file from the plugin's config folder."""
    return tomllib.loads((PLUGIN_ROOT / "config" / name).read_text(encoding="utf-8"))


def write_text(path: Path, text: str) -> None:
    """Write a file whole or not at all; each writer has its own temporary file, so group steps
    running at once never replace one another's half-written copy."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".part")
    part = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
        part.chmod(0o644)
        os.replace(part, path)
    except BaseException:
        part.unlink(missing_ok=True)
        raise


def write_json(path: Path, value: Any) -> None:
    """Write a JSON file whole or not at all."""
    write_text(path, json.dumps(value, indent=1) + "\n")


def load_index(out: Path) -> dict[str, Any]:
    """The index ra_fetch wrote into an output folder."""
    path = out / INDEX_NAME
    if not path.is_file():
        raise Fatal(f"no {INDEX_NAME} in {out}: run ra_fetch.py first")
    return json.loads(path.read_text(encoding="utf-8"))


def slug(text: str) -> str:
    """A folder-safe form of a name."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-.") or "unnamed"


def one_line(text: Any) -> str:
    """Platform text made safe to quote in a brief: one line, no backticks or heading marks."""
    return " ".join(re.sub(r"[`#]", "", str(text)).split())


def habit_id(number: int) -> str:
    """The id the master brief's habits table gives its row *number* (from 1), and a suggestion cites."""
    return f"H{number}"


def problem_key(task_id: str, task: dict[str, Any]) -> str:
    """The problem a task poses: the digest of the files it gives the agent, or the task itself when
    none was read (a report before 0.10.0, or a tree the platform did not serve)."""
    return task.get("problem") or task_id


def display_name(name: Any) -> str:
    """A task name as a brief's table cell shows it, and as the master copies it back."""
    return one_line(name).replace("|", "/")


def pass_rule(bar: float | None) -> str:
    """What "passed" means in a report: any reward above 0, or at or above the bar the caller set."""
    return "reward above 0; no pass bar was set" if bar is None else f"reward {bar:g} or more"


def passed(outcome: str, reward: float | None, bar: float | None) -> bool:
    """Whether a scored reward passes: above 0 by default, at or above a bar the caller set."""
    if outcome != "scored" or reward is None:
        return False
    return reward > 0 if bar is None else reward >= bar


DRAFT_PREFIX = "draft-"


def draft(path: Path) -> Path:
    """Where an agent writes a file: Claude Code refuses subagent writes to names like summary.md."""
    return path.with_name(DRAFT_PREFIX + path.name)


def group_files(out: Path, capability: str) -> tuple[Path, Path]:
    """A capability group's analysis and summary files."""
    folder = out / "sections" / capability
    return folder / "analysis.md", folder / "summary.md"


def promote_drafts(out: Path, index: dict[str, Any]) -> None:
    """Move each agent-written draft over the final file it stands for."""
    finals = [out / path for unit in units(index).values() for path in unit_files(index, unit)]
    for capability in sorted({task["capability_key"] for task in index["tasks"].values()}):
        finals += group_files(out, capability)
    for final in [*finals, out / "SUMMARY.md"]:
        if draft(final).is_file():
            os.replace(draft(final), final)


def single_task(index: dict[str, Any]) -> bool:
    """A run of one job: its task analysis is the whole report, with no group or master summary."""
    return index["mode"] == "job" and len(index.get("job_ids") or [None]) <= 1


def task_suggestion_where(index: dict[str, Any]) -> tuple[str, ...]:
    """The kinds a task analysis may suggest: all of them for one job, which has no master summary."""
    return SUGGESTION_WHERE if single_task(index) else TASK_SUGGESTION_WHERE


def _previous_suggestions(out: Path, key: str) -> list[dict[str, Any]]:
    """The staged list *key*, keeping items with an id; empty when nothing was fetched."""
    path = out / PREVIOUS_DIR / RECOMMENDATIONS_NAME
    if not path.is_file():
        return []
    found = json.loads(path.read_text(encoding="utf-8")).get(key, [])
    return [item for item in found if isinstance(item, dict) and isinstance(item.get("id"), str)]


def prior_suggestions(out: Path, key: str = EARLIER_SUGGESTIONS) -> dict[str, list[dict[str, Any]]]:
    """The staged list *key*'s task entries by task name, a shared page's under each of its tasks
    too; a run suggestion goes to the master."""
    found: dict[str, list[dict[str, Any]]] = {}
    for item in _previous_suggestions(out, key):
        if isinstance(item.get("task"), str) and "tasks" not in item:
            names = [item["task"], *(n for n in item.get("page_tasks", []) if isinstance(n, str))]
            for name in dict.fromkeys(names):
                found.setdefault(name, []).append(item)
    return found


def prior_for(prior: dict[str, list[dict[str, Any]]], task: str, configuration: str) -> list[dict[str, Any]]:
    """The earlier suggestions one task x configuration judges: its own, and any that name no configuration."""
    return [item for item in prior.get(task, []) if item.get("configuration") in (None, configuration)]


def prior_for_page(
    prior: dict[str, list[dict[str, Any]]], index: dict[str, Any], unit: dict[str, Any]
) -> list[dict[str, Any]]:
    """The earlier suggestions a page judges: those of each of its tasks, and of the page as a whole."""
    names = [index["tasks"][task_id]["name"] for task_id in unit["task_ids"]]
    found = [
        item
        for name in dict.fromkeys([*names, page_name(index, unit)])
        for item in prior_for(prior, name, unit["configuration"])
    ]
    return list({item["id"]: item for item in found}.values())


def page_name(index: dict[str, Any], unit: dict[str, Any]) -> str:
    """A page's task names joined, as its suggestions name their task."""
    return ", ".join(index["tasks"][task_id]["name"] for task_id in unit["task_ids"])


def prior_run_suggestions(out: Path, key: str = EARLIER_SUGGESTIONS) -> list[dict[str, Any]]:
    """The run entries of the staged list *key* this run can speak to: those on the whole run, which
    name no tasks, and those naming one of its tasks; a benchmark's other issues wait for their tasks."""
    names = {task["name"] for task in load_index(out)["tasks"].values()}
    return [
        item
        for item in _previous_suggestions(out, key)
        if isinstance(item.get("tasks"), list) and (not item["tasks"] or names.intersection(map(str, item["tasks"])))
    ]


def _measured_clause(row: dict[str, Any]) -> str:
    """One measured verdict as a clause; the app's numbers, never recomputed here."""
    label, verdict, tasks = one_line(row.get("label")), row.get("verdict"), one_line(row.get("tasks"))
    if verdict == "too_few":
        return f"{label}: too few shared tasks ({tasks})"
    span = f" ({row['ci_low']:.3f} to {row['ci_high']:.3f})" if row.get("ci_low") is not None else ""
    if verdict in ("improved", "regressed") and row.get("delta") is not None:
        return f"{label} {verdict} by {row['delta']:.3f}{span} over {tasks} tasks"
    numbers = f", difference {row['delta']:.3f}{span}" if row.get("delta") is not None else ""
    gap = f", smallest detectable gap {row['mde']:.3f}" if row.get("mde") is not None else ""
    return f"{label}: no detectable change over {tasks} tasks{numbers}{gap}"


def measured_note(item: dict[str, Any]) -> str:
    """The app's measured verdicts on a staged entry as one sentence, or nothing when it has none."""
    rows = [row for row in item.get("measured") or [] if isinstance(row, dict)]
    several = len({row.get("group_id") for row in rows}) > 1
    clauses = [
        _measured_clause(row) + (f" (run {one_line(row.get('group_id'))[:8]})" if several else "") for row in rows
    ]
    return f" Measured by the app: {'; '.join(clauses)}." if clauses else ""


def measured_comparisons(out: Path) -> str:
    """The verdicts of comparisons launched from the previous report, as one line or nothing."""
    path = out / PREVIOUS_DIR / RECOMMENDATIONS_NAME
    if not path.is_file():
        return ""
    return measured_note(json.loads(path.read_text(encoding="utf-8"))).strip()


def do_not_raise(out: Path, names: Iterable[str] | None = None) -> list[str]:
    """What the app says not to raise again, one clean line each, with why: all of it, or with
    *names* those on one of those tasks or on the whole run."""
    path = out / PREVIOUS_DIR / RECOMMENDATIONS_NAME
    if not path.is_file():
        return []
    found = json.loads(path.read_text(encoding="utf-8")).get("do_not_raise", [])
    wanted = None if names is None else set(names)
    return [
        f"{one_line(item.get('where'))}: {one_line(item.get('change'))} Why not: {one_line(item.get('reason'))}"
        for item in found
        if isinstance(item, dict)
        and (wanted is None or not item.get("tasks") or wanted.intersection(map(str, item["tasks"])))
    ]


def configuration_folder(execution: dict[str, Any]) -> str:
    """A configuration's folder: a readable prefix of its label and a digest of its raw values, so a
    long label fits the file-name limit and two configurations that read alike never share one."""
    effort = (execution.get("configuration") or {}).get("reasoning_effort")
    raw = json.dumps([execution["harness"], execution["model"], effort])
    return f"{slug(configuration(execution))[:48].rstrip('-.')}-{hashlib.sha256(raw.encode()).hexdigest()[:8]}"


def configuration(execution: dict[str, Any]) -> str:
    """The harness, model and reasoning setting an execution ran on, as one line."""
    effort = (execution.get("configuration") or {}).get("reasoning_effort")
    parts = (execution["harness"], execution["model"], *([effort] if effort else []))
    return one_line(" · ".join(str(part) for part in parts))


def page_tasks(tasks: dict[str, Any], executions: list[dict[str, Any]]) -> dict[tuple[str, str], str]:
    """Each task and configuration folder that ran, mapped to the task its page is named after: the
    first by name, then id, of its problem's tasks that ran on that configuration."""
    members: dict[tuple[str, str], list[str]] = {}
    for execution in executions:
        task_id = execution["task_id"]
        # Review (PR 1237), shown not to occur: a problem whose tasks sit in two capability groups
        # would leave one group without a page; none of 16 production task/-llm-judge twin pairs
        # (first 20,500 tasks, 2026-10-27) differs in primary capability.
        key = (problem_key(task_id, tasks[task_id]), configuration_folder(execution))
        members.setdefault(key, [])
        if task_id not in members[key]:
            members[key].append(task_id)
    found: dict[tuple[str, str], str] = {}
    for (_, folder), task_ids in members.items():
        first = min(task_ids, key=lambda t: (tasks[t]["name"], t))
        found.update({(task_id, folder): first for task_id in task_ids})
    return found


def units(index: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Each page that ran, by unit id: one problem's tasks on one configuration, named after its first task;
    executions in task order, then oldest first, with a page `attempt` and their task's `round` and status."""
    created = {g["group_id"]: g["created_at"] for g in index["run_groups"]}
    ordered = sorted(
        index["executions"],
        key=lambda e: (
            created.get(e["run_group_id"], ""),
            e["sample_ordinal"],
            e["attempt_number"],
            e["started_at"] or "",
        ),
    )
    pages = page_tasks(index["tasks"], ordered)
    found: dict[str, dict[str, Any]] = {}
    for execution in ordered:
        folder = configuration_folder(execution)
        page = pages[(execution["task_id"], folder)]
        unit = found.setdefault(
            f"{page}/{folder}",
            {"task_id": page, "configuration": configuration(execution), "slug": folder, "executions": []},
        )
        done = sum(e["task_id"] == execution["task_id"] for e in unit["executions"])
        unit["executions"].append({**execution, "round": done + 1})
    tasks = index["tasks"]
    for unit in found.values():
        unit["task_ids"] = sorted({e["task_id"] for e in unit["executions"]}, key=lambda t: (tasks[t]["name"], t))
        status = {}
        for task_id in unit["task_ids"]:
            wins = [e["round"] for e in unit["executions"] if e["task_id"] == task_id and e["passed"]]
            status[task_id] = (
                "never passed" if not wins else "passed in the first round" if wins[0] == 1 else "passed after a rerun"
            )
        order = sorted(unit["executions"], key=lambda e: (unit["task_ids"].index(e["task_id"]), e["round"]))
        unit["executions"] = [
            {**e, "attempt": number, "task_status": status[e["task_id"]]} for number, e in enumerate(order, start=1)
        ]
    return found


def rounds(index: dict[str, Any], built: dict[str, dict[str, Any]] | None = None) -> dict[str, list[dict[str, Any]]]:
    """Each task's executions across its configurations, each with its `round` and `task_status`;
    pass *built* (from `units`) to reuse its executions instead of projecting them again."""
    by_task: dict[str, list[dict[str, Any]]] = {task_id: [] for task_id in index["tasks"]}
    for unit in (units(index) if built is None else built).values():
        for execution in unit["executions"]:
            by_task[execution["task_id"]].append(execution)
    return by_task


def unit_dir(index: dict[str, Any], unit: dict[str, Any]) -> str:
    """The folder holding one page's attempt files and summary: its first task's, on its configuration."""
    task = index["tasks"][unit["task_id"]]
    return f"sections/{task['capability_key']}/tasks/{task['slug']}/{unit['slug']}"


def summary_path(index: dict[str, Any], unit: dict[str, Any]) -> str:
    """Where a page's summary of its attempts lives under the output folder."""
    return f"{unit_dir(index, unit)}/summary.md"


def attempt_path(index: dict[str, Any], unit: dict[str, Any], execution: dict[str, Any]) -> str:
    """Where one attempt's own analysis lives under the output folder, numbered across its page."""
    return f"{unit_dir(index, unit)}/attempt-{execution['attempt']}.md"


def unit_files(index: dict[str, Any], unit: dict[str, Any]) -> list[str]:
    """A unit's analysis files: one per attempt, then its summary."""
    return [*(attempt_path(index, unit, e) for e in unit["executions"]), summary_path(index, unit)]


MARKER_RE = re.compile(r"<!-- built-from: ([0-9a-f]{16}) -->")


def fingerprint(*parts: str) -> str:
    """A short digest of the inputs a report is written from."""
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()[:16]


def marker(value: str) -> str:
    """The line a report carries to say which inputs it was built from."""
    return f"<!-- built-from: {value} -->"


def built_from(path: Path) -> str | None:
    """The fingerprint a report file carries, or None when the file or its marker is missing."""
    if not path.is_file():
        return None
    found = MARKER_RE.search(path.read_text(encoding="utf-8"))
    return found.group(1) if found else None


def suggestion_rules() -> str:
    """What a suggestion may never carry, stated once; every brief includes it."""
    return (PLUGIN_ROOT / "scripts" / "templates" / "SUGGESTION-RULES.md").read_text(encoding="utf-8").strip()


def render(template: str, values: dict[str, str]) -> str:
    """Fill a brief template's {{name}} slots, `{{suggestion_rules}}` from its one source."""
    text = (PLUGIN_ROOT / "scripts" / "templates" / template).read_text(encoding="utf-8")
    text = text.replace("{{suggestion_rules}}", suggestion_rules())
    for name, value in values.items():
        text = text.replace("{{" + name + "}}", value)
    return text
