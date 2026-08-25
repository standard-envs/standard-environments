#!/usr/bin/env python3
"""Capture the immutable two-step Harbor/RewardKit fixture for ticket 106 R5a.

The public command creates a disposable uv environment, synchronizes the exact
lockfile, and re-enters this file with that environment's Python.  The child
discovers its sibling ``harbor`` executable; no caller can select a Harbor
binary.  Docker verifier requests reach only the strict local judge process.

The captured task declares two steps and, inside each step, two reward
dimensions that share one local criterion id.  That is the only shape ticket
106 R5a needs: it exercises step-scoped dimension namespacing on real Harbor
output rather than on a hand-written mapping.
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

BASE_SHA = "50a515e5ba8c854c4a9aebcae0c2d378befc339b"
FIXTURE_NAME = "harbor_multi_step_v1"
SCENARIO = "two_step"
STEPS = ("alpha", "beta")
DIMENSIONS = ("accuracy", "clarity")
SHARED_CRITERION_ID = "shared-local-criterion"
STEP_WEIGHTS = {"alpha": 2.0, "beta": 3.0}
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
    "services/worker/tests/capture_multi_step_fixture.py "
    "--output services/worker/tests/data/harbor_multi_step_v1"
)
# Every judged dimension uses one model whose scripted response is a single
# deterministic 200, so the capture cannot depend on cross-step ordering.
JUDGE_MODEL = "openai/gpt-5-nano"
EXPECTED_JUDGE_COUNTS = {"gpt-5-nano": len(STEPS) * len(DIMENSIONS)}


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
    with tempfile.TemporaryDirectory(prefix="ge-p1-106-r5a-capture-env-") as temporary:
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
        prefix="ge-p1-106-r5a-capture-run-", dir=output.parent
    ) as temporary:
        workspace = Path(temporary)
        captured = workspace / FIXTURE_NAME
        captured.mkdir()
        scenario_metadata = _capture_scenario(
            repo=repo, harbor=harbor, workspace=workspace, fixture=captured
        )
        manifest = _manifest(repo, captured, versions, scenario_metadata)
        (captured / "manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n"
        )
        os.replace(captured, output)


def _capture_scenario(
    *, repo: Path, harbor: Path, workspace: Path, fixture: Path
) -> dict[str, Any]:
    task = workspace / f"task-{SCENARIO}"
    jobs = workspace / f"jobs-{SCENARIO}"
    _write_task(task)
    env = _capture_environment()
    log_path = workspace / f"judge-{SCENARIO}.json"
    ready_path = workspace / f"judge-{SCENARIO}.ready.json"
    judge = subprocess.Popen(
        [
            sys.executable,
            str(repo / "services/worker/tests/local_openai_judge.py"),
            # The frozen judge's "recovery" script answers gpt-5-nano with one
            # deterministic 200 per request; no other model is requested here.
            "--scenario",
            "recovery",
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
    job_name = f"ticket-106-{SCENARIO}"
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
    judge.terminate()
    try:
        judge.wait(timeout=10)
    except subprocess.TimeoutExpired:
        judge.kill()
        judge.wait(timeout=5)
    if result.returncode != 0:
        raise SystemExit(
            f"Harbor {SCENARIO} capture failed ({result.returncode}):\n"
            f"{result.stdout[-4000:]}\n{result.stderr[-4000:]}"
        )
    source = jobs / job_name
    if not (source / "result.json").is_file():
        raise SystemExit(f"Harbor {SCENARIO} capture produced no job result")
    destination = fixture / SCENARIO
    try:
        metadata = _copy_harbor_artifacts(source, destination)
    except SystemExit as exc:
        raise SystemExit(
            f"{exc}\nHarbor stdout:\n{result.stdout[-4000:]}\n"
            f"Harbor stderr:\n{result.stderr[-4000:]}\n"
            f"Job result:\n{(source / 'result.json').read_text()[-4000:]}"
        ) from exc
    metadata["harbor_argv"] = _normalized_argv(command, workspace)
    judge_log = json.loads(log_path.read_text())
    _validate_judge_log(judge_log)
    metadata["judge_log"] = judge_log
    return metadata


def _write_task(task: Path) -> None:
    (task / "environment").mkdir(parents=True)
    (task / "environment/Dockerfile").write_text("FROM ubuntu:24.04\n")
    steps = "\n".join(f'[[steps]]\nname = "{step}"\n' for step in STEPS)
    (task / "task.toml").write_text(
        f"""schema_version = "1.4"

[task]
name = "ge/ticket-106-{SCENARIO}"
description = "Deterministic ticket-106 two-step criterion fixture"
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

{steps}"""
    )
    for step in STEPS:
        step_dir = task / "steps" / step
        tests = step_dir / "tests"
        tests.mkdir(parents=True)
        (step_dir / "instruction.md").write_text(
            "This deterministic fixture step intentionally requires no agent changes.\n"
        )
        (tests / "Dockerfile").write_text(
            f"FROM {VERIFIER_IMAGE}\nCOPY . /tests/\nRUN chmod 755 /tests/test.sh\n"
        )
        (tests / "test.sh").write_text(
            "#!/bin/sh\n"
            "set -eu\n"
            "mkdir -p /logs/verifier\n"
            "ge-rewardkit /tests --workspace /app "
            "--output /logs/verifier/reward.json "
            "--max-concurrent-programmatic 1 --max-concurrent-llm 1 "
            "--max-concurrent-agent 1 --judge-attempt-timeout 12\n"
        )
        for dimension in DIMENSIONS:
            rubric = tests / dimension
            rubric.mkdir()
            # `clarity` negates the same scripted judgment so the two dimensions
            # that share one criterion id also carry different values.
            negate = "\nnegate = true" if dimension == "clarity" else ""
            (rubric / "rubric.toml").write_text(
                f"""[judge]
