#!/usr/bin/env python3
"""Compute every number in the reports, write the capability-group and master briefs, and the CSV.
Steps: groups, master, finish; a report is reused only while its inputs' fingerprint matches."""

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
from pathlib import Path
from typing import Any

import ra_check
import ra_common
import ra_metrics
from ra_common import EXIT_FINDINGS, EXIT_OK, cli, emit

STATUSES = ("passed in the first round", "passed after a rerun", "never passed", "never ran")
NOT_ANALYZED = "(not analyzed)"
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
    "own_score",
    "grader_gap",
    "grader_rating",
    "worst_tier",
    "what_changed",
    "analysis_path",
    "attempt_path",
    "observations",
    "invented_claim",
    "invented_claim_detail",
    "invented_claim_schema",
)
#: Written until the app stops reading it (plan PR D): it refuses a follow-up analysis without the file.
EMPTY_RECOMMENDATIONS = {"schema": 1, "suggestions": [], "verdicts": []}


def worst_tier(entry: dict[str, Any]) -> int | None:
    """The most serious tier among an attempt's failures, Tier 1 being domain reasoning; None without one."""
    return min((failure["tier"] for failure in entry.get("failures", [])), default=None)


def grader_gap(execution: dict[str, Any], entry: dict[str, Any]) -> float | None:
    """How far the grader's score sits from the analyst's own, or None while either is unknown."""
    own, reward = entry.get("own_score"), execution["reward"]
    return None if own is None or reward is None else ra_common.grader_gap(own, reward)


def merge_into(row: dict[str, Any], item: dict[str, Any], configuration: str) -> None:
    """Add one analyst's sentence and evidence to a merged finding, each once, and the configuration it showed on."""
    for name, value in (("findings", item["finding"]), ("configurations", configuration)):
        if value not in row[name]:
            row[name].append(value)
    row["evidence"] += [found for found in item["evidence"] if found not in row["evidence"]]


