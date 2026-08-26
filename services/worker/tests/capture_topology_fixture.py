#!/usr/bin/env python3
"""Capture the immutable unsupported-topology Harbor fixtures for ticket 106 R6a.

The public command creates a disposable uv environment, synchronizes the exact
lockfile, and re-enters this file with that environment's Python.  The child
discovers its sibling ``harbor`` executable; no caller can select a Harbor
binary.  Verifier judge requests reach only the strict local judge process.

Two real single-step runs are captured.  Both carry the shape ticket 106 needs
for namespacing -- two reward dimensions that share one local criterion id --
and each varies exactly one topology dimension away from the single supported
one (local Docker plus one separate verifier):

``shared_verifier``
    ``[verifier] environment_mode = "shared"``, so the verifier runs inside the
    agent's own environment and Harbor records
    ``verifier_environment_mode = "shared"`` on the trial result.

``out_of_tree_environment``
    ``harbor run --env out_of_tree_environment:OutOfTreeEnvironment``, so the
    trial lock records ``environment.import_path`` and no ``environment.type``.
    See ``out_of_tree_environment.py`` for exactly what that does and does not
    prove: the declared environment is genuinely not ``docker``, while the
    backend behind it is Harbor's Docker environment because no non-Docker
    provider is reachable without a paid credential.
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

BASE_SHA = "dd839dd10c67f7f776ae8786ca63496a681b2945"
FIXTURE_NAME = "harbor_topology_v1"
SHARED_VERIFIER = "shared_verifier"
OUT_OF_TREE = "out_of_tree_environment"
SCENARIOS = (SHARED_VERIFIER, OUT_OF_TREE)
DIMENSIONS = ("accuracy", "clarity")
SHARED_CRITERION_ID = "shared-local-criterion"
DIMENSION_WEIGHTS = {"accuracy": 2.0, "clarity": 3.0}
ENVIRONMENT_IMPORT_PATH = "out_of_tree_environment:OutOfTreeEnvironment"
AGENT_IMAGE = "ubuntu:24.04"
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
    "services/worker/tests/capture_topology_fixture.py "
    "--output services/worker/tests/data/harbor_topology_v1"
)
# Every judged dimension uses one model whose scripted response is a single
# deterministic 200, so neither capture can depend on cross-dimension ordering.
JUDGE_MODEL = "openai/gpt-5-nano"
EXPECTED_JUDGE_COUNTS = {"gpt-5-nano": len(DIMENSIONS)}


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
    with tempfile.TemporaryDirectory(prefix="ge-p1-106-r6a-capture-env-") as temporary:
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
        prefix="ge-p1-106-r6a-capture-run-", dir=output.parent
    ) as temporary:
        workspace = Path(temporary)
        captured = workspace / FIXTURE_NAME
        captured.mkdir()
        scenario_metadata = {
            scenario: _capture_scenario(
                repo=repo,
                harbor=harbor,
                workspace=workspace,
                fixture=captured,
                scenario=scenario,
            )
            for scenario in SCENARIOS
        }
        manifest = _manifest(repo, captured, versions, scenario_metadata)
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
    env["PYTHONPATH"] = str(repo / "services/worker/tests")
    log_path = workspace / f"judge-{scenario}.json"
    ready_path = workspace / f"judge-{scenario}.ready.json"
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
    job_name = f"ticket-106-{scenario}"
    command = [
        str(harbor),
        "run",
        "--path",
        str(task),
        "--agent",
        "nop",
        "--env",
        ENVIRONMENT_IMPORT_PATH if scenario == OUT_OF_TREE else "docker",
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
            f"Harbor {scenario} capture failed ({result.returncode}):\n"
            f"{result.stdout[-4000:]}\n{result.stderr[-4000:]}"
        )
    source = jobs / job_name
    if not (source / "result.json").is_file():
        raise SystemExit(f"Harbor {scenario} capture produced no job result")
    destination = fixture / scenario
    try:
        metadata = _copy_harbor_artifacts(source, destination, scenario)
    except SystemExit as exc:
        raise SystemExit(
            f"{exc}\nHarbor stdout:\n{result.stdout[-4000:]}\n"
            f"Harbor stderr:\n{result.stderr[-4000:]}\n"
            f"Job result:\n{(source / 'result.json').read_text()[-4000:]}"
        ) from exc
    metadata["harbor_argv"] = _normalized_argv(command, workspace)
    judge_log = json.loads(log_path.read_text())
    _validate_judge_log(judge_log, scenario)
    metadata["judge_log"] = judge_log
    return metadata


def _write_task(task: Path, scenario: str) -> None:
    shared = scenario == SHARED_VERIFIER
    # A shared verifier runs inside the agent's own environment, so that
    # environment is the one that has to carry the RewardKit toolchain.
    (task / "environment").mkdir(parents=True)
    (task / "environment/Dockerfile").write_text(
        f"FROM {VERIFIER_IMAGE if shared else AGENT_IMAGE}\n"
    )
    verifier_section = (
        '\nenvironment_mode = "shared"\n'
        if shared
        else '\nenvironment_mode = "separate"\n\n'
        "[verifier.environment]\n"
        'network_mode = "public"\n'
        "build_timeout_sec = 600.0\n"
        "cpus = 1\n"
        "memory_mb = 2048\n"
        "storage_mb = 4096\n"
        "gpus = 0\n"
        "mcp_servers = []\n"
    )
    (task / "task.toml").write_text(
        f"""schema_version = "1.4"

