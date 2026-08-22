#!/usr/bin/env python3
"""Capture immutable Harbor/RewardKit criterion fixtures for ticket 106.

The public command creates a disposable uv environment, synchronizes the exact
lockfile, and re-enters this file with that environment's Python.  The child
discovers its sibling ``harbor`` executable; no caller can select a Harbor
binary.  Docker verifier requests reach only the strict local judge process.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from uuid import UUID

from reference_receipt_stager import (
    ReferenceRunBinding,
    hmac_test_vector,
    stage_reference_run,
)

BASE_SHA = "f327d14c20f290c4fa50ca3f763250587904caf9"
FIXTURE_NAME = "harbor_criterion_judged_v1"
VERIFIER_IMAGE = (
    "ge-verifier@sha256:"
    "78aaef4534d6976ba3c574d3860d45b02c39ba9ae73be497ea54a18c4bb2bd56"
)
EXPECTED_VERSIONS = {
    "harbor": "0.21.0",
    "ge-criteria": "0.2.0",
    "harbor-rewardkit": "0.1.7",
    "litellm": "1.97.0",
}
CAPTURE_COMMAND = (
    "UV_CACHE_DIR=/private/tmp/ge-p1-106-capture-cache python3 "
    "services/worker/tests/capture_criterion_fixture.py "
    "--output services/worker/tests/data/harbor_criterion_judged_v1"
)
SCENARIOS = ("recovery", "terminal_error", "no_reward")


def main() -> None:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--capture-child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    repo = _repo_root()
    output = (
        (Path.cwd() / args.output).resolve()
        if not args.output.is_absolute()
        else args.output
    )
    _verify_source(repo)
    if args.capture_child:
        _capture_child(repo, output)
    else:
        _capture_in_fresh_environment(repo, output)


def _capture_in_fresh_environment(repo: Path, output: Path) -> None:
    uv = shutil.which("uv")
    if uv is None:
        raise SystemExit("uv is required for deterministic capture")
    with tempfile.TemporaryDirectory(prefix="ge-p1-106-capture-env-") as temporary:
        environment = Path(temporary) / "venv"
        env = _capture_environment()
        env["UV_PROJECT_ENVIRONMENT"] = str(environment)
        subprocess.run(
            [uv, "sync", "--frozen", "--all-extras"],
            cwd=repo,
            env=env,
            check=True,
        )
        python = environment / "bin" / "python"
        harbor = environment / "bin" / "harbor"
        if not python.is_file() or not harbor.is_file():
            raise SystemExit(
                "fresh sync did not install Python and Harbor entry points"
            )
        child_env = _capture_environment()
        child_env["GE_CAPTURE_FRESH_ENV"] = str(environment)
        subprocess.run(
            [
                str(python),
                str(Path(__file__).resolve()),
                "--capture-child",
                "--output",
                str(output),
            ],
            cwd=repo,
            env=child_env,
            check=True,
        )


def _capture_child(repo: Path, output: Path) -> None:
    fresh = os.environ.get("GE_CAPTURE_FRESH_ENV")
    if not fresh or Path(sys.prefix).resolve() != Path(fresh).resolve():
        raise SystemExit(
            "capture child is not running in its disposable uv environment"
        )
    harbor = Path(sys.executable).parent / "harbor"
    if not harbor.is_file():
        raise SystemExit(
            "capture child could not discover its sibling Harbor executable"
        )
    versions = _installed_versions(harbor)
    if versions != EXPECTED_VERSIONS:
        raise SystemExit(f"capture dependency drift: {versions!r}")
    _verify_verifier_image()
    if output.exists():
        raise SystemExit(f"refusing to replace existing fixture directory: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(
        prefix="ge-p1-106-capture-run-", dir=output.parent
    ) as temporary:
        workspace = Path(temporary)
        captured = workspace / FIXTURE_NAME
        captured.mkdir()
        scenario_metadata: dict[str, Any] = {}
        for scenario in SCENARIOS:
            scenario_metadata[scenario] = _capture_scenario(
                repo=repo,
                harbor=harbor,
                workspace=workspace,
                fixture=captured,
                scenario=scenario,
            )
        derived = _derive_reference_envelope(captured, workspace)
        manifest = _manifest(repo, captured, versions, scenario_metadata, derived)
        (captured / "manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n"
        )
        os.replace(captured, output)


def _capture_scenario(
    *, repo: Path, harbor: Path, workspace: Path, fixture: Path, scenario: str
) -> dict[str, Any]:
    task = workspace / f"task-{scenario}"
    jobs = workspace / f"jobs-{scenario}"
    _write_task(task, scenario)
    env = _capture_environment()
    judge: subprocess.Popen[str] | None = None
    log_path = workspace / f"judge-{scenario}.json"
    ready_path = workspace / f"judge-{scenario}.ready.json"
    if scenario != "no_reward":
        judge = subprocess.Popen(
            [
                sys.executable,
                str(repo / "services/worker/tests/local_openai_judge.py"),
                "--scenario",
                scenario,
                "--ready-file",
                str(ready_path),
                "--log-file",
                str(log_path),
            ],
            cwd=repo,
            env=env,
            text=True,
        )
        ready = _wait_for_ready(ready_path, judge)
        env.update(
            {
                "OPENAI_API_KEY": "sk-local-ticket-106-capture",
                "OPENAI_API_BASE": ready["container_base_url"],
                "LITELLM_LOCAL_MODEL_COST_MAP": "true",
            }
        )
    job_name = f"ticket-106-{scenario}"
    command = [
        str(harbor),
        "run",
        "--path",
        str(task),
        "--agent",
        "nop",
        "--env",
        "docker",
        "--jobs-dir",
        str(jobs),
        "--job-name",
        job_name,
        "--n-concurrent",
        "1",
        "--max-retries",
        "0",
        "--yes",
    ]
    result = subprocess.run(
        command, cwd=workspace, env=env, text=True, capture_output=True
    )
    if judge is not None:
        judge.terminate()
        try:
            judge.wait(timeout=10)
        except subprocess.TimeoutExpired:
            judge.kill()
            judge.wait(timeout=5)
    if result.returncode != 0:
        raise SystemExit(
            f"Harbor {scenario} capture failed ({result.returncode}):\n"
            f"{result.stdout[-4000:]}\n{result.stderr[-4000:]}"
        )
    source = jobs / job_name
    if not (source / "result.json").is_file():
        raise SystemExit(f"Harbor {scenario} capture produced no job result")
    destination = fixture / scenario
    try:
        metadata = _copy_harbor_artifacts(source, destination)
    except SystemExit as exc:
        raise SystemExit(
            f"{exc}\nHarbor stdout:\n{result.stdout[-4000:]}\n"
            f"Harbor stderr:\n{result.stderr[-4000:]}\n"
            f"Job result:\n{(source / 'result.json').read_text()[-4000:]}"
        ) from exc
    metadata["harbor_argv"] = _normalized_argv(command, workspace)
    if scenario != "no_reward":
        judge_log = json.loads(log_path.read_text())
        try:
            _validate_judge_log(scenario, judge_log)
        except SystemExit as exc:
            trial = destination / metadata["trial_name"]
            diagnostics = {
                path.relative_to(destination).as_posix(): path.read_text()
                for path in sorted(trial.rglob("*.json"))
            }
            raise SystemExit(
                f"{exc}\nCaptured trial diagnostics:\n"
                f"{json.dumps(diagnostics, indent=2, sort_keys=True)[-12000:]}"
            ) from exc
        metadata["judge_log"] = judge_log
    else:
        metadata["judge_log"] = None
    return metadata


def _write_task(task: Path, scenario: str) -> None:
    tests = task / "tests"
    (task / "environment").mkdir(parents=True)
    tests.mkdir(parents=True)
    (task / "instruction.md").write_text(
        "This deterministic fixture task intentionally requires no agent changes.\n"
    )
    (task / "environment/Dockerfile").write_text("FROM ubuntu:24.04\n")
    (task / "task.toml").write_text(
        f"""schema_version = "1.3"