def table_row(cells: tuple[Any, ...]) -> str:
    """One markdown table line of platform or analyst text, made safe to quote in a brief."""
    return "| " + " | ".join(ra_common.display_name(cell) for cell in cells) + " |"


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
                self.judged[e["execution_id"]] = {**ra_check.parse_block(text), "what_changed": block["what_changed"]}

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
        a task brief needs its tools, so a one-group step reads only that group's files."""
        found = self.measured.get(execution["execution_id"])
        if found is None:
            found = self.measured[execution["execution_id"]] = ra_metrics.execution(self.out, execution)
        return found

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
        return "\n".join([*lines, "", self.diagnosis_markdown(task_ids)])

    def _diagnosis_summary(
        self, task_ids: list[str]
    ) -> tuple[
        list[dict[str, Any]],
        list[tuple[dict[str, Any], dict[str, Any]]],
        Counter[int | None],
        Counter[str | None],
        list[float],
        Counter[str],
    ]:
        """Compute shared execution diagnosis counts for both full and compact summary renderers."""
        executions = [e for task_id in task_ids for e in self.by_task[task_id]]
        judged = [(e, self.judged[e["execution_id"]]) for e in executions if e["execution_id"] in self.judged]
        tiers = Counter(worst_tier(entry) for _, entry in judged)
        ratings = Counter((entry.get("grader") or {}).get("rating") for _, entry in judged)
        gaps = [gap for e, entry in judged if (gap := grader_gap(e, entry)) is not None]
        issues = Counter(row["owner"] for row in self.findings(task_ids)["issues"])
        return executions, judged, tiers, ratings, gaps, issues

    def diagnosis_markdown(self, task_ids: list[str]) -> str:
        """The analysts' diagnosis counted: attempts by worst failure tier and grader rating with the mean
        gap, tasks by their worst failure across attempts, and the merged issues by owner."""
        registry = ra_common.diagnosis()
        executions, judged, tiers, ratings, gaps, issues = self._diagnosis_summary(task_ids)
        mean = f"{statistics.mean(gaps):.2f} over {len(gaps)} attempts" if gaps else "unknown"
        per_task: Counter[int | str | None] = Counter()
        for task_id in task_ids:
            entries = [
                self.judged[e["execution_id"]] for e in self.by_task[task_id] if e["execution_id"] in self.judged
            ]
            if self.by_task[task_id]:
                per_task[min(filter(None, map(worst_tier, entries)), default=None) if entries else NOT_ANALYZED] += 1
        owners = [o for o in registry["owners"] if any(o in kind["owners"] for kind in registry["issues"].values())]
        return "\n".join(
            [
                "| Analyzed attempts | Count |",
                "|---|---|",
                f"| Attempts analyzed | {len(judged)} of {len(executions)} |",
                *(
                    f"| Worst failure Tier {k}, {row['label']} | {tiers[int(k)]} |"
                    for k, row in registry["tiers"].items()
                ),
                f"| No failure named | {tiers[None]} |",
                *(f"| Grader rated {row['label']} | {ratings[k]} |" for k, row in registry["ratings"].items()),
                f"| Grader unrated, a score unknown or too little grading evidence | {ratings[None]} |",
                f"| Mean gap between the grader's score and the analyst's | {mean} |",
                "",
                "| Tasks by their worst failure across attempts | Tasks |",
                "|---|---|",
                *(
                    f"| Tier {k}, {row['label']}: {row['note']} | {per_task[int(k)]} |"
                    for k, row in registry["tiers"].items()
                ),
                f"| No failure named | {per_task[None]} |",
                f"| Ran, not analyzed | {per_task[NOT_ANALYZED]} |",
                "",
                "| Issues by owner, one per task and kind | Count |",
                "|---|---|",
                *(f"| {owner} | {issues[owner]} |" for owner in owners),
            ]
        )

    def compact_single_markdown(self, task_ids: list[str]) -> str:
        """One tight summary table for a single-task run, omitting zero-only bulk rows."""
        s = self.stats(task_ids)
        registry = ra_common.diagnosis()
        executions, judged, tiers, ratings, gaps, issues = self._diagnosis_summary(task_ids)
        attempt_parts = [f"{s['executions']} ran"]
        for key, label in (("scored", "scored"), ("passed", "passed"), ("failed", "failed"), ("ungraded", "ungraded")):
            if s[key]:
                attempt_parts.append(f"{s[key]} {label}")
        rows = [
            ("Pass rule", ra_common.pass_rule(self.index.get("pass_bar"))),
            ("Attempts", " · ".join(attempt_parts)),
        ]
        if s["mean_scored_reward"] is not None:
            rows.append(("Mean reward", str(s["mean_scored_reward"])))
        if s["error_types"]:
            errors = ", ".join(f"{name}: {count}" for name, count in s["error_types"].items())
            rows.append(("Error types", errors))
        rows.append(("Analyzed", f"{len(judged)} of {len(executions)}"))
        if judged:
            named_tiers = [tier for tier in tiers if tier is not None]
            if named_tiers:
                worst = min(named_tiers)
                rows.append(("Worst failure", f"Tier {worst}, {registry['tiers'][str(worst)]['label']}"))
            else:
                rows.append(("Worst failure", "none"))
            rated = [
                f"{count} {registry['ratings'][key]['label']}" if len(judged) > 1 else registry["ratings"][key]["label"]
                for key, count in ratings.items()
                if key is not None and key in registry["ratings"]
            ]
            if ratings[None]:
                rated.append(f"{ratings[None]} unrated" if len(judged) > 1 else "unrated")
            gap_note = f" (gap {statistics.mean(gaps):.2f})" if gaps else ""
            rows.append(("Grader", (", ".join(rated) or "unrated") + gap_note))
            owner_parts = [f"{owner}: {issues[owner]}" for owner in registry["owners"] if issues[owner]]
            rows.append(("Issues by owner", ", ".join(owner_parts) or "none"))
        lines = ["| Field | Value |", "|---|---|", *(f"| {k} | {v} |" for k, v in rows)]
        return "\n".join(lines)

    def attempt_cell(self, execution: dict[str, Any]) -> str:
        """One attempt's diagnosis for the task table: the analyst's score, the grader rating and worst tier."""
        entry = self.judged.get(execution["execution_id"])
        if entry is None:
            return ""
        own = "unscored" if entry.get("own_score") is None else f"own {entry['own_score']:g}"
        rating = (entry.get("grader") or {}).get("rating") or "unrated"
        tier = worst_tier(entry)
        return f" ({own}, {rating}, " + ("no failure" if tier is None else f"worst Tier {tier}") + ")"

    def task_table(self, task_ids: list[str]) -> str:
        """One line per page: each task's status, each attempt's result, error type and diagnosis, and its
        summary; a task that never ran is one line with no configuration."""
        lines = [
            "| Task | Configuration | Status | Attempts (reward, error type; own score, grader rating, worst tier)"
            " | Summary |",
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
                + self.attempt_cell(e)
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

    def findings(self, task_ids: list[str] | None = None) -> dict[str, Any]:
        """findings.json: each task's issues merged across its attempts by owner and kind, and its realism
        misses merged by point; `misses` stays, empty, until the app reads these rows (plan PR C)."""
        registry = ra_common.diagnosis()
        issues: dict[tuple[str, str, str], dict[str, Any]] = {}
        realism: dict[tuple[str, str], dict[str, Any]] = {}
        for unit_id in self.units_of(list(self.index["tasks"]) if task_ids is None else task_ids):
            if unit_id not in self.blocks:
                continue
            unit = self.units[unit_id]
            for e in unit["executions"]:
                for item in self.judged[e["execution_id"]]["issues"]:
                    kind = registry["issues"][item["kind"]]
                    row = issues.setdefault(
                        (e["task_id"], item["owner"], item["kind"]),
                        {
                            **self.named(e["task_id"]),
                            "owner": item["owner"],
                            "kind": item["kind"],
                            "label": kind["label"],
                        }
                        | {"findings": [], "configurations": [], "executions": [], "evidence": []},
                    )
                    merge_into(row, item, unit["configuration"])
                    row["executions"] += [e["execution_id"]] if e["execution_id"] not in row["executions"] else []
            # The tasks on one page give the agent the same files, so a realism miss is each one's.
            # Review (Sonnet, PR B) asked to filter these rows by group; it does not hold: a page sits
            # with its first task's group (units_of) in every group table, so its findings do too.
            for task_id in unit["task_ids"]:
                for item in self.blocks[unit_id]["realism"]:
                    point = registry["realism"][item["point"]]
                    row = realism.setdefault(
                        (task_id, item["point"]),
                        {**self.named(task_id), "point": item["point"], "label": point["label"], "want": point["want"]}
                        | {"findings": [], "configurations": [], "evidence": []},
                    )
                    merge_into(row, item, unit["configuration"])
        owners, kinds, points = (list(registry[name]) for name in ("owners", "issues", "realism"))
        return {
            "schema": 1,
            "misses": [],
            "issues": sorted(
                issues.values(), key=lambda r: (r["task"], owners.index(r["owner"]), kinds.index(r["kind"]))
            ),
            "realism": sorted(realism.values(), key=lambda r: (r["task"], points.index(r["point"]))),
        }

    def named(self, task_id: str) -> dict[str, str]:
        """A finding's task, by id and name."""
        return {"task_id": task_id, "task": self.index["tasks"][task_id]["name"]}

    def issues_table(self, task_ids: list[str]) -> str:
        """The issues the analysts met, merged per task, owner and kind, for the group and master briefs."""
        rows = self.findings(task_ids)["issues"]
        if not rows:
            return "(none: no analysis named an issue)"
        lines = ["| Task | Owner | Issue | Attempts | Configurations | Finding |", "|---|---|---|---|---|---|"]
        for row in rows:
            more = f" ({len(row['findings']) - 1} more in the attempt files)" if len(row["findings"]) > 1 else ""
            cells = (row["task"], row["owner"], row["label"], len(row["executions"]), len(row["configurations"]))
            lines.append(table_row((*cells, row["findings"][0] + more)))
        return "\n".join(lines)

    def realism_table(self, task_ids: list[str]) -> str:
        """The realism points the task analyses say a task misses, merged per task and point, for the group brief."""
        rows = self.findings(task_ids)["realism"]
        if not rows:
            return "(none: no analysis named a realism miss)"
        lines = ["| Task | Realism point | Configurations | Finding |", "|---|---|---|---|"]
        lines += [table_row((r["task"], r["label"], len(r["configurations"]), r["findings"][0])) for r in rows]
        return "\n".join(lines)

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

    @functools.cached_property
    def metrics(self) -> dict[str, Any]:
        """metrics.json's content, read from the run's files once for this Run."""
        return ra_metrics.report(self.out, self.index, self.judged)

    def master_fingerprint(self) -> str:
        """What the master summary is built from: its scope, the overall numbers and every capability-group summary."""
        summaries = [
            path.read_text(encoding="utf-8") if path.is_file() else ""
            for path in (self.group_files(c)[1] for c in self.reported())
        ]
        every = list(self.index["tasks"])
        return ra_common.fingerprint(
            self.scope(),
            self.stats_markdown(every),
            self.capability_table(),
            self.problems_line(),
            self.issues_table(every),
            self.unanalyzed(),
            *summaries,
        )

    def master_current(self) -> bool:
        """Whether SUMMARY.md was built from what is on disk now."""
        return ra_common.built_from(self.out / "SUMMARY.md") == self.master_fingerprint()


def write_metrics(run: Run, *, only_if_stale: bool = False) -> None:
    """metrics.json from what is on disk now, so the summary agents can read it; finish rewrites it.
    A group step skips it while it is newer than run.json and holds exactly the valid analyses' findings."""
    path = run.out / "metrics.json"
    if only_if_stale and path.is_file() and path.stat().st_mtime >= (run.out / ra_common.INDEX_NAME).stat().st_mtime:
        stored = json.loads(path.read_text(encoding="utf-8")).get("executions", [])
        if {e["execution_id"]: e.get("findings") for e in stored} == {
            e["execution_id"]: run.judged.get(e["execution_id"], {}) for e in run.index["executions"]
        }:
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
                    "issues": run.issues_table(task_ids),
                    "realism": run.realism_table(task_ids),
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
    if ra_common.single_task(run.index) or run.master_current():
        return {"brief": None}
    write_metrics(run)
    plan_path = run.out / "briefs" / "plan.json"
    plan = json.loads(plan_path.read_text(encoding="utf-8")) if plan_path.is_file() else {}
    agents = (
        f"{plan.get('total_agents', 'unknown')} agents in the last plan"
        f" ({plan.get('helper_agents', '?')} helper, {plan.get('master_agents', '?')} master)."
    )
    every = list(run.index["tasks"])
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
                "stats": run.stats_markdown(every),
                "capability_table": run.capability_table(),
                "download": run.download_line(),
                "agents": agents,
                "problems": run.problems_line(),
                "issues": run.issues_table(every),
                "unanalyzed": run.unanalyzed(),
                "summaries": "\n".join(f"- {run.label(c)}: `{run.group_files(c)[1]}`" for c in run.reported()),
                "files": file_list(
                    run,
                    [run.group_files(c)[0] for c in run.reported()]
                    + [run.out / path for path in run.valid_analyses(every)]
                    + [run.out / "metrics.json", run.out / ra_common.INDEX_NAME, run.out / "facts"],
                ),
            },
        ),
    )
    return {"brief": str(brief)}


