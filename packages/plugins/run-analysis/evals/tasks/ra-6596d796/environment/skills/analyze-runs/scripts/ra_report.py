#!/usr/bin/env python3
"""Compute every number in the reports, write the capability-group and master briefs, and the CSV.
Steps: groups, master, check, finish; a report is reused only while its inputs' fingerprint matches."""

from __future__ import annotations

import argparse
import csv
import functools
import io
import json
import os
import re
import statistics
import sys
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import ra_check
import ra_common
import ra_metrics
from ra_common import EXIT_FINDINGS, EXIT_OK, cli, emit

STATUSES = ("passed in the first round", "passed after a rerun", "never passed", "never ran")
NOT_ANALYZED = "(not analyzed)"
# Review (PR 1375), kept: no older heading to read. An app job writes and checks its report in one fresh
# folder under one skill, and `--previous` reads only recommendations.json, so no SUMMARY.md crosses versions.
HELD_BACK = "## Suggestions held back"
CSV_COLUMNS = (
    "benchmark_id",
    "capability_key",
    "capability_label",
    "task_id",
    "task_name",
    "harness",
    "model",
    "configuration",
    "round",
    "run_group_id",
    "attempt_number",
    "job_id",
    "trial_id",
    "started_at",
    "outcome",
    "reward",
    "passed",
    "pass_rule",
    "task_status",
    "platform_signal",
    "error_type",
    "failure_mode",
    "strengths",
    "weaknesses",
    "what_changed",
    "improvement",
    "analysis_path",
    "attempt_path",
    "observations",
)
#: The usage table: (heading, metric or (part, whole) for a share, how a target's values combine, unit).
#: A new column is one row here; the values come from ra_metrics, the reader metrics.json uses.
USAGE_COLUMNS = (
    ("Agent minutes, median", "agent_execution_seconds", "median", "minutes"),
    ("Agent minutes, total", "agent_execution_seconds", "sum", "minutes"),
    ("Wall minutes, median", "wall_seconds", "median", "minutes"),
    ("Input tokens, mean", "input_tokens", "mean", "tokens"),
    ("Cached input tokens, mean", "cached_tokens", "mean", "tokens"),
    ("Cached share of input", ("cached_tokens", "input_tokens"), "share", "share"),
    ("Output tokens, mean", "output_tokens", "mean", "tokens"),
    ("Thinking tokens, mean", "reasoning_tokens", "mean", "tokens"),
    ("Cost per execution, mean", "cost_usd", "mean", "usd"),
    ("Cost, total", "cost_usd", "sum", "usd"),
)
UNKNOWN = "unknown"
COMBINE: dict[str, Callable[[list[float]], float]] = {"mean": statistics.mean, "median": statistics.median, "sum": sum}


def usage_text(value: float, unit: str) -> str:
    """One usage value as the table prints it."""
    if unit == "minutes":
        return f"{value / 60:.1f}"
    if unit == "usd":
        return f"${value:.2f}"
    if unit == "share":
        return f"{value:.0%}"
    return f"{value / 1e6:.1f}M" if value >= 1e6 else f"{value / 1e3:.0f}k" if value >= 1e3 else f"{value:.0f}"


def usage_cell(measured: list[dict[str, Any]], key: str | tuple[str, str], combine: str, unit: str) -> str:
    """One target's value for a column: unknown when no execution recorded it, and "n of m" when only
    some did; a value an execution only partly recorded marks the cell partial."""
    keys = key if isinstance(key, tuple) else (key,)
    found = [m for m in measured if all((m.get(k) or {}).get("value") is not None for k in keys)]
    if not found:
        return UNKNOWN
    values = [[m[k]["value"] for k in keys] for m in found]
    if combine == "share":
        whole = sum(v[1] for v in values)
        if not whole:
            return UNKNOWN
        value = sum(v[0] for v in values) / whole
    else:
        value = COMBINE[combine]([v[0] for v in values])
    text = usage_text(value, unit)
    if any((m[k].get("covered") or 0) < (m[k].get("eligible") or 0) for m in found for k in keys):
        text += " partial"
    return text if len(found) == len(measured) else f"{text} ({len(found)} of {len(measured)})"