[task]
name = "ge/ticket-106-{scenario}"
description = "Deterministic ticket-106 criterion fixture"
authors = []
keywords = ["fixture", "criterion"]

[metadata]
difficulty = "easy"
category = "testing"
tags = ["fixture"]

[agent]
timeout_sec = 60.0

[verifier]
timeout_sec = 180.0
environment_mode = "separate"

[verifier.environment]
network_mode = "public"
build_timeout_sec = 600.0
cpus = 1
memory_mb = 2048
storage_mb = 4096
gpus = 0
mcp_servers = []

[environment]
network_mode = "public"
build_timeout_sec = 600.0
docker_image = "ubuntu:24.04"
cpus = 1
memory_mb = 512
storage_mb = 1024
gpus = 0
mcp_servers = []

[verifier.env]
OPENAI_API_KEY = "${{OPENAI_API_KEY:-}}"
OPENAI_API_BASE = "${{OPENAI_API_BASE:-}}"
LITELLM_LOCAL_MODEL_COST_MAP = "true"

[environment.env]

[solution.env]
"""
    )
    (tests / "Dockerfile").write_text(
        f"FROM {VERIFIER_IMAGE}\nCOPY . /tests/\nRUN chmod 755 /tests/test.sh\n"
    )
    if scenario == "no_reward":
        (tests / "test.sh").write_text(
            "#!/bin/sh\nset -eu\nmkdir -p /logs/verifier\nexit 0\n"
        )
        return
    (tests / "test.sh").write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        "mkdir -p /logs/verifier\n"
        "ge-rewardkit /tests --workspace /app "
        "--output /logs/verifier/reward.json "
        "--max-concurrent-programmatic 1 --max-concurrent-llm 1 "
        "--max-concurrent-agent 1 --judge-attempt-timeout 12\n"
    )
    quality = tests / ("quality" if scenario == "recovery" else "empty")
    quality.mkdir()
    if scenario == "recovery":
        (quality / "a-recovered.toml").write_text(
            """[judge]
