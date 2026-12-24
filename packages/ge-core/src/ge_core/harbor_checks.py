"""Harbor checks: the steps that follow nop and oracle, and the report card's lines.

One gate job runs nop then oracle; its supervisor then runs this module's tail on the
same machine (analyze, check, lint) and writes `REPORT_FILE` beside Harbor's result.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import signal
import sys
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ge_core.models.task import RUNG_TARGETS, GateRung

#: GE's key in a gate job's Harbor config; the supervisor pops it before Harbor reads.
CHECKS_CONFIG_KEY = "ge_harbor_checks"
#: The tail's report, beside the Harbor job's `result.json`; ingest reads only folders.
REPORT_FILE = "harbor-checks.json"
#: Where analyze and check write their own Harbor jobs, under the supervisor's cwd.
CHECKS_JOBS_DIR = "harbor-checks"
REPORT_VERSION = 1

#: The card's lines in the order they run; numbers are positions in this tuple.
STEPS: tuple[tuple[str, str], ...] = (
    ("nop", "No-op"),
    ("oracle", "Oracle"),
    ("analyze", "Analyze"),
    ("check", "Check"),
    ("lint", "Lint"),
)


def checks_config(
    agent: str, model: str, kwargs: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """The `CHECKS_CONFIG_KEY` value a Harbor-checks job carries: the presser's picked
    CLI and model, and its admitted launch options as Harbor agent kwargs."""
    return {"agent": agent, "model": model, "kwargs": dict(kwargs or {})}


def _ran(body: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """Run one step; an exception becomes its error and later steps still run."""
    try:
        return {"status": "ran", **body()}
    except Exception as exc:  # noqa: BLE001 -- every step runs and reports its own failure
        return {"status": "error", "error": f"{type(exc).__name__}: {exc}"[:2000]}


def _analyze(
    trials_dir: Path,
    jobs_dir: Path,
    agent: str,
    model: str,
    env: dict[str, str],
    kwargs: dict[str, Any],
) -> dict[str, Any]:
    """`harbor analyze` on every trial of the nop/oracle job."""
    from harbor.analyze.analyzer import run_analyze

    report, _ = asyncio.run(
        run_analyze(
            trials_dir,
            agent=agent,
            model=model,
            job_name="analyze",
            jobs_dir=jobs_dir,
            agent_kwargs=kwargs,
            agent_env=env,
            quiet=True,
        )
    )
    return {
        "results": [
            {
                **result.model_dump(mode="json"),
                "agent": _trial_agent(trials_dir, result),
            }
            for result in report.results
        ]
    }


def _trial_agent(trials_dir: Path, result: Any) -> str | None:
    """The agent a trial ran, read from its Harbor config; folders are digest-named."""
    try:
        config = json.loads(
            (trials_dir / result.trial_name / "config.json").read_text()
        )
        name = config["agent"]["name"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return name if isinstance(name, str) else None


def _check(
    task_dir: Path,
    jobs_dir: Path,
    agent: str,
    model: str,
    env: dict[str, str],
    kwargs: dict[str, Any],
) -> dict[str, Any]:
    """`harbor check` on the task, against Harbor's default rubric."""
    from harbor.analyze.checker import run_checks

    report, _ = asyncio.run(
        run_checks(
            task_dir,
            agent=agent,
            model=model,
            job_name="check",
            jobs_dir=jobs_dir,
            agent_kwargs=kwargs,
            agent_env=env,
            quiet=True,
        )
    )
    if len(report.results) != 1:
        raise ValueError(f"check returned {len(report.results)} results for one task")
    result = report.results[0].model_dump(mode="json")
    return {
        "checks": result["checks"],
        "cost_usd": result["cost_usd"],
        "result_error": result["error"],
    }


def _lint(task_dir: Path) -> dict[str, Any]:
    """Every lint rule, ignoring the task's own `[metadata.harbor.lint]` selection."""
    from harbor.lint.runner import lint_task

    root = task_dir.resolve()
    findings = []
    for finding in lint_task(root):
        row = finding.model_dump(mode="json")
        path = Path(row["path"])
        row["path"] = (
            str(path.relative_to(root)) if path.is_relative_to(root) else path.name
        )
        findings.append(row)
    return {"findings": findings}