class Run:
    """An output folder read once: the index, each page's attempts (one problem on one configuration),
    and the judgments of its valid analyses."""

    def __init__(self, out: Path) -> None:
        """Read *out*'s index and every valid analysis once."""
        self.out = out.resolve()
        self.index = ra_common.load_index(out)
        self.units = ra_common.units(self.index)
        self.by_task = ra_common.rounds(self.index, self.units)
        self.results = ra_check.check_all(out, self.index)
        self.judged: dict[str, dict[str, Any]] = {}
        self.measured: dict[str, dict[str, Any]] = {}
        self.blocks: dict[str, dict[str, Any]] = {}
        for unit_id, (state, _) in self.results.items():
            if state != "valid":
                continue
            unit = self.units[unit_id]
            block = ra_check.parse_block((out / self.summary_path(unit_id)).read_text(encoding="utf-8"))
            self.blocks[unit_id] = block
            for e in unit["executions"]:
                text = (out / ra_common.attempt_path(self.index, unit, e)).read_text(encoding="utf-8")
                self.judged[e["execution_id"]] = {
                    **ra_check.parse_block(text),
                    "what_changed": block["what_changed"],
                    "improvement": block["improvement"],
                }

    def summary_path(self, unit_id: str) -> str:
        """Where a page's summary lives under the output folder."""
        return ra_common.summary_path(self.index, self.units[unit_id])

    def units_of(self, task_ids: list[str]) -> list[str]:
        """The unit ids of the pages a set of tasks names first, by task name and then configuration; a
        page sits with its first task."""
        wanted = set(task_ids)
        found = [u for u, unit in self.units.items() if unit["task_id"] in wanted]
        return sorted(found, key=lambda u: (self.index["tasks"][self.units[u]["task_id"]]["name"], u))

    def valid(self, unit_id: str) -> bool:
        """Whether a unit's summary and every attempt file passed the check."""
        return self.results.get(unit_id, ("",))[0] == "valid"

    def capabilities(self) -> dict[str, list[str]]:
        """Capability keys mapped to their task ids, largest group first."""
        groups: dict[str, list[str]] = {}
        for task_id, task in self.index["tasks"].items():
            groups.setdefault(task["capability_key"], []).append(task_id)
        return dict(sorted(groups.items(), key=lambda item: (-len(item[1]), item[0])))

    def label(self, capability: str) -> str:
        """A capability group's display name."""
        label = next(t["capability_label"] for t in self.index["tasks"].values() if t["capability_key"] == capability)
        return ra_common.one_line(label)

    def error_type(self, execution: dict[str, Any]) -> str:
        """The analyst's error type for an execution, empty when it passed."""
        if execution["passed"]:
            return ""
        return (self.judged.get(execution["execution_id"]) or {}).get("error_type") or NOT_ANALYZED

    def stats(self, task_ids: list[str]) -> dict[str, Any]:
        """Counts for a set of tasks: tasks by status, executions by outcome, passes by round, error types."""
        statuses = dict.fromkeys(STATUSES, 0)
        rounds: dict[int, list[int]] = {}
        errors: dict[str, int] = {}
        executions = [e for task_id in task_ids for e in self.by_task[task_id]]
        for task_id in task_ids:
            # A task run on several models counts once, at the best status any of them reached.
            per_target = [e["task_status"] for e in self.by_task[task_id]]
            statuses[min(per_target, key=STATUSES.index) if per_target else "never ran"] += 1
        for execution in executions:
            tally = rounds.setdefault(execution["round"], [0, 0])
            tally[0] += 1
            tally[1] += execution["passed"]
            if not execution["passed"]:
                errors[self.error_type(execution)] = errors.get(self.error_type(execution), 0) + 1
        rewards = [e["reward"] for e in executions if e["outcome"] == "scored" and e["reward"] is not None]
        return {
            "tasks": len(task_ids),
            "statuses": statuses,
            "executions": len(executions),
            "scored": sum(e["outcome"] == "scored" for e in executions),
            "failed": sum(e["outcome"] == "failed" for e in executions),
            "ungraded": sum(e["outcome"] == "ungraded" for e in executions),
            "passed": sum(e["passed"] for e in executions),
            "mean_scored_reward": round(sum(rewards) / len(rewards), 4) if rewards else None,
            "rounds": {number: {"executions": ran, "passed": won} for number, (ran, won) in sorted(rounds.items())},
            "error_types": dict(sorted(errors.items(), key=lambda item: (-item[1], item[0]))),
        }

    def observed(self, execution: dict[str, Any]) -> dict[str, Any]:
        """One execution's record from the extractor that writes metrics.json, read once and only when
        a table needs it, so a one-group step reads only that group's files."""
        found = self.measured.get(execution["execution_id"])
        if found is None:
            found = self.measured[execution["execution_id"]] = ra_metrics.execution(self.out, execution)
        return found

    def measure(self, execution: dict[str, Any]) -> dict[str, Any]:
        """One execution's usage measures."""
        return self.observed(execution)["metrics"]

    def agent_tools(self) -> str:
        """What each configuration's agents could do, from their transcripts: the tools the harness
        offered, the ones they called and the programs they ran, most used first."""
        by_configuration: dict[str, list[dict[str, Any]]] = {}
        for unit in self.units.values():
            by_configuration.setdefault(unit["configuration"], []).extend(unit["executions"])
        lines = []
        for configuration, executions in sorted(by_configuration.items()):
            read = [o for o in map(self.observed, executions) if o["trace_status"] == "available"]
            label = ra_common.display_name(configuration)
            if not read:
                lines.append(f"- {label}: no transcript was read")
                continue
            totals = {
                key: sum((Counter(o[key]) for o in read), Counter()) for key in ("tools", "inner_tools", "commands")
            }
            names = {
                key: ", ".join(name for name, _ in sorted(count.items(), key=lambda item: (-item[1], item[0])))
                for key, count in totals.items()
            }
            lists = [o.get("tools_offered") for o in read]
            offered = sorted({n for listed in lists for n in listed or []}) if None not in lists else None
            recorded = None if totals["tools"] == totals["inner_tools"] else names["tools"]
            lines.append(
                f"- {label}: " + ra_common.tools_phrase(offered, names["inner_tools"], recorded, names["commands"])
            )
        return "\n".join(lines) or "(no execution ran)"

    def target(self, execution: dict[str, Any]) -> str:
        """The harness, model and reasoning effort an execution ran on, as one table cell."""
        return ra_common.configuration(execution).replace("|", "/")

    def usage_markdown(self, task_ids: list[str]) -> str:
        """Cost, tokens and time for a set of tasks: one row per target, from the platform's values."""
        targets: dict[str, list[dict[str, Any]]] = {}
        for task_id in task_ids:
            for execution in self.by_task[task_id]:
                targets.setdefault(self.target(execution), []).append(execution)
        if not targets:
            return "(no execution ran)"
        headings = ["Target", "Executions", "Mean reward", *(c[0] for c in USAGE_COLUMNS)]
        lines = ["| " + " | ".join(headings) + " |", "|" + "---|" * len(headings)]
        for name, executions in sorted(targets.items()):
            rewards = [e["reward"] for e in executions if e["outcome"] == "scored" and e["reward"] is not None]
            measured = [self.measure(e) for e in executions]
            cells = [usage_cell(measured, key, combine, unit) for _, key, combine, unit in USAGE_COLUMNS]
            reward = round(statistics.mean(rewards), 4) if rewards else UNKNOWN
            lines.append(f"| {name} | {len(executions)} | {reward} | " + " | ".join(cells) + " |")
        return "\n".join(lines)

    def stats_markdown(self, task_ids: list[str]) -> str:
        """The statistics of a set of tasks as markdown tables."""
        s = self.stats(task_ids)
        rule = ra_common.pass_rule(self.index.get("pass_bar"))
        lines = ["| Measure | Count |", "|---|---|", f"| Passed means | {rule} |", f"| Tasks | {s['tasks']} |"]
        lines += [f"| Tasks: {status} | {count} |" for status, count in s["statuses"].items()]
        lines += [
            f"| Executions that ran | {s['executions']} |",
            f"| Executions scored | {s['scored']} |",
            f"| Executions failed | {s['failed']} |",
            f"| Executions ungraded | {s['ungraded']} |",
            f"| Executions passed | {s['passed']} |",
            f"| Mean reward of scored executions | {s['mean_scored_reward']} |",
            "",
            "| Round | Executions | Passed |",
            "|---|---|---|",
        ]
        lines += [f"| {number} | {tally['executions']} | {tally['passed']} |" for number, tally in s["rounds"].items()]
        lines += ["", "| Error type | Executions |", "|---|---|"]
        lines += [f"| {name} | {count} |" for name, count in s["error_types"].items()] or ["| (none) | 0 |"]
        lines += ["", "Cost, tokens and time:", "", self.usage_markdown(task_ids)]
        return "\n".join(lines)

    def task_table(self, task_ids: list[str]) -> str:
        """One line per page: each task's status, each attempt's result and error type, and its summary;
        a task that never ran is one line with no configuration."""
        lines = [
            "| Task | Configuration | Status | Attempts (reward, error type, agent minutes and cost) | Summary |",
            "|---|---|---|---|---|",
        ]
        ran = {t for unit in self.units.values() for t in unit["task_ids"]}
        for task_id in sorted(set(task_ids) - ran, key=lambda t: self.index["tasks"][t]["name"]):
            name = ra_common.display_name(self.index["tasks"][task_id]["name"])
            lines.append(f"| {name} | - | never ran | - | (never ran) |")
        for unit_id in self.units_of(task_ids):
            unit = self.units[unit_id]
            executions = unit["executions"]
            several = len(unit["task_ids"]) > 1
            short = {t: ra_common.display_name(self.index["tasks"][t]["name"]) for t in unit["task_ids"]}
            per_round = "; ".join(
                f"{e['attempt']}"
                + (f" ({short[e['task_id']]})" if several else "")
                + f": {e['outcome']} {e['reward']}"
                + (f" {self.error_type(e)}" if not e["passed"] else " passed")
                + f" ({self.execution_usage(e)})"
                for e in executions
            )
            state = self.results.get(unit_id, ("never ran", []))[0]
            path = self.summary_path(unit_id) if state == "valid" else f"({state})"
            name = ra_common.display_name(ra_common.page_name(self.index, unit))
            first = {e["task_id"]: e["task_status"] for e in reversed(executions)}
            status = (
                "; ".join(f"{short[t]}: {first[t]}" for t in unit["task_ids"])
                if several
                else executions[0]["task_status"]
            )
            label = ra_common.display_name(unit["configuration"])
            lines.append(f"| {name} | {label} | {status} | {per_round} | {path} |")
        return "\n".join(lines)

    def execution_usage(self, execution: dict[str, Any]) -> str:
        """One execution's agent minutes and cost, for the task table."""
        measured = [self.measure(execution)]
        minutes = usage_cell(measured, "agent_execution_seconds", "sum", "minutes")
        return f"{minutes} agent min, {usage_cell(measured, 'cost_usd', 'sum', 'usd')}"

    def unanalyzed(self) -> str:
        """One line per page that ran without a valid analysis, with its state and the check's first
        reason; a partial report names them as failures of the analysis."""
        lines = [
            f"- `{self.summary_path(unit_id)}`: {state}" + (f" ({ra_common.one_line(messages[0])})" if messages else "")
            for unit_id, (state, messages) in self.results.items()
            if state != "valid"
        ]
        return "\n".join(lines) or "(none)"

    def valid_analyses(self, task_ids: list[str]) -> list[str]:
        """The summaries of the valid pages among a set of tasks."""
        return sorted(self.summary_path(u) for u in self.units_of(task_ids) if self.valid(u))

    def group_fingerprint(self, capability: str) -> str:
        """What a capability group's reports are built from: its numbers and every file of its valid analyses."""
        task_ids = self.capabilities()[capability]
        paths = [
            path
            for u in self.units_of(task_ids)
            if self.valid(u)
            for path in ra_common.unit_files(self.index, self.units[u])
        ]
        texts = [(self.out / path).read_text(encoding="utf-8") for path in paths]
        return ra_common.fingerprint(self.stats_markdown(task_ids), self.task_table(task_ids), *texts)

    def group_files(self, capability: str) -> tuple[Path, Path]:
        """A capability group's analysis and summary files."""
        return ra_common.group_files(self.out, capability)

    def group_reusable(self, capability: str) -> bool:
        """Whether both of a capability group's reports were built from what is on disk now."""
        expected = self.group_fingerprint(capability)
        return all(ra_common.built_from(path) == expected for path in self.group_files(capability))

    def reported(self) -> list[str]:
        """Capability groups with at least one task that ran, which are the ones that get reports."""
        return [c for c, task_ids in self.capabilities().items() if any(self.by_task[t] for t in task_ids)]

    def capability_table(self) -> str:
        """One line per capability group for the master summary."""
        lines = [
            "| Capability group | Tasks | First round | After a rerun | Never passed | Never ran"
            " | Executions | Passed |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for capability, task_ids in self.capabilities().items():
            s = self.stats(task_ids)
            counts = " | ".join(str(s["statuses"][status]) for status in STATUSES)
            lines.append(f"| {self.label(capability)} | {s['tasks']} | {counts} | {s['executions']} | {s['passed']} |")
        return "\n".join(lines)

    def download_line(self) -> str:
        """How much was downloaded and what was left on the platform."""
        files = [e["files"] for e in self.index["executions"]]
        omitted = sum(len(f["omitted"]) for f in files)
        unreadable = sum(1 for f in files if f.get("unreadable"))
        line = (
            f"{sum(f['count'] for f in files)} files, {sum(f['bytes'] for f in files) / 1e6:.1f} MB downloaded;"
            f" {omitted} files left on the platform (archives and files it does not serve)."
        )
        if unrecorded := sum(f.get("unrecorded", 0) for f in files):
            line += (
                f" {unrecorded} more the platform keeps but does not record (the workspace, configs,"
                " container state) were not staged."
            )
        if unreadable:
            line += (
                f" {unreadable} executions' files were not readable with this key (another contributor's runs);"
                " they are counted but not analyzed."
            )
        return line

    def scope(self) -> str:
        """What was analyzed: the run groups, or the round and the revision of its membership."""
        found = self.index.get("round")
        if found:
            scope = (
                f"round {found['round_id'][:8]} (round {found['round_number']} of its configuration,"
                f" revision {found['revision']})"
            )
            # Members this key cannot read are not in the numbers; the scope says so.
            hidden = len(self.index.get("members_unreadable") or [])
            if hidden:
                scope += f"; {hidden} members are other contributors' runs this key cannot read, left out"
            return scope
        if self.index["mode"] == "job":
            scope = "jobs " + ", ".join(job_id[:8] for job_id in self.index.get("job_ids") or [])
            # Jobs ra_fetch left out are not in the numbers either; the scope names them.
            for field, why in (("jobs_not_run", "never ran a trial"), ("jobs_without_task", "draft runs")):
                left = [job_id[:8] for job_id in self.index.get(field) or []]
                if left:
                    scope += f"; {', '.join(left)} left out ({why})"
            return scope
        return "run groups " + ", ".join(g["group_id"][:8] for g in self.index["run_groups"])

    def problems(self) -> dict[str, list[str]]:
        """The problems among the tasks that ran, P1, P2... in task-name order, each with its task ids:
        tasks that give the agent the same files, graded differently, are one problem."""
        ran = sorted(
            {t for u in self.units.values() for t in u["task_ids"]}, key=lambda t: (self.index["tasks"][t]["name"], t)
        )
        found: dict[str, list[str]] = {}
        for task_id in ran:
            found.setdefault(ra_common.problem_key(task_id, self.index["tasks"][task_id]), []).append(task_id)
        return {f"P{number}": task_ids for number, task_ids in enumerate(found.values(), start=1)}

    def problems_line(self) -> str:
        """The master brief's Run facts line naming each problem's tasks."""
        name = {t: ra_common.display_name(self.index["tasks"][t]["name"]) for t in self.index["tasks"]}
        problems = self.problems()
        named = [f"{label}: " + ", ".join(name[t] for t in task_ids) for label, task_ids in problems.items()]
        line = "tasks that give the agent the same files are one problem. " + "; ".join(named) + "."
        # A task whose files were not read cannot be matched with its variants, so it is named.
        unread = [
            name[t] for task_ids in problems.values() for t in task_ids if not self.index["tasks"][t].get("problem")
        ]
        return line + (f" Counted alone because their files were not read: {', '.join(unread)}." if unread else "")

    def habits(self) -> list[ra_common.Habit]:
        """Each habit a valid page's summary recorded for a miss whose cause carries one, once per
        problem, with the tasks and configurations of the pages that recorded it, by problem."""
        causes = ra_common.load_config("miss-causes.toml")
        problems = self.problems()
        label = {task_id: problem for problem, task_ids in problems.items() for task_id in task_ids}
        found: dict[tuple[str, str, str], tuple[set[str], set[str]]] = {}
        for unit_id, block in self.blocks.items():
            unit = self.units[unit_id]
            for miss in block["misses"]:
                # The cause is checked first, so a habit-free cause never reaches miss["habit"].
                if causes[miss["cause"]]["habit"] and miss.get("habit", "").strip():
                    key = (label[unit["task_id"]], miss["cause"], miss["habit"].strip())
                    names, configurations = found.setdefault(key, (set(), set()))
                    names.update(self.index["tasks"][t]["name"] for t in unit["task_ids"])
                    configurations.add(unit["configuration"])
        rank = {problem: number for number, problem in enumerate(problems)}
        rows = [
            ra_common.Habit(problem, tuple(sorted(names)), cause, habit, tuple(sorted(configurations)))
            for (problem, cause, habit), (names, configurations) in found.items()
        ]
        return sorted(rows, key=lambda row: (rank[row.problem], row.cause, row.habit))

    def habits_table(self) -> str:
        """The recorded habits as the master brief lists them."""
        rows = [
            f"| {ra_common.habit_id(number)} | {row.problem} | "
            + " | ".join(
                ra_common.display_name(cell)
                for cell in (", ".join(row.tasks), "; ".join(row.configurations), row.cause, row.habit)
            )
            + " |"
            for number, row in enumerate(self.habits(), start=1)
        ]
        if not rows:
            return "(none: no task analysis recorded a habit)"
        header = "| Id | Problem | Tasks | Configurations | Cause | Habit |"
        return "\n".join([header, "|---|---|---|---|---|---|", *rows])

    def run_prior(self) -> str:
        """The previous analysis's run suggestions, each to be judged once by the master summary."""
        clean = ra_common.one_line
        lines = [
            f"- `{clean(item['id'])}` ({clean(item.get('where'))}; tasks"
            f" {clean(', '.join(map(str, item['tasks'])) or ra_common.WHOLE_RUN)}): "
            f"{clean(item.get('change', ''))} Expected: {clean(item.get('expect', ''))}"
            f"{ra_common.measured_note(item)}"
            for item in ra_common.prior_run_suggestions(self.out)
        ]
        lines += filter(None, [ra_common.measured_comparisons(self.out)])
        return "\n".join(lines) or "(none: no previous analysis was given, or it made no run suggestions)"

    def run_known(self) -> str:
        """The benchmark's known run issues, for the master brief; none is owed a verdict."""
        clean = ra_common.one_line
        lines = [
            f"- `{clean(item['id'])}` ({clean(item.get('state'))}, {clean(item.get('where'))}; tasks"
            f" {clean(', '.join(map(str, item['tasks'])) or ra_common.WHOLE_RUN)}): {clean(item.get('change', ''))}"
            f"{ra_common.measured_note(item)}"
            for item in ra_common.prior_run_suggestions(self.out, ra_common.KNOWN_ISSUES)
        ]
        return "\n".join(lines) or "(none)"

    def run_settled(self) -> str:
        """What the app says not to raise again, for the master brief."""
        return "\n".join(f"- {line}" for line in ra_common.do_not_raise(self.out)) or "(none)"

    def run_block_problems(self) -> list[str]:
        """Problems with the master summary's json block; empty for one job, which has no master."""
        if ra_common.single_task(self.index):
            return []
        path = self.out / "SUMMARY.md"
        if not path.is_file():
            return ["no SUMMARY.md yet"]
        prior = ra_common.prior_run_suggestions(self.out)
        known = ra_common.prior_run_suggestions(self.out, ra_common.KNOWN_ISSUES)
        return ra_check.check_run_block(path.read_text(encoding="utf-8"), self.habits(), prior, known)

    def held_back(self) -> dict[int, list[str]]:
        """The run suggestions an app run publishes without, by number, each with the check's reasons;
        empty while the block has a problem of its own, since nothing of it is published then."""
        if ra_common.single_task(self.index) or not self.master_current():
            return {}
        own, refused = ra_check.split_problems(self.run_block_problems())
        return {} if own else refused

    def checked_suggestions(self) -> list[dict[str, Any]]:
        """Every suggestion the report would publish, the task analyses' and the master's."""
        return self.task_recommendations()["suggestions"] + self.run_recommendations(partial=True)[0]

    @functools.cached_property
    def metrics(self) -> dict[str, Any]:
        """metrics.json's content, read from the run's files once for this Run."""
        return ra_metrics.report(self.out, self.index, self.judged)

    @functools.cached_property
    def criteria(self) -> list[str]:
        """Each distinct grading criterion the staged runs recorded, in its own words, read
        from the grader's files because the metrics keep only the scored ones."""
        # Review (PR 1375), kept: every detail file in a verifier/ counts, whichever the app shows first.
        # The 38 production trials with two formats hold the grader's own words in both
        # (`reward-details.json`, `grading_details.json`), so neither misleads a hold.
        folders = (self.out / (e["files"].get("dir") or "raw/missing") for e in self.index["executions"])
        paths = (path for folder in folders for path in sorted(folder.rglob("*.json")))
        details = (p for p in paths if p.parent.name == "verifier" and p.name in ra_metrics.CRITERION_FILES)
        rows = (ra_metrics.CRITERION_FILES[path.name](ra_metrics.read(path, self.out)[0]) for path in details)
        return list(dict.fromkeys(text for row in rows for text in row))

    def check_fingerprint(self) -> str:
        """What the suggestion check reads: a changed suggestion, criterion or rule needs a new read."""
        rows = [[s[k] for k in ("id", "where", "change", "expect")] for s in self.checked_suggestions()]
        rules = ra_common.load_config("suggestion-rules.toml")["rule"]
        return ra_common.fingerprint(json.dumps(rows), json.dumps(rules, sort_keys=True), *self.criteria)

    def agent_json(self, name: str) -> Any:
        """A file an agent wrote as JSON, or None when it is missing or holds none."""
        try:
            return json.loads((self.out / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def check_answers(self) -> Any:
        """The check's answer file as written, or None when it never ran or left no JSON."""
        return self.agent_json(ra_common.SUGGESTION_CHECK_NAME)

    def check_refusals(self) -> dict[str, str]:
        """Why the check holds each suggestion back, by id: what its answer proves breaks a rule.
        The app's final check copies only the report's files, so it keeps the run's own holds."""
        rules = {row["id"]: row["reason"] for row in ra_common.load_config("suggestion-rules.toml")["rule"]}
        rows, answers = self.checked_suggestions(), self.check_answers()
        if answers is not None:
            return ra_check.check_refusals(answers, rows, rules)
        return ra_check.kept_refusals(self.agent_json(ra_common.RECOMMENDATIONS_NAME), rows, rules)

    def run_recommendations(
        self, partial: bool = False
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, str]]]:
        """The master summary's run suggestions, its verdicts on the earlier ones and, with *partial*
        (an app run), the refused suggestions it held back instead of publishing nothing."""
        held = self.held_back() if partial else {}
        if ra_common.single_task(self.index) or not (self.master_reusable() or held):
            return [], [], []
        block = ra_check.parse_block((self.out / "SUMMARY.md").read_text(encoding="utf-8"))
        whole: dict[str, Any] = {"task_id": None, "task_version": None, "draft_revisions": []}
        rows = {ra_common.habit_id(number): row for number, row in enumerate(self.habits(), start=1)}
        suggestions = []
        for number, s in enumerate(block.get("suggestions", []), start=1):
            if number in held:
                continue
            # A run_setup change rests on the usage table, not on habits, so it names no tasks.
            merged = [rows[habit] for habit in s.get("habits", [])] if s["where"] != ra_common.RUN_SETUP else []
            tasks = list(dict.fromkeys(name for row in merged for name in row.tasks))
            suggestions.append(
                {
                    "id": f"run:{number}",
                    **whole,
                    "task": ", ".join(tasks) or ra_common.WHOLE_RUN,
                    "tasks": tasks,
                    "habits": list(dict.fromkeys(row.habit for row in merged)),
                    **{k: s[k] for k in ("where", "change", "expect")},
                }
            )
        verdicts = [
            {"id": v["id"], **whole, "task": ra_common.WHOLE_RUN, "verdict": v["verdict"], "evidence": v["evidence"]}
            for v in block.get("verdicts", [])
        ]
        return suggestions, verdicts, [{"id": f"run:{n}", "reason": "; ".join(r)} for n, r in sorted(held.items())]

    def recommendations(self, partial: bool = False) -> dict[str, Any]:
        """recommendations.json: the task suggestions, the master summary's run suggestions, and the
        verdicts on the earlier ones; `held_back` lists what the suggestion check refused and, in an
        app run, the run suggestions the habit check refused."""
        found = self.task_recommendations()
        suggestions, verdicts, held = self.run_recommendations(partial)
        # Review (PR 1375), kept: a held run suggestion's words stay in SUMMARY.md, in its block and in
        # the master's prose under "Where and how to improve", which no script can clean. The hold is
        # what stops the advice: only this file's rows become issues and reach a prompt.
        refused = self.check_refusals()
        kept = [s for s in found["suggestions"] + suggestions if s["id"] not in refused]
        merged = {**found, "suggestions": kept, "verdicts": found["verdicts"] + verdicts}
        rows = {s["id"]: s for s in self.checked_suggestions()}
        held = held + [{"id": k, "reason": why, "words": ra_check.held_words(rows[k])} for k, why in refused.items()]
        return {**merged, "held_back": held} if held else merged

    def task_recommendations(self) -> dict[str, Any]:
        """Each valid page's suggestions, and its verdicts on the earlier ones."""
        source = self.out / ra_common.PREVIOUS_DIR / "source.json"
        previous = json.loads(source.read_text(encoding="utf-8")) if source.is_file() else {}
        suggestions: list[dict[str, Any]] = []
        verdicts: list[dict[str, Any]] = []
        for unit_id in self.units_of(list(self.index["tasks"])):
            if unit_id not in self.blocks:
                continue
            unit, block = self.units[unit_id], self.blocks[unit_id]
            task_id = unit["task_id"]
            task = self.index["tasks"][task_id]
            where = {
                "task_id": task_id,
                "task": ra_common.page_name(self.index, unit),
                "configuration": unit["configuration"],
                "task_version": task.get("version"),
                "draft_revisions": sorted(
                    {r for t in unit["task_ids"] for r in self.index["tasks"][t].get("draft_revisions", [])}
                ),
            }
            if len(unit["task_ids"]) > 1:  # a later page holding one of them still finds the advice
                where["page_tasks"] = [self.index["tasks"][t]["name"] for t in unit["task_ids"]]
            # Two versions of one task, or two configurations, each number from 1; the version and the
            # configuration keep their ids apart.
            ref = f"v{task['version']}" if task.get("version") is not None else task_id[:8]
            suggestions += [
                {
                    "id": f"{task['name']}@{ref}/{unit['slug']}:{number}",
                    **where,
                    **{k: s[k] for k in ("where", "change", "expect")},
                }
                for number, s in enumerate(block.get("suggestions", []), start=1)
            ]
            verdicts += [
                {"id": v["id"], **where, "verdict": v["verdict"], "evidence": v["evidence"]}
                for v in block.get("verdicts", [])
            ]
        return {
            "schema": 1,
            "previous_analysis_id": previous.get("analysis_id"),
            "suggestions": suggestions,
            "verdicts": verdicts,
        }

    def findings(self) -> dict[str, Any]:
        """findings.json: each valid page's misses, one row per miss, for the app to keep as rows."""
        misses = [
            {
                "task_id": self.units[unit_id]["task_id"],
                "task": ra_common.page_name(self.index, self.units[unit_id]),
                "configuration": self.units[unit_id]["configuration"],
                "cause": miss["cause"],
                "habit": miss.get("habit", "").strip() or None,
            }
            for unit_id in self.units_of(list(self.index["tasks"]))
            if unit_id in self.blocks
            for miss in self.blocks[unit_id]["misses"]
        ]
        return {"schema": 1, "misses": misses}

    def verdict_table(self) -> str:
        """The task analyses' verdicts on the previous suggestions, counted and listed, for the summaries;
        the master's own verdicts are left out, since the master brief is built from this table."""
        verdicts = self.task_recommendations()["verdicts"]
        if not verdicts:
            return "(none: no task analysis gave a verdict)"
        counts = ", ".join(
            f"{name.replace('_', ' ')} {sum(v['verdict'] == name for v in verdicts)}" for name in ra_common.VERDICTS
        )
        # A suggestion naming no configuration gets a verdict from each configuration of its task.
        judged = len({v["id"] for v in verdicts})
        many = f" ({len(verdicts)} verdicts, one per configuration that judged it)" if judged != len(verdicts) else ""
        lines = [
            f"{judged} earlier suggestions{many}: {counts}.",
            "",
            "| Suggestion | Task | Configuration | Verdict | Evidence |",
            "|---|---|---|---|---|",
        ]
        for v in verdicts:
            cells = (v["id"], v["task"], v.get("configuration", ""), v["verdict"].replace("_", " "), v["evidence"])
            lines.append("| " + " | ".join(ra_common.one_line(c).replace("|", "/") for c in cells) + " |")
        return "\n".join(lines)

    def master_fingerprint(self) -> str:
        """What the master summary is built from: its scope, the overall numbers and every capability-group summary."""
        summaries = [
            path.read_text(encoding="utf-8") if path.is_file() else ""
            for path in (self.group_files(c)[1] for c in self.reported())
        ]
        return ra_common.fingerprint(
            self.scope(),
            self.stats_markdown(list(self.index["tasks"])),
            self.capability_table(),
            self.verdict_table(),
            self.problems_line(),
            self.agent_tools(),
            self.habits_table(),
            self.run_prior(),
            self.run_known(),
            self.run_settled(),
            self.unanalyzed(),
            *summaries,
        )

    def master_current(self) -> bool:
        """Whether SUMMARY.md was built from what is on disk now."""
        return ra_common.built_from(self.out / "SUMMARY.md") == self.master_fingerprint()

    def master_reusable(self) -> bool:
        """Whether SUMMARY.md is current and its block valid; otherwise the master is briefed again."""
        return self.master_current() and not self.run_block_problems()


def write_metrics(run: Run, *, only_if_stale: bool = False) -> None:
    """metrics.json from what is on disk now, so the summary agents can read it; finish rewrites it.
    A group step skips it while it is newer than run.json, since every group would write the same file."""
    path = run.out / "metrics.json"
    if only_if_stale and path.is_file() and path.stat().st_mtime >= (run.out / ra_common.INDEX_NAME).stat().st_mtime:
        return
    ra_common.write_json(path, run.metrics)


def facts_path(run: Run, unit_id: str) -> str:
    """Where a page's facts file lives under the output folder: its first task's, on its configuration."""
    unit = run.units[unit_id]
    return f"facts/{run.index['tasks'][unit['task_id']]['slug']}/{unit['slug']}.json"


def file_list(run: Run, paths: list[Path]) -> str:
    """Report files the agent may open, as bullets, leaving out any not written yet."""
    return "\n".join(f"- `{path}`" for path in paths if path.exists()) or "- (none yet)"


def write_group_briefs(run: Run, only: str | None = None) -> dict[str, Any]:
    """Write a brief for each capability group (or just `only`) whose reports are missing or out of date."""
    write_metrics(run, only_if_stale=True)
    briefs, reused = [], []
    for capability in run.reported():
        if only is not None and capability != only:
            continue
        if run.group_reusable(capability):
            reused.append(capability)
            continue
        task_ids = run.capabilities()[capability]
        analysis, summary = run.group_files(capability)
        brief = run.out / "briefs" / f"group-{capability}.md"
        ra_common.write_text(
            brief,
            ra_common.render(
                "GROUP-BRIEF.md.tmpl",
                {
                    "capability_label": run.label(capability),
                    "out": str(run.out),
                    "marker": ra_common.marker(run.group_fingerprint(capability)),
                    "analysis_path": str(ra_common.draft(analysis)),
                    "summary_path": str(ra_common.draft(summary)),
                    "stats": run.stats_markdown(task_ids),
                    "task_table": run.task_table(task_ids),
                    "analyses": "\n".join(f"- `{run.out / path}`" for path in run.valid_analyses(task_ids))
                    or "- (none are valid yet)",
                    "files": file_list(
                        run,
                        [run.out / "metrics.json"] + [run.out / facts_path(run, u) for u in run.units_of(task_ids)],
                    ),
                },
            ),
        )
        briefs.append(str(brief))
    return {"briefs": briefs, "reused": reused}


def write_master_brief(run: Run) -> dict[str, Any]:
    """Write the master brief unless SUMMARY.md is already built from the current inputs."""
    if ra_common.single_task(run.index) or run.master_reusable():
        return {"brief": None}
    write_metrics(run)
    plan_path = run.out / "briefs" / "plan.json"
    plan = json.loads(plan_path.read_text(encoding="utf-8")) if plan_path.is_file() else {}
    agents = (
        f"{plan.get('total_agents', 'unknown')} agents in the last plan"
        f" ({plan.get('helper_agents', '?')} helper, {plan.get('master_agents', '?')} master,"
        f" {plan.get('check_agents', '?')} check)."
    )
    brief = run.out / "briefs" / "master.md"
    ra_common.write_text(
        brief,
        ra_common.render(
            "MASTER-BRIEF.md.tmpl",
            {
                "out": str(run.out),
                "marker": ra_common.marker(run.master_fingerprint()),
                "summary_path": str(ra_common.draft(run.out / "SUMMARY.md")),
                "scope": run.scope(),
                "stats": run.stats_markdown(list(run.index["tasks"])),
                "capability_table": run.capability_table(),
                "download": run.download_line(),
                "agents": agents,
                "verdicts": run.verdict_table(),
                "problems": run.problems_line(),
                "agent_tools": run.agent_tools(),
                "habits": run.habits_table(),
                "run_prior": run.run_prior(),
                "run_known": run.run_known(),
                "run_settled": run.run_settled(),
                "unanalyzed": run.unanalyzed(),
                "summaries": "\n".join(f"- {run.label(c)}: `{run.group_files(c)[1]}`" for c in run.reported()),
                "files": file_list(
                    run,
                    [run.group_files(c)[0] for c in run.reported()]
                    + [run.out / path for path in run.valid_analyses(list(run.index["tasks"]))]
                    + [run.out / "metrics.json", run.out / ra_common.INDEX_NAME, run.out / "facts"],
                ),
            },
        ),
    )
    return {"brief": str(brief)}


def write_check_brief(run: Run) -> dict[str, Any]:
    """Write the suggestion check's brief unless nothing needs reading: no suggestion, no hidden
    criterion to set one beside, or a current answer already on disk."""
    rows, built_from, answers = run.checked_suggestions(), run.check_fingerprint(), run.check_answers()
    if not rows or not run.criteria or (isinstance(answers, dict) and answers.get("built_from") == built_from):
        return {"brief": None}
    # Review (PR 1375), kept: the criteria are run files every analyst here already reads, in the same
    # sandbox and under the same rule, so this brief adds no surface. A hijacked reader only lets a
    # suggestion publish, as every report did before this check. An id survives `clean` whole: none of
    # production's 171,263 task names holds a `#`, a backtick or whitespace.
    clean = ra_common.one_line
    rules = ra_common.load_config("suggestion-rules.toml")["rule"]
    brief = run.out / "briefs" / "suggestion-check.md"
    ra_common.write_text(
        brief,
        ra_common.render(
            "SUGGESTION-CHECK-BRIEF.md.tmpl",
            {
                "marker": ra_common.marker(built_from),
                "built_from": built_from,
                "answer_path": str(run.out / ra_common.SUGGESTION_CHECK_NAME),
                "rules": "\n".join(f"- `{row['id']}`: {row['ask']}" for row in rules),
                "suggestions": "\n".join(
                    f"- `{clean(s['id'])}` ({clean(s['where'])}). Change: {clean(s['change'])}"
                    f" Expected: {clean(s['expect'])}"
                    for s in rows
                ),
                "criteria": "\n".join(f"- {clean(text)}" for text in run.criteria),
            },
        ),
    )
    return {"brief": str(brief)}


#: A spreadsheet runs a cell starting with one of these as a formula.
FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def cell(value: Any) -> Any:
    """A CSV value with a leading quote added when a spreadsheet would run it as a formula."""
    return "'" + value if isinstance(value, str) and value.startswith(FORMULA_START) else value


def csv_text(run: Run) -> str:
    """results.csv: one line per execution that ran, script facts joined to the analyst's fields."""
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=CSV_COLUMNS, lineterminator="\n")
    writer.writeheader()
    benchmark = (run.index["benchmark"] or {}).get("id", "")
    for task_ids in run.capabilities().values():
        for unit_id in run.units_of(task_ids):
            unit = run.units[unit_id]
            for e in unit["executions"]:
                # A page holds its problem's tasks, so each row names its own task.
                task_id = e["task_id"]
                task = run.index["tasks"][task_id]
                judged = run.judged.get(e["execution_id"], {})
                writer.writerow(
                    {
                        name: cell(value)
                        for name, value in {
                            **{
                                name: e[name]
                                for name in (
                                    "harness",
                                    "model",
                                    "round",
                                    "run_group_id",
                                    "attempt_number",
                                    "job_id",
                                    "trial_id",
                                    "started_at",
                                    "outcome",
                                    "reward",
                                    "passed",
                                    "task_status",
                                    "platform_signal",
                                )
                            },
                            "benchmark_id": benchmark,
                            "pass_rule": ra_common.pass_rule(run.index.get("pass_bar")),
                            "capability_key": task["capability_key"],
                            "capability_label": task["capability_label"],
                            "task_id": task_id,
                            "task_name": task["name"],
                            "configuration": unit["configuration"],
                            # A failed execution of a task with no valid analysis reads "(not analyzed)".
                            "error_type": run.error_type(e),
                            "failure_mode": judged.get("failure_mode", ""),
                            "strengths": "; ".join(judged.get("strengths", [])),
                            "weaknesses": "; ".join(judged.get("weaknesses", [])),
                            "what_changed": judged.get("what_changed", ""),
                            "improvement": judged.get("improvement", ""),
                            # Only a valid analysis is a report to open: the summary comparing the
                            # attempts, and this attempt's own file.
                            "analysis_path": run.summary_path(unit_id) if run.valid(unit_id) else "",
                            "attempt_path": ra_common.attempt_path(run.index, unit, e) if run.valid(unit_id) else "",
                            "observations": json.dumps(judged.get("observations", []), ensure_ascii=False),
                        }.items()
                    }
                )
    return buffer.getvalue()