judge = "openai/gpt-5-mini"
mode = "batched"
timeout = 10
weight = 1.0

[[criterion]]
id = "quality-recovered"
name = "recovered"
description = "The deterministic recovered criterion passes."
weight = 2.0

[[criterion]]
id = "quality-evidence"
name = "evidence"
description = "The deterministic evidence criterion passes."
weight = 1.0

[scoring]
aggregation = "weighted_mean"
"""
        )
        (quality / "b-empty-agent.toml").write_text(
            """[judge]
judge = "openai/gpt-5-mini"
mode = "individual"
timeout = 10
weight = 3.0

[[criterion]]
id = "quality-empty-agent"
name = "empty_agent"
description = "Missing agent evidence deterministically scores zero."
weight = 4.0
files = ["/app/missing-agent-output.txt"]

[scoring]
aggregation = "weighted_mean"
"""
        )
        real_zero = tests / "real_zero"
        real_zero.mkdir()
        (real_zero / "criterion-fail.toml").write_text(
            """[judge]
judge = "openai/gpt-5-nano"
mode = "batched"
timeout = 10
weight = 1.0

[[criterion]]
id = "real-zero"
name = "real_zero"
description = "The independent judge returns a genuine criterion failure."
weight = 1.0

[scoring]
aggregation = "weighted_mean"
"""
        )
    else:
        (quality / "terminal.toml").write_text(
            """[judge]
judge = "openai/gpt-5"
mode = "batched"
timeout = 10
weight = 1.0

[[criterion]]
id = "empty-terminal-error"
name = "terminal_error"
description = "The scripted judge remains unavailable."
weight = 1.0

