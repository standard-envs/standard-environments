"""Shared fake Git, GCP, and release-history fixtures for sandbox-base bake tests."""

from __future__ import annotations

import copy
import importlib.util
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
SHELL_A = "ghcr.io/standard-envs/se-sandbox-shell@sha256:" + "1" * 64
SHELL_B = "ghcr.io/standard-envs/se-sandbox-shell@sha256:" + "2" * 64
CP_A = (
    "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/control-plane@sha256:"
    + "a" * 64
)
CA_V1 = (
    "projects/general-envs-poc-20260824/locations/us-east1"
    "/keyRings/se-sandboxes/cryptoKeys/ssh-ca/cryptoKeyVersions/1"
)
CA_V2 = CA_V1[:-1] + "2"
NOW = datetime(2026, 12, 29, 22, 0, 0, tzinfo=UTC)


def load_dispatcher() -> Any:
    """Import scripts/dispatch_sandbox_bake.py directly by file path."""
    spec = importlib.util.spec_from_file_location(
        "dispatch_sandbox_bake", ROOT / "scripts" / "dispatch_sandbox_bake.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def run_git(repo: Path, *args: str) -> str:
    """Run git in *repo* and return stripped stdout."""
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def init_repo(path: Path) -> Path:
    """Initialize a scratch Git repo on branch main."""
    path.mkdir(parents=True, exist_ok=True)
    run_git(path, "init", "-q", "-b", "main")
    run_git(path, "config", "user.email", "t@example.com")
    run_git(path, "config", "user.name", "t")
    return path


def commit_files(repo: Path, files: dict[str, str], msg: str = "c") -> str:
    """Write *files*, commit them, and return the resulting 40-char SHA."""
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", msg)
    return run_git(repo, "rev-parse", "HEAD")


def make_hosted(tmp_path: Path, *, baker_version: int = 1) -> tuple[Path, str, str]:
    """Create a hosted repo with controller scripts and sandbox_image/."""
    hosted = init_repo(tmp_path / "hosted")
    sha = commit_files(
        hosted,
        {
            "scripts/bake_sandbox_base.py": "# controller\n",
            "scripts/sandbox_bake_job.py": "# job\n",
            "scripts/sandbox_bake_inputs.py": (
                f"BAKE_FINGERPRINT_VERSION = {baker_version}\n"
            ),
            "sandbox_image/install.sh": "#!/bin/sh\necho hi\n",
            "sandbox_image/sub/cfg.txt": "v1\n",
        },
        "init hosted",
    )
    return hosted, sha, run_git(hosted, "rev-parse", f"{sha}:sandbox_image")


def make_public(tmp_path: Path, shell_ref: str = SHELL_A) -> tuple[Path, str]:
    """Create a public repo containing sandbox_image/shell.digest."""
    pub = init_repo(tmp_path / "public")
    return pub, commit_files(pub, {"sandbox_image/shell.digest": f"{shell_ref}\n"})


def make_selected(
    *,
    public_sha: str,
    private_sha: str,
    release_id: str = "100-1",
    run_number: int = 10,
    control_plane: str = CP_A,
    recipe_tree: str | None = None,
) -> dict[str, Any]:
    """Build a Migrate hosted-release selection payload."""
    payload: dict[str, Any] = {
        "commit": public_sha,
        "run_number": run_number,
        "control_plane": control_plane,
        "pair": {
            "release_id": release_id,
            "public": {
                "repository": "standard-envs/standard-environments",
                "sha": public_sha,
                "check_run_id": 1,
            },
            "private": {
                "repository": "standard-envs/standard-environments-cloud",
                "sha": private_sha,
                "check_run_id": 2,
            },
        },
    }
    if recipe_tree is not None:
        payload["sandbox_recipe_tree"] = recipe_tree
    return payload


def make_base_job(
    *,
    ca_key: str = CA_V1,
    generation: str = "1",
    observed: str = "1",
    term_state: str = "CONDITION_SUCCEEDED",
    reconciling: bool = False,
    latest: dict[str, Any] | None = None,
    args: list[str] | None = None,
    timeout: str = "7200s",
) -> dict[str, Any]:
    """Return a realistic Cloud Run Jobs v2 GET payload."""
    c0: dict[str, Any] = {
        "image": CP_A,
        "command": ["python", "/app/scripts/sandbox_bake_job.py"],
        "env": [
            {"name": "GE_SANDBOX_SSH_CA_KEY", "value": ca_key},
            {"name": "GE_RELEASE_BUCKET", "value": "test-bucket"},
        ],
        "resources": {"limits": {"cpu": "1", "memory": "1Gi"}},
    }
    if args is not None:
        c0["args"] = list(args)
    return {
        "name": "projects/proj/locations/us-east1/jobs/ge-sandbox-base-bake",
        "uid": "uid-1",
        "generation": generation,
        "observedGeneration": observed,
        "reconciling": reconciling,
        "createTime": "2026-12-29T20:00:00Z",
        "updateTime": "2026-12-29T20:00:00Z",
        "creator": "owner@example.com",
        "lastModifier": "owner@example.com",
        "labels": {"goog-terraform-provisioned": "true"},
        "launchStage": "GA",
        "runExecutionToken": "stale-token",
        "terminalCondition": {"type": "Ready", "state": term_state},
        "latestCreatedExecution": latest if latest is not None else {},
        "etag": '"etag-1"',
        "template": {
            "parallelism": 1,
            "taskCount": 1,
            "template": {
                "containers": [c0],
                "maxRetries": 0,
                "timeout": timeout,
                "serviceAccount": "ge-dev-sandbox-baker@proj.iam.gserviceaccount.com",
                "executionEnvironment": "EXECUTION_ENVIRONMENT_GEN2",
            },
        },
    }


class FakeGcp:
    """In-memory GCS, Cloud Run v2, and Compute v1 fake transport."""

    def __init__(
        self,
        mod: Any,
        *,
        job: dict[str, Any] | None = None,
        state: dict[str, Any] | None = None,
        state_gen: int = 0,
        deployer: dict[str, Any] | None = None,
        metadata: dict[str, str] | None = None,
        executions: dict[str, dict[str, Any]] | None = None,
        patch_error: Exception | None = None,
        exec_error: Exception | None = None,
        input_bytes: bytes | None = None,
        input_gen: int = 500,
    ) -> None:
        """Configure fake state, job, metadata, executions, and fault hooks."""
        self._mod = mod
        self.job = copy.deepcopy(job if job is not None else make_base_job())
        self.deployer: dict[str, Any] = copy.deepcopy(deployer or {})
        self.deployer_gen = 1 if deployer else 0
        self.state = copy.deepcopy(state)
        self.state_gen = state_gen if state is not None else 0
        self.metadata = (
            dict(metadata)
            if metadata is not None
            else {
                "ge-sandbox-bake-job": "ge-sandbox-base-bake",
                "ge-sandbox-bake-region": "us-east1",
            }
        )
        self.executions = copy.deepcopy(executions or {})
        self.patch_error = patch_error
        self.exec_error = exec_error
        self.input_bytes = input_bytes
        self.input_gen = input_gen
        self.patches: list[dict[str, Any]] = []
        self.exec_reads: list[str] = []
        self.events: list[str] = []
        self.conflict_once: dict[str, Any] | None = None
        self.always_conflict_same_gen = False

    def read_deployer_state(self, bucket: str) -> Any:
        """Read the independently versioned deployer object."""
        self.events.append("read_deployer")
        return self._mod.StateRecord(
            copy.deepcopy(self.deployer) or None, self.deployer_gen
        )

    def write_deployer_state(
        self, bucket: str, state: dict[str, Any], generation: int
    ) -> int:
        """Reject a stale deployer write independently of the controller journal."""
        self.events.append(f"write_deployer:{generation}")
        if self.conflict_once is not None:
            self.deployer = self.conflict_once
            self.conflict_once = None
            self.deployer_gen += 1
            self.state = {"schema": 1, "owner": "ge-sandbox-base-bake-racer"}
            self.state_gen += 1
        if self.always_conflict_same_gen or generation != self.deployer_gen:
            raise self._mod.PreconditionFailedError("deployer generation mismatch")
        self.deployer = copy.deepcopy(state)
        self.deployer_gen += 1
        return self.deployer_gen

    def read_state(self, bucket: str) -> Any:
        """Return a deep copy of state and generation."""
        self.events.append("read_state")
        return self._mod.StateRecord(copy.deepcopy(self.state), self.state_gen)

    def write_state(self, bucket: str, state: dict[str, Any], generation: int) -> int:
        """Enforce ifGenerationMatch and record writes."""
        self.events.append(f"write_state:{generation}")
        if self.always_conflict_same_gen:
            raise self._mod.PreconditionFailedError("stuck 412")
        if generation != self.state_gen:
            raise self._mod.PreconditionFailedError("gen mismatch")
        self.state = copy.deepcopy(state)
        self.state_gen += 1
        return self.state_gen

    def upload_input(self, bucket: str, payload: bytes) -> int:
        """Store uploaded input bytes and increment generation."""
        self.events.append("upload_input")
        self.input_bytes = payload
        self.input_gen += 1
        return self.input_gen

    def get_vm_metadata(self, project: str, zone: str, instance: str) -> dict[str, str]:
        """Return configured VM metadata."""
        return dict(self.metadata)

    def get_job(self, project: str, region: str, job: str) -> dict[str, Any]:
        """Return configured Job payload."""
        self.events.append("get_job")
        return copy.deepcopy(self.job)

    def patch_job(
        self, project: str, region: str, job: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Record PATCH payload or raise patch_error."""
        self.events.append("patch_job")
        self.patches.append(copy.deepcopy(body))
        if self.patch_error is not None:
            raise self.patch_error
        return {"name": f"projects/{project}/locations/{region}/operations/op-123"}

    def get_execution(
        self, project: str, region: str, job: str, execution: str
    ) -> dict[str, Any]:
        """Record execution lookup and return matching execution or raise."""
        short = execution.rsplit("/", 1)[-1]
        self.events.append(f"get_execution:{short}")
        self.exec_reads.append(short)
        if self.exec_error is not None:
            raise self.exec_error
        return copy.deepcopy(self.executions[short])


class FakeHistory:
    """Fake main-vm-release history and Build provenance verifier."""

    def __init__(
        self,
        *,
        success: tuple[str, dict[str, Any]] = ("", {}),
        newest: tuple[str, dict[str, Any]] = ("", {}),
        verified_builds: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        """Store latest_success, newest_attempt, and verified Build records."""
        self._success, self._newest = success, newest
        self._builds = copy.deepcopy(verified_builds or {})

    def latest_success(self) -> tuple[str, dict[str, Any]]:
        """Return latest successful main-vm-release."""
        return self._success

    def newest_attempt(self) -> tuple[str, dict[str, Any]]:
        """Return newest main-vm-release attempt."""
        return self._newest

    def verify_release(self, release_id: str) -> dict[str, Any] | None:
        """Return the authentic Build payload for *release_id*, or None."""
        payload = self._builds.get(release_id)
        return copy.deepcopy(payload) if payload is not None else None


def make_ctx(mod: Any, repo: Path) -> Any:
    """Build a DispatchContext bound to *repo*."""
    return mod.DispatchContext("proj", "us-east1-b", "ge-dev-main", "test-bucket", repo)
