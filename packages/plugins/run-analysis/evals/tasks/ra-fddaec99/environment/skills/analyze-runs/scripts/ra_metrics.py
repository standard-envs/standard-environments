"""Deterministic benchmark observability, with coverage and artifact provenance."""

from __future__ import annotations

import hashlib
import json
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

import ra_common
import ra_judge_metrics
import ra_tool_usage

VERSION = 1
MAX_BYTES = 16_000_000
USAGE = {
    "input_tokens": ("total_prompt_tokens", "prompt_tokens", "n_input_tokens"),
    "output_tokens": ("total_completion_tokens", "completion_tokens", "n_output_tokens"),
    "cached_tokens": ("total_cached_tokens", "cached_tokens", "n_cache_tokens"),
    "cost_usd": ("total_cost_usd", "cost_usd", "cost_usd"),
}
#: Phases Harbor times on the trial, and on each step of a multi-step trial.
PHASES = ("environment_setup", "agent_setup", "agent_execution", "verifier")
#: Measures result.json decides; a multi-step trial's other measures come from its steps' transcripts.
FROM_RESULT = {*USAGE, *(f"{phase}_seconds" for phase in PHASES), "wall_seconds"}
#: How a transcript measure combines over a multi-step trial's steps; any other is added.
COMBINE = {"peak_prompt_tokens": max}