def write_single_summary(run: Run) -> None:
    """SUMMARY.md for one job: its numbers, the verdicts and where its one analysis is; scripts only."""
    task_ids = [t for t in run.index["tasks"] if run.by_task[t]]
    names = ", ".join(ra_common.one_line(run.index["tasks"][t]["name"]) for t in task_ids)
    analyses = "\n".join(f"- `{path}`" for path in run.valid_analyses(task_ids)) or "(none is valid)"
    missing = run.unanalyzed()
    ra_common.write_text(
        run.out / "SUMMARY.md",
        "\n".join(
            [
                f"# Run analysis: {names}",
                "",
                f"Scope: {run.scope()}. {run.download_line()}",
                "",
                "## Results",
                "",
                run.stats_markdown(task_ids),
                "",
                "## Last time's suggestions",
                "",
                run.verdict_table(),
                "",
                "## The analysis",
                "",
                analyses,
                "",
                *(["## Tasks not analyzed", "", missing, ""] if missing != "(none)" else []),
            ]
        ),
    )


def write_held_back(path: Path, held: list[dict[str, str]]) -> None:
    """Rewrite SUMMARY.md's closing list of the suggestions held back, by id and reason with no
    suggestion text; a summary that holds none back loses the list."""
    # Review (PR 1237), shown not a leak: the json block keeps a held suggestion so run:N ids match
    # recommendations.json, which leaves it out and is all the next analysis and refinement read.
    # Readers already see the answer key: attempt pages name each missed known issue (analysis
    # 261eb913, ge-d04 attempt-1). This list labels the held suggestion for them.
    text = path.read_text(encoding="utf-8")
    if not held and HELD_BACK not in text:
        return
    kept = text.split(f"\n{HELD_BACK}\n", 1)[0].rstrip("\n") + "\n"
    if held:
        lines = [f"- {h['id']}: {ra_common.one_line(h['reason'])}" for h in held]
        intro = "The checks refused these suggestions, so recommendations.json leaves them out:"
        kept += "\n".join(["", HELD_BACK, "", intro, "", *lines, ""])
    ra_common.write_text(path, kept)


