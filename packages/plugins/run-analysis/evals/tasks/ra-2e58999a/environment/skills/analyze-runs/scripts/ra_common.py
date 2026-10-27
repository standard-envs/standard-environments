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
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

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
PREVIOUS_DIR = "previous"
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


#: The reward an execution must reach to pass when the caller sets none: full marks, as the
#: leaderboards and the Analyze board count it.
DEFAULT_PASS_BAR = 1.0


def pass_rule(bar: float | None) -> str:
    """What "passed" means in a report: the bar, or any reward above 0 in a folder built before 0.10.0."""
    return "reward above 0; no pass bar was set" if bar is None else f"reward {bar:g} or more"


def passed(outcome: str, reward: float | None, bar: float | None) -> bool:
    """Whether a scored reward passes: at or above the bar, or above 0 in a folder built without one."""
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


def _previous_suggestions(out: Path) -> list[dict[str, Any]]:
    """The previous analysis's suggestions with an id; empty when none was fetched."""
    path = out / PREVIOUS_DIR / RECOMMENDATIONS_NAME
    if not path.is_file():
        return []
    found = json.loads(path.read_text(encoding="utf-8")).get("suggestions", [])
    return [item for item in found if isinstance(item, dict) and isinstance(item.get("id"), str)]


def prior_suggestions(out: Path) -> dict[str, list[dict[str, Any]]]:
    """The previous analysis's task suggestions by task name; a run suggestion goes to the master."""
    found: dict[str, list[dict[str, Any]]] = {}
    for item in _previous_suggestions(out):
        if isinstance(item.get("task"), str) and "tasks" not in item:
            found.setdefault(item["task"], []).append(item)
    return found


def prior_for(prior: dict[str, list[dict[str, Any]]], task: str, configuration: str) -> list[dict[str, Any]]:
    """The earlier suggestions one task x configuration judges: its own, and any that name no configuration."""
    return [item for item in prior.get(task, []) if item.get("configuration") in (None, configuration)]


def prior_run_suggestions(out: Path) -> list[dict[str, Any]]:
    """The previous analysis's run suggestions, the ones that name their `tasks`."""
    return [item for item in _previous_suggestions(out) if isinstance(item.get("tasks"), list)]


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


def units(index: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Each task x configuration that ran, by unit id: its task, configuration, folder name and
    executions oldest first, each with its `round` and that configuration's `task_status`."""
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
    found: dict[str, dict[str, Any]] = {}
    for execution in ordered:
        label = configuration(execution)
        folder = configuration_folder(execution)
        unit = found.setdefault(
            f"{execution['task_id']}/{folder}",
            {"task_id": execution["task_id"], "configuration": label, "slug": folder, "executions": []},
        )
        unit["executions"].append({**execution, "round": len(unit["executions"]) + 1})
    for unit in found.values():
        wins = [e["round"] for e in unit["executions"] if e["passed"]]
        status = "never passed" if not wins else "passed in the first round" if wins[0] == 1 else "passed after a rerun"
        unit["executions"] = [{**e, "task_status": status} for e in unit["executions"]]
    return found


def rounds(index: dict[str, Any], built: dict[str, dict[str, Any]] | None = None) -> dict[str, list[dict[str, Any]]]:
    """Each task's executions across its configurations, each with its `round` and `task_status`;
    pass *built* (from `units`) to reuse its executions instead of projecting them again."""
    by_task: dict[str, list[dict[str, Any]]] = {task_id: [] for task_id in index["tasks"]}
    for unit in (units(index) if built is None else built).values():
        by_task[unit["task_id"]] += unit["executions"]
    return by_task


def unit_dir(index: dict[str, Any], unit: dict[str, Any]) -> str:
    """The folder holding one task x configuration's attempt files and summary."""
    task = index["tasks"][unit["task_id"]]
    return f"sections/{task['capability_key']}/tasks/{task['slug']}/{unit['slug']}"


def summary_path(index: dict[str, Any], unit: dict[str, Any]) -> str:
    """Where a task x configuration's summary of its attempts lives under the output folder."""
    return f"{unit_dir(index, unit)}/summary.md"


def attempt_path(index: dict[str, Any], unit: dict[str, Any], execution: dict[str, Any]) -> str:
    """Where one attempt's own analysis lives under the output folder."""
    return f"{unit_dir(index, unit)}/attempt-{execution['round']}.md"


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