def mapping(value: Any) -> dict[str, Any]:
    """An object, including a JSON-encoded object used by some Harbor harnesses."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return {}
    return value if isinstance(value, dict) else {}


def objects(value: Any) -> list[dict[str, Any]]:
    """Object entries of a possibly absent list."""
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def finite_number(value: Any) -> bool:
    """Check float-range bounds without converting an arbitrary JSON integer."""
    return type(value) in (int, float) and -sys.float_info.max <= value <= sys.float_info.max


def number(value: Any) -> float | int | None:
    """A finite nonnegative measurement, preserving reported zero."""
    return value if finite_number(value) and value >= 0 else None


def elapsed(value: Any) -> float | None:
    """Elapsed seconds only for a complete, ordered pair of timestamps."""
    value = mapping(value)
    try:
        start = datetime.fromisoformat(value["started_at"].replace("Z", "+00:00"))
        end = datetime.fromisoformat(value["finished_at"].replace("Z", "+00:00"))
        return number((end - start).total_seconds())
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def measure(value: Any, source: str, covered: int = 1, eligible: int = 1) -> dict[str, Any]:
    """A measurement and the explicit denominator behind its coverage."""
    return {"value": value, "source": source, "covered": covered if value is not None else 0, "eligible": eligible}


def agent_steps(result: Any) -> list[dict[str, Any]]:
    """The recorded steps that started an agent; one Harbor marked `agent_skipped` has no usage,
    agent time or transcript to expect (the app's rule is `ge_core.harbor.step_agents`)."""
    return [s for s in objects(mapping(result).get("step_results")) if s.get("agent_skipped") is not True]


def extract(result: Any, trajectory: Any) -> dict[str, Any]:
    """Extract primary-session usage and behavior without summing inclusive child totals."""
    result, trace = mapping(result), mapping(trajectory)
    final = mapping(trace.get("final_metrics"))
    agent = mapping(result.get("agent_result"))
    valid_steps = isinstance(trace.get("steps"), list) and all(isinstance(s, dict) for s in trace["steps"])
    steps = [s for s in objects(trace.get("steps")) if not s.get("is_copied_context")]
    model_steps = [s for s in steps if s.get("source") == "agent"]
    metrics: dict[str, Any] = {}
    step_results = objects(result.get("step_results"))
    agent_runs = agent_steps(result)
    for key, (total, per_step, harbor) in USAGE.items():
        value = number(agent.get(harbor))
        source = "result.agent_result"
        if value is None and agent_runs:
            # A multi-step trial records usage on each step, not on the trial.
            parts = [number(mapping(s.get("agent_result")).get(harbor)) for s in agent_runs]
            known = [v for v in parts if v is not None]
            if known:
                metrics[key] = measure(sum(known), "result.step_results.agent_result", len(known), len(parts))
                continue
        if value is None:
            value, source = number(final.get(total)), "trajectory.final_metrics"
        if value is None and model_steps:
            parts = [number(mapping(s.get("metrics")).get(per_step)) for s in model_steps]
            known = [v for v in parts if v is not None]
            metrics[key] = measure(sum(known) if known else None, "trajectory.steps", len(known), len(parts))
        else:
            metrics[key] = measure(value, source)
    for phase in PHASES:
        metrics[f"{phase}_seconds"] = measure(elapsed(result.get(phase)), f"result.{phase}")
    for phase, recorded in (("agent_execution", agent_runs), ("verifier", step_results)):
        if metrics[f"{phase}_seconds"]["value"] is None and recorded:
            parts = [elapsed(s.get(phase)) for s in recorded]
            known = [v for v in parts if v is not None]
            metrics[f"{phase}_seconds"] = measure(
                sum(known) if known else None, f"result.step_results.{phase}", len(known), len(parts)
            )
    metrics["wall_seconds"] = measure(elapsed(result), "result")
    for key, aliases in {
        "reasoning_tokens": ("total_reasoning_tokens", "reasoning_output_tokens"),
        "cache_write_tokens": ("cache_write_input_tokens", "cache_creation_input_tokens"),
    }.items():
        extra = mapping(final.get("extra"))
        value = next((number(extra[a]) for a in aliases if number(extra.get(a)) is not None), None)
        if value is not None:
            metrics[key] = measure(value, "trajectory.final_metrics.extra")
        else:
            parts = [
                next(
                    (
                        number(mapping(mapping(s.get("metrics")).get("extra")).get(a))
                        for a in aliases
                        if number(mapping(mapping(s.get("metrics")).get("extra")).get(a)) is not None
                    ),
                    None,
                )
                for s in model_steps
            ]
            known = [v for v in parts if v is not None]
            metrics[key] = measure(
                sum(known) if known else None, "trajectory.steps.metrics.extra", len(known), len(parts)
            )
    if not valid_steps:
        return {
            "trace_status": "unavailable",
            "metrics": metrics,
            "tools": {},
            "inner_tools": {},
            "commands": {},
            "tools_offered": None,
            "models": [],
            "child_sessions": [],
        }
    contexts = [number(mapping(s.get("metrics")).get("prompt_tokens")) for s in model_steps]
    known_contexts = [v for v in contexts if v is not None]
    metrics["peak_prompt_tokens"] = measure(
        max(known_contexts) if known_contexts else None,
        "trajectory.steps.metrics.prompt_tokens",
        len(known_contexts),
        len(contexts),
    )
    calls = [call for step in steps for call in objects(step.get("tool_calls"))]
    usage = ra_tool_usage.usage(calls)
    names = Counter(str(c.get("function_name") or "unknown") for c in calls)
    signatures = Counter(json.dumps([c.get("function_name"), c.get("arguments")], sort_keys=True) for c in calls)
    observations = [r for s in steps for r in objects(mapping(s.get("observation")).get("results"))]
    errors = [mapping(r.get("content")) for r in observations]
    explicit = [r["isError"] for r in errors if isinstance(r.get("isError"), bool)]
    metrics.update(
        {
            "steps": measure(len(steps), "trajectory.steps"),
            "agent_steps": measure(len(model_steps), "trajectory.steps"),
            "tool_calls": measure(len(calls), "trajectory.steps.tool_calls"),
            "repeated_tool_calls": measure(
                sum(n - 1 for n in signatures.values()), "identical name and arguments; heuristic"
            ),
            "tool_result_errors": measure(
                sum(explicit) if explicit else None, "observation.content.isError", len(explicit), len(observations)
            ),
        }
    )
    call_counts = [number(s.get("llm_call_count")) for s in model_steps]
    known_calls = [n for n in call_counts if n is not None]
    metrics["llm_calls"] = measure(
        sum(known_calls) if known_calls else None, "trajectory.steps.llm_call_count", len(known_calls), len(model_steps)
    )
    return {
        "trace_status": "available",
        "metrics": metrics,
        "tools": dict(sorted(names.items())),
        "inner_tools": dict(sorted(usage["tools"].items())),
        "commands": dict(sorted(usage["commands"].items())),
        "tools_offered": offered(trace),
        "models": sorted({s["model_name"] for s in model_steps if isinstance(s.get("model_name"), str)}),
        "child_sessions": sorted(
            {
                str(ref.get("session_id"))
                for s in steps
                for r in objects(mapping(s.get("observation")).get("results"))
                for ref in objects(r.get("subagent_trajectory_ref"))
                if ref.get("session_id")
            }
        ),
    }


def offered(trace: dict[str, Any]) -> list[str] | None:
    """The tools the harness offered the agent, by name, when the transcript recorded them."""
    definitions = mapping(trace.get("agent")).get("tool_definitions")
    if not isinstance(definitions, list):
        return None
    names = [d.get("name") or mapping(d.get("function")).get("name") for d in objects(definitions)]
    return sorted({name for name in names if isinstance(name, str) and name})


def step_names(result: Any) -> list[str]:
    """The steps a multi-step trial ran, in order, each a plain folder name under `steps/`; none for
    a trial of one step."""
    names = [s.get("step_name") for s in objects(mapping(result).get("step_results"))]
    return list(
        dict.fromkeys(n for n in names if isinstance(n, str) and n == Path(n).name and n not in ("", ".", ".."))
    )


def combine(whole: dict[str, Any], parts: list[dict[str, Any]]) -> dict[str, Any]:
    """A multi-step trial's measures: the trial's own from result.json, and each transcript measure
    over every step's transcript, unavailable unless each one was read."""
    if not parts or any(part["trace_status"] != "available" for part in parts):
        return whole
    metrics = dict(whole["metrics"])
    for key in dict.fromkeys(k for part in parts for k in part["metrics"] if k not in FROM_RESULT):
        found = [part["metrics"][key] for part in parts if key in part["metrics"]]
        known = [m["value"] for m in found if m["value"] is not None]
        metrics[key] = {
            "value": COMBINE.get(key, sum)(known) if known else None,
            "source": " + ".join(dict.fromkeys(m["source"] for m in found)),
            "covered": sum(m["covered"] for m in found),
            "eligible": sum(m["eligible"] for m in found),
        }
    counts = {
        name: dict(sorted(sum((Counter(part[name]) for part in parts), Counter()).items()))
        for name in ("tools", "inner_tools", "commands")
    }
    lists = [part["tools_offered"] for part in parts]
    return {
        **whole,
        "trace_status": "available",
        "metrics": metrics,
        **counts,
        "tools_offered": None if None in lists else sorted({name for names in lists for name in names}),
        "models": sorted({model for part in parts for model in part["models"]}),
        "child_sessions": sorted({session for part in parts for session in part["child_sessions"]}),
    }


def step_records(result: Any, parts: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Each step's record, as the browser projects Harbor's step results, with the turns and tool calls
    its transcript recorded."""
    records = []
    for step in objects(mapping(result).get("step_results")):
        part = parts.get(str(step.get("step_name")))
        # A step Harbor skipped has no transcript but keeps its grading.
        if part is None and step.get("agent_skipped") is not True:
            continue
        rewards = mapping(mapping(step.get("verifier_result")).get("rewards"))
        usage = mapping(step.get("agent_result"))
        traced = part is not None and part["trace_status"] == "available"
        exception = mapping(step.get("exception_info"))
        records.append(
            {
                "step_name": step.get("step_name"),
                "status": "errored" if exception else "scored" if rewards else "ungraded",
                "exception_type": exception.get("exception_type") if exception else None,
                **{key: number(usage.get(USAGE[key][2])) for key in ("input_tokens", "cached_tokens", "output_tokens")},
                "cost_usd": number(usage.get("cost_usd")),
                "agent_seconds": elapsed(step.get("agent_execution")),
                "verifier_seconds": elapsed(step.get("verifier")),
                "rewards": {k: v for k, v in rewards.items() if finite_number(v)},
                "turns": part["metrics"]["agent_steps"]["value"] if traced else None,
                "tool_calls": part["metrics"]["tool_calls"]["value"] if traced else None,
            }
        )
    return records


def read(path: Path, root: Path) -> tuple[Any, dict[str, Any]]:
    """Read a bounded artifact and record its exact digest or absence."""
    evidence: dict[str, Any] = {"path": path.relative_to(root).as_posix(), "status": "missing"}
    if not path.is_file():
        return None, evidence
    if path.stat().st_size > MAX_BYTES:
        return None, {**evidence, "status": "too_large"}
    raw = path.read_bytes()
    evidence.update(digest="sha256:" + hashlib.sha256(raw).hexdigest(), bytes=len(raw))
    try:
        return json.loads(raw), {**evidence, "status": "available"}
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None, {**evidence, "status": "malformed"}


def criterion_scores(details: Any) -> list[dict[str, Any]]:
    """Retain dimension/criterion identities separately from scored display labels."""
    rows = []
    identities: set[tuple[str, str]] = set()
    ambiguous: set[tuple[str, str]] = set()

    def visit(value: Any, dimension: str | None = None, depth: int = 0) -> None:
        """Traverse RewardKit components and legacy wrappers without inventing dimensions."""
        if depth > 16:
            return
        if isinstance(value, list):
            for child in value:
                visit(child, dimension, depth + 1)
            return
        if not isinstance(value, dict):
            return
        if value.get("kind") == "group" and isinstance(value.get("components"), list):
            # RewardKit 0.2: a dimension's files nest under components[].detail.
            for component in objects(value["components"]):
                visit(component.get("detail"), dimension, depth + 1)
            return
        if "criteria" not in value:
            for name, child in value.items():
                visit(child, name if isinstance(name, str) and name else None, depth + 1)
            return
        if dimension is None:
            return
        criteria = objects(value["criteria"])
        explicit_ids = {c["id"] for c in criteria if isinstance(c.get("id"), str)}
        for criterion in criteria:
            criterion_id = criterion.get("id")
            if criterion_id is None:
                criterion_id = criterion.get("name")
                if isinstance(criterion_id, str) and criterion_id in explicit_ids:
                    continue
            if not isinstance(criterion_id, str) or not criterion_id:
                continue
            identity = (dimension, criterion_id)
            if identity in identities:
                if criterion.get("id") is not None:
                    ambiguous.add(identity)
                continue
            identities.add(identity)
            name = criterion.get("name")
            score = criterion.get("value")
            if finite_number(score) and not criterion.get("error") and criterion.get("status", "scored") == "scored":
                description = criterion.get("description")
                rows.append(
                    {
                        "dimension": dimension,
                        "criterion_id": criterion_id,
                        "name": name if isinstance(name, str) and name else criterion_id,
                        "score": score,
                        **({"description": description} if isinstance(description, str) and description else {}),
                    }
                )

    visit(details)
    return [row for row in rows if (row["dimension"], row["criterion_id"]) not in ambiguous]


def criteria_of(details: Any) -> list[dict[str, Any]]:
    """Every criterion the details hold, scored or not, in a dimension or not: the grader
    asked it either way, and `criterion_scores` keeps only what it can compare."""
    found: list[dict[str, Any]] = []

    def visit(value: Any, depth: int = 0) -> None:
        """Walk any nesting a grader writes; only a `criteria` list names a criterion."""
        if depth > 16:
            return
        if isinstance(value, dict):
            found.extend(objects(value.get("criteria")))
        for child in value.values() if isinstance(value, dict) else value if isinstance(value, list) else ():
            visit(child, depth + 1)

    visit(details)
    return found


def criterion_texts(details: Any) -> list[str]:
    """Every criterion's own words the details hold, or its name or id where it has none."""
    texts = (c.get("description") or c.get("name") or c.get("id") for c in criteria_of(details))
    return [text for text in texts if isinstance(text, str) and text]


def grade_detail_texts(details: Any) -> list[str]:
    """Each verifier's rationale: `grade_details.json` holds no criterion wording, which stays
    in the task's hidden `tests/grading_config.json`, and the judge's reasons are what it has."""
    # Review (PR 1375), kept: a suggestion can repeat only what its analyst read, and analysts read these
    # same staged files. No trial stages that config (0 of 6,755 records), so the rationale is all the
    # hidden wording a report can carry, and the reader needs nothing more to check it.
    rows = objects(mapping(details).get("verifier_results"))
    texts = [mapping(row.get("verifier_result_values")).get("grade_rationale") for row in rows]
    return [text for text in texts if isinstance(text, str) and text]


def assertion_texts(details: Any) -> list[str]:
    """Each check's type and what it was given, the words an `assertion_results.json` keeps."""
    rows = objects(details)
    return [" ".join(str(v) for v in (row.get("type"), *mapping(row.get("params")).values())) for row in rows]


def score_map_texts(details: Any) -> list[str]:
    """The named scores of a `grading_details.json`, whose keys are what the grader asked."""
    return list(mapping(mapping(details).get("breakdown")))


#: Where each grader detail file keeps its criteria's words; a new format is one row here,
#: and `ge_core.harbor.verifier_details.VERIFIER_DETAIL_FORMATS` lists what the app reads.
CRITERION_FILES = {
    "reward-details.json": criterion_texts,
    "grade_details.json": grade_detail_texts,
    "assertion_results.json": assertion_texts,
    "grading_details.json": score_map_texts,
}


def execution(out: Path, entry: dict[str, Any]) -> dict[str, Any]:
    """Read only this execution's primary artifacts, never duplicate nested traces."""
    folder = out / (entry["files"].get("dir") or "raw/missing")
    trial = (
        next((p for p in sorted(folder.iterdir()) if p.is_dir() and (p / "result.json").is_file()), folder)
        if folder.is_dir()
        else folder
    )
    result, result_source = read(trial / "result.json", out)
    names = step_names(result)
    if names:
        # A multi-step trial keeps each step's transcript and grading under steps/<name>/; their
        # details are keyed <step>/<dimension>, as ingest stores them.
        ran = step_names({"step_results": agent_steps(result)})
        steps = {name: read(trial / "steps" / name / "agent" / "trajectory.json", out) for name in ran}
        parts = {name: extract({}, trace) for name, (trace, _) in steps.items()}
        extracted = combine(extract(result, None), list(parts.values()))
        extracted["steps"] = step_records(result, parts)
        reward = mapping(mapping(result).get("verifier_result")).get("rewards")
        found = {name: read(trial / "steps" / name / "verifier" / "reward-details.json", out) for name in names}
        details = {f"{name}/{key}": value for name, (doc, _) in found.items() for key, value in mapping(doc).items()}
        artifacts = [source for _, source in steps.values()] + [source for _, source in found.values()]
    else:
        trace, trace_source = read(trial / "agent" / "trajectory.json", out)
        extracted = extract(result, trace)
        reward, reward_source = read(trial / "verifier" / "reward.json", out)
        details, details_source = read(trial / "verifier" / "reward-details.json", out)
        artifacts = [trace_source, reward_source, details_source]
    extracted["criteria"] = criterion_scores(details)
    extracted["metrics"].update(
        {
            key: measure(value, "verifier recall rubric and findings reward")
            for key, value in ra_judge_metrics.from_artifacts(reward, details).items()
        }
    )
    config = mapping(mapping(result).get("config"))
    agent = mapping(config.get("agent"))
    kwargs = mapping(agent.get("kwargs"))
    configuration = {
        "agent_version": kwargs.get("version"),
        "reported_agent_version": mapping(mapping(result).get("agent_info")).get("version"),
        "reasoning_effort": kwargs.get("reasoning_effort"),
        "environment": mapping(config.get("environment")).get("type"),
        "verifier_environment_mode": mapping(result).get("verifier_environment_mode"),
    }
    configuration.update({k: v for k, v in mapping(entry.get("configuration")).items() if v is not None})
    for key, field in (
        ("input_tokens", "tokens_in"),
        ("output_tokens", "tokens_out"),
        ("cached_tokens", "tokens_cached"),
        ("cost_usd", "cost_usd"),
    ):
        if number(entry.get(field)) is not None:
            extracted["metrics"][key] = measure(
                entry[field], "platform." + str(entry.get("cost_measurement_source") or field)
            )
    return {
        "configuration": {k: v for k, v in configuration.items() if v is not None},
        **{
            key: entry.get(key)
            for key in (
                "execution_id",
                "trial_id",
                "task_id",
                "harness",
                "model",
                "run_group_id",
                "outcome",
                "reward",
                "started_at",
                "finished_at",
                "draft_revision_id",
            )
        },
        **extracted,
        "sources": [result_source, *artifacts],
    }


def report(out: Path, index: dict[str, Any], judgments: dict[str, Any]) -> dict[str, Any]:
    """An immutable report snapshot; numerical observations remain separate from judgments."""
    executions = [execution(out, e) for e in index["executions"]]
    for e in executions:
        task = index["tasks"].get(e["task_id"], {})
        e["task_name"], e["capability"] = task.get("name"), task.get("capability_label")
        e["findings"] = judgments.get(e["execution_id"], {})
    return {
        "schema": VERSION,
        "extractor_version": VERSION,
        "invented_claim_schema": ra_common.INVENTED_CLAIM_SCHEMA,
        "producer": f"run-analysis@{ra_common.plugin_version()}",
        "scope": "benchmark executions; excludes analyst usage",
        "executions": executions,
    }