def not_analyzed_paths(summary: str) -> set[str]:
    """The paths a summary's "## Tasks not analyzed" section lists, one per bullet, up to the next heading."""
    section = summary.partition("\n## Tasks not analyzed")[2].split("\n## ", 1)[0]
    return {match.group(1) for match in re.finditer(r"^- `([^`]+)`", section, re.MULTILINE)}


def finish(run: Run, partial: bool = False) -> dict[str, Any]:
    """Write results.csv and list everything still missing from the three report levels; with
    *partial* (an app job), a task without a valid analysis is a recorded failure, not a problem."""
    ra_check.write_ledger(run.out, run.index, run.results)
    text = csv_text(run)
    ra_common.write_text(run.out / "results.csv", text)
    recommendations = run.recommendations(partial)
    ra_common.write_json(run.out / ra_common.RECOMMENDATIONS_NAME, recommendations)
    ra_common.write_json(run.out / "findings.json", run.findings())
    ra_common.write_json(run.out / "metrics.json", run.metrics)
    if ra_common.single_task(run.index):
        write_single_summary(run)
        write_held_back(run.out / "SUMMARY.md", recommendations.get("held_back", []))
    unanalyzed = [run.summary_path(u) for u, (s, _) in run.results.items() if s != "valid"]
    problems = [
        f"{run.summary_path(unit_id)}: {state}" + (f" ({messages[0]})" if messages else "")
        for unit_id, (state, messages) in run.results.items()
        if state != "valid" and not partial
    ]
    if not ra_common.single_task(run.index):
        for capability in run.reported():
            expected = run.group_fingerprint(capability)
            for path in run.group_files(capability):
                if ra_common.built_from(path) != expected:
                    problems.append(f"{path.relative_to(run.out)}: missing, or built from older task analyses")
        if not run.master_current():
            problems.append("SUMMARY.md: missing, or built from older capability-group summaries")
        else:
            # An app run publishes without a refused run suggestion and names it, rather than failing.
            found = run.run_block_problems()
            own, _ = ra_check.split_problems(found)
            problems += [f"SUMMARY.md: {message}" for message in (own if partial else found)]
            write_held_back(run.out / "SUMMARY.md", recommendations.get("held_back", []))
            listed = not_analyzed_paths((run.out / "SUMMARY.md").read_text(encoding="utf-8"))
            problems += [
                f"SUMMARY.md: does not name {path} under Tasks not analyzed"
                for path in unanalyzed
                if path not in listed
            ]
    # An app run holds these back and says so; a person's own run also hears what to fix.
    if not partial:
        problems += [f"{ra_common.SUGGESTION_CHECK_NAME}: {k}: {v}" for k, v in run.check_refusals().items()]
    return {
        "csv": str(run.out / "results.csv"),
        "csv_lines": len(list(csv.reader(io.StringIO(text)))) - 1,
        "executions": len(run.index["executions"]),
        "unanalyzed": unanalyzed,
        "problems": problems,
    }