[scoring]
aggregation = "weighted_mean"
"""
        )


def _copy_harbor_artifacts(source: Path, destination: Path) -> dict[str, Any]:
    destination.mkdir()
    result = json.loads((source / "result.json").read_text())
    trials = result.get("trial_results", [])
    if not trials:
        trials = [
            json.loads(path.read_text())
            for path in sorted(source.glob("*/result.json"))
        ]
    if len(trials) != 1:
        raise SystemExit(f"expected exactly one trial, got {len(trials)}")
    trial = trials[0]
    trial_name = trial["trial_name"]
    trial_source = source / trial_name
    for relative in ("result.json", "lock.json"):
        shutil.copyfile(source / relative, destination / relative)
    trial_destination = destination / trial_name
    verifier_destination = trial_destination / "verifier"
    verifier_destination.mkdir(parents=True)
    for relative in ("config.json", "result.json", "lock.json", "trial.log"):
        shutil.copyfile(trial_source / relative, trial_destination / relative)
    present: list[str] = []
    absent: list[str] = []
    for name in ("reward.json", "reward-details.json", "reward-errors.json"):
        artifact = trial_source / "verifier" / name
        if artifact.is_file():
            shutil.copyfile(artifact, verifier_destination / name)
            present.append(name)
        else:
            absent.append(name)
    stdout = trial_source / "verifier/test-stdout.txt"
    if not stdout.is_file():
        raise SystemExit("Harbor trial has no verifier stdout")
    shutil.copyfile(stdout, verifier_destination / stdout.name)
    agent_files: list[str] = []
    agent_source = trial_source / "agent"
    if agent_source.is_dir():
        for path in sorted(agent_source.rglob("*")):
            if not path.is_file() or path.is_symlink():
                raise SystemExit(f"unsupported agent artifact: {path}")
            relative = path.relative_to(agent_source)
            target = trial_destination / "agent" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
            agent_files.append(relative.as_posix())
    lock = json.loads((source / "lock.json").read_text())
    metadata = {
        "harbor_job_id": result["id"],
        "trial_id": trial["id"],
        "trial_name": trial_name,
        "task_digest": lock["trials"][0]["task"]["digest"],
        "present_sidecars": present,
        "absent_sidecars": absent,
        "agent_files": agent_files,
    }
    _validate_captured_trial(destination, metadata)
    return metadata


def _validate_captured_trial(destination: Path, metadata: dict[str, Any]) -> None:
    trial = destination / metadata["trial_name"]
    result = json.loads((trial / "result.json").read_text())
    if not (trial / "trial.log").read_text().strip():
        raise SystemExit("captured trial.log is empty")
    (trial / "verifier/test-stdout.txt").read_bytes()
    if result["agent_info"]["name"] != "nop" or result["agent_result"] is None:
        raise SystemExit("capture did not preserve the nop agent boundary")
    if metadata["agent_files"]:
        raise SystemExit("nop unexpectedly produced an agent trajectory artifact")
    for path in trial.rglob("*"):
        if path.is_file() and b"sk-local-ticket-106-capture" in path.read_bytes():
            raise SystemExit(f"capture leaked local judge credential into {path}")


def _derive_reference_envelope(fixture: Path, workspace: Path) -> dict[str, Any]:
    destination = workspace / "reference-stage"
    output = destination / "output"
    output.mkdir(parents=True)
    identity = output.stat()
    recovery = json.loads((fixture / "recovery/result.json").read_text())
    binding = ReferenceRunBinding(
        platform_job_id=UUID("11111111-1111-1111-1111-111111111111"),
        harbor_job_id=UUID(recovery["id"]),
        output_device=identity.st_dev,
        output_inode=identity.st_ino,
        launch_nonce=UUID("22222222-2222-2222-2222-222222222222"),
    )
    staged = stage_reference_run(
        capture=fixture / "recovery",
        destination=destination,
        binding=binding,
        hmac_key=bytes(range(32)),
    )
    derived = fixture / "reference-envelope"
    shutil.copytree(staged.runtime_state_path.parent, derived)
    return {
        "format": "ge-reference-harbor-envelope-v1",
        "scenario": "recovery",
        "platform_job_id": str(binding.platform_job_id),
        "launch_nonce": str(binding.launch_nonce),
        "hmac_test_vector": hmac_test_vector(),
    }


def _manifest(
    repo: Path,
    fixture: Path,
    versions: dict[str, str],
    scenarios: dict[str, Any],
    derived: dict[str, Any],
) -> dict[str, Any]:
    sources = {
        relative: _sha256(repo / relative)
        for relative in (
            "uv.lock",
            "services/worker/tests/capture_criterion_fixture.py",
            "services/worker/tests/local_openai_judge.py",
            "services/worker/tests/reference_receipt_stager.py",
        )
    }
    artifacts = {
        path.relative_to(fixture).as_posix(): _sha256(path)
        for path in sorted(fixture.rglob("*"))
        if path.is_file()
    }
    judge_configuration = {
        "endpoint": "/v1/chat/completions",
        "recovery": [429, 429, 200],
        "steady": [200],
        "terminal_error": [429, 429, 429],
        "unexpected_requests": "capture_failure",
    }
    return {
        "format": FIXTURE_NAME,
        "classification": "deterministic_local_judge",
        "base_sha": BASE_SHA,
        "ge_criteria_git_tree": _git(
            repo, "rev-parse", f"{BASE_SHA}:packages/ge-criteria"
        ),
        "versions": versions,
        "verifier_image": VERIFIER_IMAGE,
        "uv_lock_sha256": sources["uv.lock"],
        "capture_command": CAPTURE_COMMAND,
        "model_identifiers": [
            "openai/gpt-5-mini",
            "openai/gpt-5-nano",
            "openai/gpt-5",
        ],
        "source_sha256": sources,
        "judge_configuration": judge_configuration,
        "judge_configuration_sha256": hashlib.sha256(
            _json_bytes(judge_configuration)
        ).hexdigest(),
        "scenarios": scenarios,
        "reference_envelope": derived,
        "artifact_sha256": artifacts,
    }


def _verify_source(repo: Path) -> None:
    head = _git(repo, "rev-parse", "HEAD")
    if head != BASE_SHA:
        raise SystemExit(f"capture requires HEAD {BASE_SHA}, got {head}")
    subprocess.run(
        ["git", "diff", "--quiet", BASE_SHA, "--", "packages/ge-criteria", "uv.lock"],
        cwd=repo,
        check=True,
    )
    untracked = _git(
        repo,
        "ls-files",
        "--others",
        "--exclude-standard",
        "--",
        "packages/ge-criteria",
        "uv.lock",
    )
    if untracked:
        raise SystemExit("capture source contains untracked package or lock files")
    expected_tree = _git(repo, "rev-parse", f"{BASE_SHA}:packages/ge-criteria")
    if not expected_tree:
        raise SystemExit("could not resolve canonical ge-criteria source tree")


def _installed_versions(harbor: Path) -> dict[str, str]:
    harbor_version = subprocess.run(
        [str(harbor), "--version"], text=True, capture_output=True, check=True
    ).stdout.strip()
    if harbor_version.startswith("harbor "):
        harbor_version = harbor_version.split()[-1]
    return {
        "harbor": harbor_version,
        "ge-criteria": importlib.metadata.version("ge-criteria"),
        "harbor-rewardkit": importlib.metadata.version("harbor-rewardkit"),
        "litellm": importlib.metadata.version("litellm"),
    }


def _verify_verifier_image() -> None:
    digest = subprocess.run(
        ["docker", "image", "inspect", "ge-verifier:0.3.0", "--format", "{{.Id}}"],
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()
    if f"ge-verifier@{digest}" != VERIFIER_IMAGE:
        raise SystemExit(f"verifier image drift: {digest}")
    command = (
        "import importlib.metadata as m;"
        "print(m.version('ge-criteria'),m.version('harbor-rewardkit'),m.version('litellm'))"
    )
    versions = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "python",
            VERIFIER_IMAGE,
            "-c",
            command,
        ],
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()
    if versions != "0.2.0 0.1.7 1.97.0":
        raise SystemExit(f"verifier package drift: {versions}")


def _validate_judge_log(scenario: str, log: dict[str, Any]) -> None:
    if any(event.get("unexpected") is not None for event in log["events"]):
        raise SystemExit(f"unexpected judge request in {scenario}: {log}")
    expected = (
        {"gpt-5-mini": 3, "gpt-5-nano": 1} if scenario == "recovery" else {"gpt-5": 3}
    )
    if log["counts"] != expected:
        raise SystemExit(f"judge request count drift in {scenario}: {log['counts']}")


def _wait_for_ready(path: Path, process: subprocess.Popen[str]) -> dict[str, str]:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if path.is_file():
            return json.loads(path.read_text())
        if process.poll() is not None:
            raise SystemExit("local judge exited before publishing readiness")
        time.sleep(0.02)
    raise SystemExit("local judge did not publish readiness")


def _capture_environment() -> dict[str, str]:
    allowed = {
        "HOME",
        "PATH",
        "TMPDIR",
        "UV_CACHE_DIR",
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
    }
    env = {name: value for name, value in os.environ.items() if name in allowed}
    env.update(
        {
            "PYTHONHASHSEED": "0",
            "TZ": "UTC",
            "NO_PROXY": "127.0.0.1,localhost,host.docker.internal",
            "no_proxy": "127.0.0.1,localhost,host.docker.internal",
        }
    )
    return env


def _normalized_argv(argv: list[str], workspace: Path) -> list[str]:
    prefix = str(workspace)
    return [item.replace(prefix, "$CAPTURE_ROOT") for item in argv]


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, text=True, capture_output=True, check=True
    ).stdout.strip()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _json_bytes(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


if __name__ == "__main__":
    main()