def run_tail(
    *,
    task_dir: Path,
    trials_dir: Path,
    jobs_dir: Path,
    agent: str,
    model: str,
    agent_env: dict[str, str],
    agent_kwargs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Analyze, check and lint in order; each records its own outcome."""
    kwargs = dict(agent_kwargs or {})
    return {
        "version": REPORT_VERSION,
        "agent": agent,
        "model": model,
        "steps": {
            "analyze": _ran(
                lambda: _analyze(trials_dir, jobs_dir, agent, model, agent_env, kwargs)
            ),
            "check": _ran(
                lambda: _check(task_dir, jobs_dir, agent, model, agent_env, kwargs)
            ),
            "lint": _ran(lambda: _lint(task_dir)),
        },
    }


@dataclass(frozen=True, slots=True)
class LineItem:
    """One numbered line of the report card."""

    number: int
    step: str
    label: str
    #: None while the run has not reached this step.
    passed: bool | None
    result: str


@dataclass(frozen=True, slots=True)
class RungScore:
    """A nop or oracle trial as the gate read it: NULL reward means void."""

    reward: float | None
    exceptions: int | None


def _rung_line(rung: GateRung, score: RungScore | None) -> tuple[bool | None, str]:
    """Pass at the rung's target reward with no exception."""
    if score is None:
        return None, "pending"
    if score.reward is None:
        return False, "void" if score.exceptions else "did not run"
    passed = score.exceptions == 0 and score.reward == RUNG_TARGETS[rung]
    shown = f"{score.reward:.2f}"
    # Two places unless they would round a miss onto the target: then every digit.
    if score.reward != RUNG_TARGETS[rung] and float(shown) == RUNG_TARGETS[rung]:
        shown = repr(score.reward)
    if score.exceptions:
        shown += f", {score.exceptions} exception{'s' if score.exceptions > 1 else ''}"
    return passed, shown


def _outcomes(checks: Mapping[str, Any]) -> list[str]:
    """Each criterion's outcome; an entry that is not an object counts as a fail."""
    # Every entry has an `outcome` in a mapping (review finding): Harbor validates check
    # and analyze results against `QualityCheckModel`, where it is required, before
    # this tail dumps them, and `AnalyzeReportResult.checks` is a dict of those.
    return [
        str(check.get("outcome")) if isinstance(check, dict) else "fail"
        for check in checks.values()
    ]


def _analyze_line(step: Mapping[str, Any]) -> tuple[bool, str]:
    """Pass when every trial was analyzed and none failed a criterion."""
    # Review finding shown invalid: Harbor validates each analysis against a model
    # whose criteria are all required, so `checks` is empty only beside an `error`, and
    # a trial that never ran fails its own nop or oracle line before this one counts.
    results = step.get("results") or []
    if not results:
        return False, "no trial analyzed"
    flagged = [
        str(result.get("trial_name") or "trial")
        for result in results
        if result.get("error") or "fail" in _outcomes(result.get("checks") or {})
    ]
    if flagged:
        return False, f"flagged: {', '.join(flagged)}"
    return True, f"{len(results)} trials, none flagged"


def _check_line(step: Mapping[str, Any]) -> tuple[bool, str]:
    """Pass when no criterion fails; `not_applicable` is not a fail."""
    outcomes = _outcomes(step.get("checks") or {})
    if step.get("result_error") or not outcomes:
        return False, "no result"
    held = sum(outcome != "fail" for outcome in outcomes)
    return held == len(outcomes), f"{held}/{len(outcomes)}"


def _lint_line(step: Mapping[str, Any]) -> tuple[bool, str]:
    """Pass with zero findings."""
    count = len(step.get("findings") or [])
    return count == 0, "no findings" if count == 0 else f"{count} findings"


def line_items(
    report: Mapping[str, Any] | None,
    *,
    nop: RungScore | None,
    oracle: RungScore | None,
) -> list[LineItem]:
    """The card: one line per step, each judged by its own rule."""
    steps = (report or {}).get("steps") or {}
    judged: dict[str, tuple[bool | None, str]] = {
        "nop": _rung_line(GateRung.NOP, nop),
        "oracle": _rung_line(GateRung.ORACLE, oracle),
    }
    for name, judge in (
        ("analyze", _analyze_line),
        ("check", _check_line),
        ("lint", _lint_line),
    ):
        step = steps.get(name)
        if report is None:
            judged[name] = (None, "pending")
        elif not isinstance(step, dict) or step.get("status") != "ran":
            error = step.get("error") if isinstance(step, dict) else None
            judged[name] = (False, f"not run: {error}" if error else "not run")
        else:
            judged[name] = judge(step)
    return [
        LineItem(number, name, label, *judged[name])
        for number, (name, label) in enumerate(STEPS, start=1)
    ]


def all_passed(items: list[LineItem]) -> bool:
    """Whether the card greys its button out: every line passed."""
    return all(item.passed is True for item in items)


def line_item_dicts(items: list[LineItem]) -> list[dict[str, Any]]:
    """The card's lines as plain mappings for an API response."""
    return [asdict(item) for item in items]


def _interrupt(_signum: int, _frame: object) -> None:
    """Stop as `harbor run` does, so the running Harbor job removes its containers."""
    raise KeyboardInterrupt


def main(argv: list[str] | None = None) -> int:
    """Run the tail; the agent's env arrives on stdin, never argv or disk."""
    signal.signal(signal.SIGTERM, _interrupt)
    parser = argparse.ArgumentParser()
    parser.add_argument("--task", type=Path, required=True)
    parser.add_argument("--trials", type=Path, required=True)
    parser.add_argument("--jobs-dir", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--agent", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--agent-kwargs", default="{}")
    args = parser.parse_args(argv)
    kwargs = json.loads(args.agent_kwargs)
    if not isinstance(kwargs, dict):
        raise SystemExit("agent kwargs must be a JSON object")
    env = json.loads(sys.stdin.read() or "{}")
    if not isinstance(env, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in env.items()
    ):
        raise SystemExit("agent env must be a JSON object of strings")
    report = run_tail(
        task_dir=args.task,
        trials_dir=args.trials,
        jobs_dir=args.jobs_dir,
        agent=args.agent,
        model=args.model,
        agent_env=env,
        agent_kwargs=kwargs,
    )
    staged = args.report.with_name(f".{args.report.name}.tmp")
    staged.write_text(json.dumps(report, sort_keys=True))
    staged.replace(args.report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