#: A spreadsheet runs a cell starting with one of these as a formula.
FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def cell(value: Any) -> Any:
    """A CSV value with a leading quote added when a spreadsheet would run it as a formula."""
    return "'" + value if isinstance(value, str) and value.startswith(FORMULA_START) else value


def _invented_claim_cells(judged: dict[str, Any]) -> dict[str, Any]:
    """CSV cells for the invented_claim assessment; absent stays empty (unknown), never False."""
    if "invented_claim" not in judged or not isinstance(judged["invented_claim"], dict):
        return {"invented_claim": None, "invented_claim_detail": "", "invented_claim_schema": ""}
    ic = judged["invented_claim"]
    return {
        "invented_claim": ic.get("assessment"),
        "invented_claim_detail": json.dumps(ic, ensure_ascii=False),
        "invented_claim_schema": ra_common.INVENTED_CLAIM_SCHEMA,
    }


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
                            "own_score": judged.get("own_score"),
                            "grader_gap": grader_gap(e, judged),
                            "grader_rating": (judged.get("grader") or {}).get("rating"),
                            "worst_tier": worst_tier(judged),
                            "what_changed": judged.get("what_changed", ""),
                            # Only a valid analysis is a report to open: the summary comparing the
                            # attempts, and this attempt's own file.
                            "analysis_path": run.summary_path(unit_id) if run.valid(unit_id) else "",
                            "attempt_path": ra_common.attempt_path(run.index, unit, e) if run.valid(unit_id) else "",
                            "observations": json.dumps(judged.get("observations", []), ensure_ascii=False),
                            **_invented_claim_cells(judged),
                        }.items()
                    }
                )
    return buffer.getvalue()