[task]
name = "ge/ticket-106-{scenario}"
description = "Deterministic ticket-106 unsupported-topology criterion fixture"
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
{verifier_section}
[environment]
network_mode = "public"
build_timeout_sec = 600.0
cpus = 1
memory_mb = 2048
storage_mb = 4096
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
    (task / "instruction.md").write_text(
        "This deterministic fixture intentionally requires no agent changes.\n"
    )
    tests = task / "tests"
    tests.mkdir()
    if not shared:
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
        # `clarity` negates the same scripted judgment, so the two dimensions
        # that share one criterion id also carry different values and weights.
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
description = "The {dimension} dimension scores the shared local id."
weight = {DIMENSION_WEIGHTS[dimension]}{negate}

[scoring]
aggregation = "weighted_mean"
"""
        )


def _copy_harbor_artifacts(
    source: Path, destination: Path, scenario: str
) -> dict[str, Any]:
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
    verifier_source = trial_source / "verifier"
    verifier_destination = trial_destination / "verifier"
    verifier_destination.mkdir(parents=True)
    sidecars: list[str] = []
    for name in ("reward.json", "reward-details.json", "reward-errors.json"):
        artifact = verifier_source / name
        if not artifact.is_file():
            raise SystemExit(f"{scenario} is missing {name}")
        shutil.copyfile(artifact, verifier_destination / name)
        sidecars.append(name)
    stdout = verifier_source / "test-stdout.txt"
    if not stdout.is_file():
        raise SystemExit(f"{scenario} has no verifier stdout")
    shutil.copyfile(stdout, verifier_destination / stdout.name)
    agent_files: list[str] = []
    agent_source = trial_source / "agent"
    if agent_source.is_dir():
        for path in sorted(agent_source.rglob("*")):
            if path.is_symlink() or not path.is_file():
                raise SystemExit(f"unsupported agent artifact: {path}")
            relative = path.relative_to(agent_source)
            target = trial_destination / "agent" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
            agent_files.append(relative.as_posix())
    lock = json.loads((source / "lock.json").read_text())
    trial_lock = json.loads((trial_source / "lock.json").read_text())
    metadata = {
        "harbor_job_id": result["id"],
        "trial_id": trial["id"],
        "trial_name": trial_name,
        "task_digest": lock["trials"][0]["task"]["digest"],
        "sidecars": sidecars,
        "agent_files": agent_files,
        # The two bytes the platform actually classifies a topology from.
        "recorded_environment_type": trial_lock["environment"].get("type"),
        "recorded_environment_import_path": trial_lock["environment"].get(
            "import_path"
        ),
        "recorded_verifier_environment_mode": trial.get("verifier_environment_mode"),
        "recorded_lock_verifier": trial_lock.get("verifier"),
    }
    _validate_captured_trial(destination, metadata, scenario)
    return metadata


def _validate_captured_trial(
    destination: Path, metadata: dict[str, Any], scenario: str
) -> None:
    trial = destination / metadata["trial_name"]
    result = json.loads((trial / "result.json").read_text())
    if result.get("step_results"):
        raise SystemExit(f"{scenario} unexpectedly captured a multi-step trial")
    if not (trial / "trial.log").read_text().strip():
        raise SystemExit("captured trial.log is empty")
    if result["agent_info"]["name"] != "nop" or result["agent_result"] is None:
        raise SystemExit("capture did not preserve the nop agent boundary")
    if metadata["agent_files"]:
        raise SystemExit("nop unexpectedly produced an agent trajectory artifact")
    if scenario == SHARED_VERIFIER:
        if metadata["recorded_verifier_environment_mode"] != "shared":
            raise SystemExit(
                "shared_verifier capture did not record a shared verifier: "
                f"{metadata['recorded_verifier_environment_mode']!r}"
            )
        if metadata["recorded_environment_type"] != "docker":
            raise SystemExit(
                "shared_verifier must vary only the verifier dimension: "
                f"{metadata['recorded_environment_type']!r}"
            )
    else:
        if metadata["recorded_environment_type"] is not None:
            raise SystemExit(
                "out_of_tree_environment capture recorded a built-in type: "
                f"{metadata['recorded_environment_type']!r}"
            )
        if metadata["recorded_environment_import_path"] != ENVIRONMENT_IMPORT_PATH:
            raise SystemExit(
                "out_of_tree_environment capture lost its import path: "
                f"{metadata['recorded_environment_import_path']!r}"
            )
        if metadata["recorded_verifier_environment_mode"] != "separate":
            raise SystemExit(
                "out_of_tree_environment must vary only the environment dimension: "
                f"{metadata['recorded_verifier_environment_mode']!r}"
            )
    details = json.loads((trial / "verifier/reward-details.json").read_text())
    if set(details) != set(DIMENSIONS):
        raise SystemExit(f"{scenario} dimension drift: {sorted(details)}")
    for dimension in DIMENSIONS:
        ids = [item["id"] for item in details[dimension]["criteria"]]
        if ids != [SHARED_CRITERION_ID]:
            raise SystemExit(f"{scenario}/{dimension} criterion drift: {ids}")
    for path in trial.rglob("*"):
        if path.is_file() and b"sk-local-ticket-106-capture" in path.read_bytes():
            raise SystemExit(f"capture leaked local judge credential into {path}")


def _manifest(
    repo: Path,
    fixture: Path,
    versions: dict[str, str],
    scenarios: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    sources = {
        relative: _sha256(repo / relative)
        for relative in (
            "uv.lock",
            "services/worker/tests/capture_topology_fixture.py",
            "services/worker/tests/local_openai_judge.py",
            "services/worker/tests/out_of_tree_environment.py",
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
        "agent_image": AGENT_IMAGE,
        "uv_lock_sha256": sources["uv.lock"],
        "capture_command": CAPTURE_COMMAND,
        "model_identifiers": [JUDGE_MODEL],
        "shared_criterion_id": SHARED_CRITERION_ID,
        "dimension_names": list(DIMENSIONS),
        "dimension_weights": DIMENSION_WEIGHTS,
        "environment_import_path": ENVIRONMENT_IMPORT_PATH,
        "out_of_tree_environment_backend": (
            "harbor.environments.docker.docker:DockerEnvironment; the declared "
            "environment is genuinely not the built-in 'docker' type, while the "
            "backend behind it is Docker because no non-Docker Harbor provider "
            "is reachable here without a paid credential"
        ),
        "source_sha256": sources,
        "judge_configuration": judge_configuration,
        "judge_configuration_sha256": hashlib.sha256(
            _json_bytes(judge_configuration)
        ).hexdigest(),
        "scenarios": scenarios,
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


def _validate_judge_log(log: dict[str, Any], scenario: str) -> None:
    if any(event.get("unexpected") is not None for event in log["events"]):
        raise SystemExit(f"unexpected judge request in {scenario}: {log}")
    if log["counts"] != EXPECTED_JUDGE_COUNTS:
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
    return (
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    ).encode()


if __name__ == "__main__":
    main()
