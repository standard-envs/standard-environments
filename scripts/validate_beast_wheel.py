#!/usr/bin/env python3
"""Score a Beast RewardKit wheel by executable capability, not provenance.

The offline score executes the wheel in a child interpreter and answers the
questions Standard Environments actually depends on: can RewardKit import, are
the supported judge backends registered, can an agent judge carry a reference,
and does the AGY backend build and parse the measured command shapes?

An authenticated AGY call is a separate 20-point check. It is deliberately not
run by default, so an 80%-coverage offline report cannot claim that grading was
proven live.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import asdict, dataclass
from email.parser import BytesParser
from pathlib import Path
from typing import Any

TOTAL_WEIGHT = 100
OFFLINE_CHECKS = (
    ("wheel_archive", 5),
    ("rewardkit_import", 10),
    ("judge_registry", 15),
    ("agent_reference", 15),
    ("agy_command", 20),
    ("agy_result_parser", 15),
)
LIVE_CHECK = ("agy_live", 20)


@dataclass(frozen=True)
class Check:
    name: str
    weight: int
    state: str
    detail: str


PROBE_SOURCE = r"""
import json
import os
import subprocess
import tempfile
from pathlib import Path

result = {}


def write_result():
    Path(os.environ["GE_WHEEL_PROBE_RESULT"]).write_text(json.dumps(result))


try:
    from rewardkit.agents import get_agent, known_agents
    from rewardkit.models import AgentJudge
except Exception as exc:
    result["rewardkit_import"] = [False, f"{type(exc).__name__}: {exc}"]
    write_result()
    raise SystemExit(0)

result["rewardkit_import"] = [True, "rewardkit imports"]
registered = sorted(known_agents())
required = {"agy", "claude-code", "codex"}
result["judge_registry"] = [
    required <= set(registered),
    "registered=" + ",".join(registered),
]
result["agent_reference"] = [
    "reference" in AgentJudge.model_fields,
    "AgentJudge.reference "
    + ("available" if "reference" in AgentJudge.model_fields else "missing"),
]

backend = None
try:
    os.environ["AGY_MODEL_EFFORT"] = "low"
    backend = get_agent("agy")
    with tempfile.TemporaryDirectory(prefix="ge-wheel-probe-") as workspace:
        command = backend.build_command(
            "Return the requested JSON.",
            {"type": "object"},
            cwd=workspace,
        )
        model_args = backend.model_args("gemini-3.7-flash-low")
        required_flags = {
            "--dangerously-skip-permissions",
            "--add-dir",
            "--output-format",
            "--json-schema",
            "--effort",
            "--print",
        }
        command_ok = (
            command[0] == "agy"
            and required_flags <= set(command)
            and command[command.index("--effort") + 1] == "low"
            and model_args == ["--model", "gemini-3.7-flash-low"]
        )
        result["agy_command"] = [command_ok, "command=" + repr(command + model_args)]
except Exception as exc:
    result["agy_command"] = [False, f"{type(exc).__name__}: {exc}"]
finally:
    if backend is not None:
        backend.cleanup()

backend = None
try:
    backend = get_agent("agy")
    raw = json.dumps(
        {
            "status": "SUCCESS",
            "structured_output": {"score": "yes", "reasoning": "probe"},
        }
    )
    parsed = json.loads(backend.parse_output(raw))
    result["agy_result_parser"] = [
        parsed == {"score": "yes", "reasoning": "probe"},
        "parsed=" + repr(parsed),
    ]
except Exception as exc:
    result["agy_result_parser"] = [False, f"{type(exc).__name__}: {exc}"]
finally:
    if backend is not None:
        backend.cleanup()

live_model = os.environ.get("GE_WHEEL_LIVE_AGY_MODEL")
if live_model:
    # Preserve proven offline capability if the parent watchdog interrupts only
    # the optional live validation envelope.
    write_result()
    backend = None
    try:
        live_effort = os.environ.get("GE_WHEEL_LIVE_AGY_EFFORT")
        if live_effort:
            os.environ["AGY_MODEL_EFFORT"] = live_effort
        else:
            os.environ.pop("AGY_MODEL_EFFORT", None)
        backend = get_agent("agy")
        schema = {
            "type": "object",
            "properties": {
                "score": {"type": "string", "enum": ["yes", "no"]},
                "reasoning": {"type": "string"},
            },
            "required": ["score", "reasoning"],
        }
        with tempfile.TemporaryDirectory(prefix="ge-wheel-live-") as workspace:
            command = backend.build_command(
                "Return score yes with a short live-probe explanation.",
                schema,
                cwd=workspace,
            )
            command.extend(backend.model_args(live_model))
            completed = subprocess.run(
                command,
                cwd=workspace,
                capture_output=True,
                text=True,
                timeout=float(os.environ["GE_WHEEL_LIVE_AGY_TIMEOUT"]),
            )
        if completed.returncode != 0:
            detail = completed.stderr.strip() or completed.stdout.strip()
            raise RuntimeError(
                f"agy exited {completed.returncode}: {detail[:500]}"
            )
        parsed = json.loads(backend.parse_output(completed.stdout))
        passed = parsed.get("score") == "yes" and bool(parsed.get("reasoning"))
        result["agy_live"] = [passed, "result=" + repr(parsed)]
    except Exception as exc:
        result["agy_live"] = [False, f"{type(exc).__name__}: {exc}"]
    finally:
        if backend is not None:
            backend.cleanup()