judge = "{JUDGE_MODEL}"
mode = "batched"
timeout = 10
weight = 1.0

[[criterion]]
id = "{SHARED_CRITERION_ID}"
name = "shared_local_criterion"
description = "The {step} {dimension} dimension scores the shared local id."
weight = {STEP_WEIGHTS[step]}{negate}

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
    trial_destination.mkdir(parents=True)
    for relative in ("config.json", "result.json", "lock.json", "trial.log"):
        shutil.copyfile(trial_source / relative, trial_destination / relative)
    step_sidecars: dict[str, list[str]] = {}
    for step in STEPS:
        verifier_source = trial_source / "steps" / step / "verifier"
        verifier_destination = trial_destination / "steps" / step / "verifier"
        verifier_destination.mkdir(parents=True)
        present: list[str] = []
        for name in ("reward.json", "reward-details.json", "reward-errors.json"):
            artifact = verifier_source / name
            if not artifact.is_file():
                raise SystemExit(f"step {step} is missing {name}")
            shutil.copyfile(artifact, verifier_destination / name)
            present.append(name)
        stdout = verifier_source / "test-stdout.txt"
        if not stdout.is_file():
            raise SystemExit(f"step {step} has no verifier stdout")
        shutil.copyfile(stdout, verifier_destination / stdout.name)
        step_sidecars[step] = present
    if (trial_source / "verifier").exists():
        raise SystemExit("multi-step trial unexpectedly kept a root verifier dir")
    agent_files: list[str] = []
    for agent_source in sorted(trial_source.glob("steps/*/agent")):
        step = agent_source.parent.name
        for path in sorted(agent_source.rglob("*")):
            if path.is_symlink() or not path.is_file():
                raise SystemExit(f"unsupported agent artifact: {path}")
            relative = path.relative_to(agent_source)
            target = trial_destination / "steps" / step / "agent" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
            agent_files.append(f"{step}/{relative.as_posix()}")
    lock = json.loads((source / "lock.json").read_text())
    metadata = {
        "harbor_job_id": result["id"],
        "trial_id": trial["id"],
        "trial_name": trial_name,
        "task_digest": lock["trials"][0]["task"]["digest"],
        "step_names": [step["step_name"] for step in trial["step_results"]],
        "step_sidecars": step_sidecars,
        "agent_files": agent_files,
    }
    _validate_captured_trial(destination, metadata)
    return metadata


def _validate_captured_trial(destination: Path, metadata: dict[str, Any]) -> None:
    trial = destination / metadata["trial_name"]
    result = json.loads((trial / "result.json").read_text())
    if metadata["step_names"] != list(STEPS):
        raise SystemExit(f"captured step order drift: {metadata['step_names']}")
    if not (trial / "trial.log").read_text().strip():
        raise SystemExit("captured trial.log is empty")
    # A multi-step trial reports its agent outcome per step; the trial-level
    # `agent_result` stays null by construction.
    if result["agent_info"]["name"] != "nop" or any(
        step["agent_result"] is None for step in result["step_results"]
    ):
        raise SystemExit("capture did not preserve the nop agent boundary")
    if metadata["agent_files"]:
        raise SystemExit("nop unexpectedly produced an agent trajectory artifact")
    for step in STEPS:
        details = json.loads(
            (trial / "steps" / step / "verifier/reward-details.json").read_text()
        )
        if set(details) != set(DIMENSIONS):
            raise SystemExit(f"step {step} dimension drift: {sorted(details)}")
        for dimension in DIMENSIONS:
            ids = [item["id"] for item in details[dimension]["criteria"]]
            if ids != [SHARED_CRITERION_ID]:
                raise SystemExit(f"step {step}/{dimension} criterion drift: {ids}")
    for path in trial.rglob("*"):
        if path.is_file() and b"sk-local-ticket-106-capture" in path.read_bytes():
            raise SystemExit(f"capture leaked local judge credential into {path}")


def _manifest(
    repo: Path,
    fixture: Path,
    versions: dict[str, str],
    scenario: dict[str, Any],
) -> dict[str, Any]:
    sources = {
        relative: _sha256(repo / relative)
        for relative in (
            "uv.lock",
            "services/worker/tests/capture_multi_step_fixture.py",
            "services/worker/tests/local_openai_judge.py",
        )
    }
    artifacts = {
        path.relative_to(fixture).as_posix(): _sha256(path)
        for path in sorted(fixture.rglob("*"))
        if path.is_file()
    }
    judge_configuration = {
        "endpoint": "/v1/chat/completions",
        "steady": [200],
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
        "model_identifiers": [JUDGE_MODEL],
        "shared_criterion_id": SHARED_CRITERION_ID,
        "step_names": list(STEPS),
        "dimension_names": list(DIMENSIONS),
        "source_sha256": sources,
        "judge_configuration": judge_configuration,
        "judge_configuration_sha256": hashlib.sha256(
            _json_bytes(judge_configuration)
        ).hexdigest(),
        "scenarios": {SCENARIO: scenario},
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


def _validate_judge_log(log: dict[str, Any]) -> None:
    if any(event.get("unexpected") is not None for event in log["events"]):
        raise SystemExit(f"unexpected judge request in {SCENARIO}: {log}")
    if log["counts"] != EXPECTED_JUDGE_COUNTS:
        raise SystemExit(f"judge request count drift in {SCENARIO}: {log['counts']}")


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
    return (
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    ).encode()


if __name__ == "__main__":
    main()