@cli
def main(argv: list[str] | None = None) -> int:
    """Run one report step on an output folder."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("step", choices=("groups", "master", "check", "finish"))
    parser.add_argument("--out", required=True, type=Path, help="output folder holding run.json")
    parser.add_argument("--capability", help="groups step only: brief this one capability group")
    parser.add_argument(
        "--partial",
        action="store_true",
        help="finish step only: accept tasks left without a valid analysis, recorded as not analyzed",
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    comparison_sha256 = os.environ.get("GE_COMPARISON_SNAPSHOT_SHA256")
    mode = ra_common.load_index(args.out).get("mode")
    if comparison_sha256 is not None and mode != "comparison":
        raise ra_common.Fatal("comparison snapshot requires a comparison report")
    if mode == "comparison":
        import ra_compare

        payload = ra_compare.finish(args.out, expected_sha256=comparison_sha256)
        emit(payload, args.json, payload["problems"] or ["comparison complete"])
        return EXIT_FINDINGS if payload["problems"] else EXIT_OK
    run = Run(args.out)
    if args.step == "groups":
        payload = (
            {"briefs": [], "reused": []}
            if ra_common.single_task(run.index)
            else write_group_briefs(run, args.capability)
        )
        lines = payload["briefs"] or ["no capability-group report needs writing"]
    elif args.step == "master":
        payload = write_master_brief(run)
        lines = [payload["brief"] or "no master summary needs writing"]
    elif args.step == "check":
        payload = write_check_brief(run)
        lines = [payload["brief"] or "no suggestion needs checking"]
    else:
        payload = finish(run, partial=args.partial)
        lines = [f"{number}. {problem}" for number, problem in enumerate(payload["problems"], start=1)]
        lines = lines or [f"complete: {payload['csv_lines']} lines in {payload['csv']}"]
    emit(payload, args.json, lines)
    return EXIT_FINDINGS if payload.get("problems") else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