write_result()
"""


def _normalise_distribution(name: str) -> str:
    return name.lower().replace("_", "-").replace(".", "-")


def _archive_check(wheel: Path) -> tuple[Check, str | None]:
    try:
        with zipfile.ZipFile(wheel) as archive:
            metadata_paths = [
                name
                for name in archive.namelist()
                if name.endswith(".dist-info/METADATA")
            ]
            if len(metadata_paths) != 1:
                raise ValueError(
                    f"expected one dist-info/METADATA, found {len(metadata_paths)}"
                )
            metadata = BytesParser().parsebytes(archive.read(metadata_paths[0]))
            distribution = _normalise_distribution(metadata.get("Name", ""))
            if distribution != "harbor-rewardkit":
                raise ValueError(f"wheel distribution is {distribution or 'unnamed'}")
            version = metadata.get("Version", "unknown")
        return (
            Check("wheel_archive", 5, "passed", f"harbor-rewardkit {version}"),
            version,
        )
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        return Check("wheel_archive", 5, "failed", str(exc)), None


def _offline_probe(
    wheel: Path,
    *,
    install_timeout: float,
    live_agy_model: str | None,
    live_agy_effort: str | None,
    live_agy_timeout: float,
) -> dict[str, tuple[bool, str]]:
    with tempfile.TemporaryDirectory(prefix="ge-beast-wheel-") as directory:
        installed = Path(directory)
        uv = shutil.which("uv")
        if uv is None:
            return {"rewardkit_import": (False, "wheel install failed: uv missing")}
        try:
            installation = subprocess.run(
                [
                    uv,
                    "pip",
                    "install",
                    "--target",
                    str(installed),
                    str(wheel),
                ],
                capture_output=True,
                text=True,
                timeout=install_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return {
                "rewardkit_import": (
                    False,
                    f"wheel install timed out after {install_timeout:g}s",
                )
            }
        if installation.returncode != 0:
            detail = installation.stderr.strip() or installation.stdout.strip()
            return {
                "rewardkit_import": (
                    False,
                    f"wheel install failed: {detail[:1000]}",
                )
            }
        environment = os.environ.copy()
        environment["PYTHONPATH"] = str(installed)
        environment["PYTHONNOUSERSITE"] = "1"
        result_path = installed / "probe-result.json"
        environment["GE_WHEEL_PROBE_RESULT"] = str(result_path)
        if live_agy_model:
            environment["GE_WHEEL_LIVE_AGY_MODEL"] = live_agy_model
            environment["GE_WHEEL_LIVE_AGY_TIMEOUT"] = str(live_agy_timeout)
            if live_agy_effort:
                environment["GE_WHEEL_LIVE_AGY_EFFORT"] = live_agy_effort
        probe_timeout = live_agy_timeout + 5 if live_agy_model else 30
        try:
            completed = subprocess.run(
                [sys.executable, "-c", PROBE_SOURCE],
                cwd=installed,
                env=environment,
                capture_output=True,
                text=True,
                timeout=probe_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            try:
                checkpoint = json.loads(result_path.read_text())
            except (OSError, json.JSONDecodeError):
                checkpoint = None
            if isinstance(checkpoint, dict) and live_agy_model:
                checkpoint["agy_live"] = [
                    False,
                    f"live capability probe timed out after {probe_timeout:g}s",
                ]
                return {
                    name: (bool(outcome[0]), str(outcome[1]))
                    for name, outcome in checkpoint.items()
                    if isinstance(outcome, list) and len(outcome) == 2
                }
            return {
                "rewardkit_import": (
                    False,
                    f"wheel capability probe timed out after {probe_timeout:g}s",
                )
            }
        try:
            result_text = result_path.read_text()
        except OSError:
            result_text = None
    if completed.returncode != 0:
        return {
            "rewardkit_import": (
                False,
                completed.stderr.strip() or f"probe exited {completed.returncode}",
            )
        }
    try:
        raw = json.loads(result_text) if result_text is not None else None
        if not isinstance(raw, dict):
            raise ValueError("probe did not write a JSON object")
    except ValueError as exc:
        detail = completed.stderr.strip() or completed.stdout.strip()
        suffix = f"; output: {detail[:1000]}" if detail else ""
        return {"rewardkit_import": (False, f"probe result unavailable: {exc}{suffix}")}
    return {
        name: (bool(outcome[0]), str(outcome[1]))
        for name, outcome in raw.items()
        if isinstance(outcome, list) and len(outcome) == 2
    }


def _report(
    wheel: Path,
    *,
    install_timeout: float,
    live_agy_model: str | None,
    live_agy_effort: str | None,
    live_agy_timeout: float,
) -> tuple[dict[str, Any], int]:
    archive, version = _archive_check(wheel)
    checks = [archive]
    outcomes: dict[str, tuple[bool, str]] = {}
    if archive.state == "passed":
        outcomes = _offline_probe(
            wheel,
            install_timeout=install_timeout,
            live_agy_model=live_agy_model,
            live_agy_effort=live_agy_effort,
            live_agy_timeout=live_agy_timeout,
        )

    for name, weight in OFFLINE_CHECKS[1:]:
        outcome = outcomes.get(name)
        if outcome is None:
            checks.append(Check(name, weight, "not_run", "blocked by prior failure"))
        else:
            passed, detail = outcome
            checks.append(Check(name, weight, "passed" if passed else "failed", detail))
    live_outcome = outcomes.get(LIVE_CHECK[0])
    if live_outcome is None:
        live_detail = (
            "blocked by prior failure"
            if live_agy_model
            else "no live AGY model requested"
        )
        checks.append(Check(*LIVE_CHECK, "not_run", live_detail))
    else:
        live_passed, live_detail = live_outcome
        checks.append(
            Check(
                *LIVE_CHECK,
                "passed" if live_passed else "failed",
                live_detail,
            )
        )

    executed = [check for check in checks if check.state != "not_run"]
    passed_weight = sum(check.weight for check in executed if check.state == "passed")
    executed_weight = sum(check.weight for check in executed)
    offline_failed = any(
        check.state == "failed" and check.name != LIVE_CHECK[0] for check in checks
    )
    live_failed = any(
        check.state == "failed" and check.name == LIVE_CHECK[0] for check in checks
    )
    live_passed = any(
        check.state == "passed" and check.name == LIVE_CHECK[0] for check in checks
    )
    status = (
        "rejected"
        if offline_failed
        else "live_validated"
        if live_passed
        else "compatible"
    )
    report: dict[str, Any] = {
        "schema_version": "beast-wheel-validation-v1",
        "wheel": str(wheel),
        "version": version,
        "live_agy_model": live_agy_model,
        "live_agy_effort": live_agy_effort,
        "live_validation": next(
            check.state for check in checks if check.name == LIVE_CHECK[0]
        ),
        "status": status,
        "capability_score": round(100 * passed_weight / executed_weight, 1),
        "validation_coverage": round(100 * executed_weight / TOTAL_WEIGHT, 1),
        "checks": [asdict(check) for check in checks],
    }
    return report, 2 if offline_failed else 3 if live_failed else 0


def _human(report: dict[str, Any]) -> str:
    lines = [
        f"{report['status']}: capability {report['capability_score']:.1f}% "
        f"at {report['validation_coverage']:.1f}% coverage",
    ]
    for check in report["checks"]:
        lines.append(
            f"  {check['state']:>7}  {check['weight']:>2}  "
            f"{check['name']}: {check['detail']}"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument(
        "--live-agy-model",
        help="explicit model for one authenticated AGY structured-output call",
    )
    parser.add_argument(
        "--live-agy-effort",
        choices=("low", "medium", "high"),
        help="explicit effort when the selected AGY model accepts one",
    )
    parser.add_argument("--live-agy-timeout", type=float, default=180.0)
    parser.add_argument(
        "--install-timeout",
        type=float,
        default=180.0,
        help="seconds allowed for fresh wheel and dependency installation",
    )
    args = parser.parse_args(argv)
    if args.live_agy_effort and not args.live_agy_model:
        parser.error("--live-agy-effort requires --live-agy-model")
    if args.live_agy_timeout <= 0:
        parser.error("--live-agy-timeout must be positive")
    if args.install_timeout <= 0:
        parser.error("--install-timeout must be positive")

    report, exit_code = _report(
        args.wheel.resolve(),
        install_timeout=args.install_timeout,
        live_agy_model=args.live_agy_model,
        live_agy_effort=args.live_agy_effort,
        live_agy_timeout=args.live_agy_timeout,
    )
    if args.as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(_human(report))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