def write_single_summary(run: Run) -> None:
    """SUMMARY.md for one job: one compact table and where its analysis lives; scripts only."""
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
                run.compact_single_markdown(task_ids),
                "",
                "## The analysis",
                "",
                analyses,
                "",
                *(["## Tasks not analyzed", "", missing, ""] if missing != "(none)" else []),
            ]
        ),
    )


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
    ra_common.write_json(run.out / ra_common.RECOMMENDATIONS_NAME, EMPTY_RECOMMENDATIONS)
    ra_common.write_json(run.out / "findings.json", run.findings())
    ra_common.write_json(run.out / "metrics.json", run.metrics)
    if ra_common.single_task(run.index):
        write_single_summary(run)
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
            listed = not_analyzed_paths((run.out / "SUMMARY.md").read_text(encoding="utf-8"))
            problems += [
                f"SUMMARY.md: does not name {path} under Tasks not analyzed"
                for path in unanalyzed
                if path not in listed
            ]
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
    parser.add_argument("step", choices=("groups", "master", "finish"))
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
    else:
        payload = finish(run, partial=args.partial)
        lines = [f"{number}. {problem}" for number, problem in enumerate(payload["problems"], start=1)]
        lines = lines or [f"complete: {payload['csv_lines']} lines in {payload['csv']}"]
    emit(payload, args.json, lines)
    return EXIT_FINDINGS if payload.get("problems") else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
