"""Host-only controller for one explicitly authorized synthetic STA-279 experiment."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import secrets
import signal
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from scripts.trace_studio_spike.cloud_sandbox import (
    REFUSAL_ERRNO_NAMES,
    REFUSAL_STAGES,
    sanitized_identity,
)
from scripts.trace_studio_spike.prepare_image import SOURCE_FILES, SPIKE, checked_bytes

PROJECT = "general-envs-poc-20260824"
REGION = "us-east1"
ROOT = Path(__file__).resolve().parents[2]
APP_ORIGIN = "https://dev.standardenvs.com"
LOCAL_IMAGE = "sta279-phase2:local"
DIGEST_PATTERN = r"sha256:[a-f0-9]{64}"
HOST_FILES = ("cloud_experiment.py", "browser-phase2.cjs")
PROOF_KEYS = {
    "non_root",
    "isolated_home",
    "credentials_absent",
    "metadata_denied",
    "egress_denied",
}


@dataclass(frozen=True)
class Launch:
    """Pin operator-authorized source, image and local browser dependencies."""

    source_commit: str
    image_id: str
    asset_root: Path
    playwright_module: Path
    chromium_executable: Path
    receipt_root: Path


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Reject redirects before sending synthetic authority to another origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """Keep all control requests on the exact provider-returned origin."""
        return None


def absent(result: subprocess.CompletedProcess) -> bool:
    """Distinguish an owned resource's absence from authorization/provider failures."""
    return result.returncode != 0 and bool(
        re.search(
            r"not.found|does not exist|cannot find|could not find", result.stderr, re.I
        )
    )


def stop(*_args) -> None:
    """Enter owned-resource teardown on an operator or provider stop signal."""
    raise KeyboardInterrupt


class Experiment:
    """Keep one experiment's authority and owned-resource inventory on the host."""

    def __init__(self, launch: Launch, receipt_dir: Path) -> None:
        """Create unique service, job and image names without provider activity."""
        self.launch = launch
        self.receipt_dir = receipt_dir
        self.name = "sta279-p2-" + secrets.token_hex(5)
        self.repo = f"{REGION}-docker.pkg.dev/{PROJECT}/ge/{self.name}"
        self.tag = f"{self.repo}:{self.name}"
        self.launcher = secrets.token_urlsafe(32)
        self.bootstrap = secrets.token_urlsafe(32)
        self.origin: str | None = None
        self.digest: str | None = None
        self.execution: str | None = None
        self.revisions: set[str] = set()
        self.pushed = self.service_attempted = self.job_attempted = False
        self.success = False
        self.receipt_failed = False
        self.cleanup_errors: list[str] = []
        self.service_start: float | None = None
        self.job_start: float | None = None

    def event(self, stage: str, **values) -> None:
        """Write credential-redacted receipts without making teardown depend on I/O."""
        line = json.dumps(
            {"utc": datetime.now(UTC).isoformat(), "stage": stage, **values},
            sort_keys=True,
        )
        for token in (self.launcher, self.bootstrap):
            line = line.replace(token, "<redacted>")
        try:
            print(line, flush=True)
        except (OSError, ValueError):
            self.receipt_failed = True
        try:
            with (self.receipt_dir / "cloud-receipt.jsonl").open("a") as stream:
                stream.write(line + "\n")
        except (OSError, ValueError):
            self.receipt_failed = True

    def finish_receipt(self) -> None:
        """Publish acceptance atomically to the authoritative file after stdout."""
        stamp = {"utc": datetime.now(UTC).isoformat(), "stage": "experiment_end"}
        try:
            print(
                json.dumps({**stamp, "acceptance_source": "cloud-receipt.jsonl"}),
                flush=True,
            )
        except (OSError, ValueError):
            self.receipt_failed = True
        line = json.dumps(
            {**stamp, "acceptance": self.success and not self.receipt_failed},
            sort_keys=True,
        )
        receipt = self.receipt_dir / "cloud-receipt.jsonl"
        pending = self.receipt_dir / ".cloud-receipt.finalizing"
        try:
            pending.write_bytes(receipt.read_bytes() + line.encode() + b"\n")
            pending.replace(receipt)
        except (OSError, ValueError):
            self.receipt_failed = True
            with contextlib.suppress(OSError):
                pending.unlink(missing_ok=True)

    def cmd(self, args: list[str], *, stage: str, check=True, timeout=240):
        """Capture fixed argv without exposing provider output or inherited stdin."""
        started = time.monotonic()
        try:
            result = subprocess.run(
                args,
                capture_output=True,
                text=True,
                timeout=timeout,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            result = subprocess.CompletedProcess(args, 124, "", "deadline exceeded")
        self.event(
            stage,
            returncode=result.returncode,
            seconds=round(time.monotonic() - started, 3),
        )
        if result.returncode and check:
            raise RuntimeError(stage)
        return result

    def cloud(self, *args, stage, check=True, timeout=240):
        """Scope every fixed provider command to the approved dev project."""
        return self.cmd(
            ["gcloud", *args, "--project", PROJECT, "--quiet"],
            stage=stage,
            check=check,
            timeout=timeout,
        )

    def describe(self, kind: str, name: str):
        """Inspect only an exact inventoried resource in the approved region."""
        return self.cloud(
            "run",
            kind,
            "describe",
            name,
            "--region",
            REGION,
            "--format",
            "value(metadata.name)",
            stage=f"{kind}_verify",
            check=False,
        )

    def status(self, path: str, headers: dict, *, timeout=15) -> int:
        """Make one exact-origin request and discard all response body and tickets."""
        if path not in {"/synthetic-tickets", "/synthetic-revoke"} or not self.origin:
            raise ValueError("Unexpected synthetic control request")
        request = urllib.request.Request(
            self.origin + path, method="POST", headers=headers
        )
        try:
            with urllib.request.build_opener(
                urllib.request.ProxyHandler({}), NoRedirect()
            ).open(request, timeout=timeout) as response:
                return response.status
        except urllib.error.HTTPError as error:
            error.close()
            return error.code

    def verify_source_image(self) -> None:
        """Match committed source to the explicitly authorized immutable local image."""
        if not re.fullmatch(
            r"[a-f0-9]{40}", self.launch.source_commit
        ) or not re.fullmatch(DIGEST_PATTERN, self.launch.image_id):
            raise ValueError("Exact source commit and local image ID are required")
        source = self.cmd(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"], stage="source_commit"
        ).stdout.strip()
        if source != self.launch.source_commit:
            raise RuntimeError("authorized source commit differs")
        paths = [
            str(SPIKE / name)
            for name in (*SOURCE_FILES, "Dockerfile.phase2", *HOST_FILES)
        ]
        self.cmd(
            ["git", "-C", str(ROOT), "ls-files", "--error-unmatch", *paths],
            stage="tracked_source",
        )
        self.cmd(
            ["git", "-C", str(ROOT), "diff", "--exit-code", "HEAD", "--", *paths],
            stage="clean_source",
        )
        local = self.cmd(
            ["docker", "image", "inspect", LOCAL_IMAGE, "--format", "{{.Id}}"],
            stage="local_image",
        ).stdout.strip()
        if local != self.launch.image_id:
            raise RuntimeError("authorized local image differs")
        provenance = json.loads(
            self.cmd(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--network=none",
                    "--read-only",
                    "--entrypoint",
                    "/usr/local/bin/python",
                    self.launch.image_id,
                    "-c",
                    "from pathlib import Path; "
                    "print(Path('/opt/trace-studio/provenance/context.json').read_text())",
                ],
                stage="image_provenance",
            ).stdout
        )
        if provenance.get("source_commit") != source:
            raise RuntimeError("image source commit differs")
        for name in SOURCE_FILES:
            key = f"source/{SPIKE / name}"
            if (
                provenance["files"].get(key)
                != hashlib.sha256(checked_bytes(ROOT / SPIKE / name)).hexdigest()
            ):
                raise RuntimeError("image runtime source differs")
        if (
            provenance["files"].get("Dockerfile.phase2")
            != hashlib.sha256(
                checked_bytes(ROOT / SPIKE / "Dockerfile.phase2")
            ).hexdigest()
        ):
            raise RuntimeError("image Dockerfile differs")
        if any(f"source/{SPIKE / name}" in provenance["files"] for name in HOST_FILES):
            raise RuntimeError("host controller installed in runtime image")
        manifest = json.loads(checked_bytes(ROOT / SPIKE / "phase2-assets.json"))
        self.base_digest = manifest["base"]["image"].rsplit("@", 1)[1]
        if not self.launch.asset_root.is_absolute():
            raise ValueError("Explicit absolute asset root is required")
        for member, digest in manifest["xterm"]["files"].items():
            checked_bytes(self.launch.asset_root / "xterm" / Path(member).name, digest)
        for path in (self.launch.playwright_module, self.launch.chromium_executable):
            if not path.is_absolute() or not path.exists():
                raise ValueError("Explicit installed browser dependencies are required")

    def profile(self, *, public: bool, expected: str | None = None) -> str:
        """Verify owned origin, exact image/profile and all traffic before each gate."""
        raw = self.cloud(
            "run",
            "services",
            "describe",
            self.name,
            "--region",
            REGION,
            "--format=json",
            stage="service_profile_verify",
        ).stdout
        data = json.loads(raw)
        status, metadata = data["status"], data["metadata"]
        template = data["spec"]["template"]["spec"]
        containers = template["containers"]
        origin, revision = status["url"], status["latestReadyRevisionName"]
        if not re.fullmatch(
            r"https://" + re.escape(self.name) + r"-[a-z0-9.-]+\.run\.app", origin
        ):
            raise RuntimeError("service did not return its exact owned HTTPS origin")
        if not re.fullmatch(re.escape(self.name) + r"-[a-z0-9-]+", revision):
            raise RuntimeError("unexpected service revision")
        self.revisions.add(revision)
        if (
            metadata["name"] != self.name
            or (
                metadata.get("annotations", {}).get(
                    "run.googleapis.com/invoker-iam-disabled"
                )
                == "true"
            )
            != public
        ):
            raise RuntimeError("unexpected invoker policy")
        if (
            len(containers) != 1
            or containers[0].get("image") != f"{self.repo}@{self.digest}"
            or containers[0].get("command") != ["/usr/local/bin/python"]
            or containers[0].get("args")
            != ["-m", "scripts.trace_studio_spike.phase2", "relay"]
            or template.get("serviceAccountName")
            != f"ge-review-runner@{PROJECT}.iam.gserviceaccount.com"
        ):
            raise RuntimeError("unexpected relay execution profile")
        entries = containers[0]["env"]
        env = {entry["name"]: entry.get("value") for entry in entries}
        if (
            len(entries) != len(env)
            or set(env)
            != {
                "TRACE_SPIKE_RELAY_ORIGIN",
                "TRACE_SPIKE_SESSION",
                "TRACE_SPIKE_LAUNCHER_TOKEN",
                "TRACE_SPIKE_BOOTSTRAP_TOKEN",
            }
            or env.get("TRACE_SPIKE_SESSION") != self.name
            or env.get("TRACE_SPIKE_LAUNCHER_TOKEN") != self.launcher
            or env.get("TRACE_SPIKE_BOOTSTRAP_TOKEN") != self.bootstrap
        ):
            raise RuntimeError("unexpected relay authority profile")
        if expected is not None and (
            origin != expected or env.get("TRACE_SPIKE_RELAY_ORIGIN") != expected
        ):
            raise RuntimeError("exact configured/deployed origin mismatch")
        traffic = status.get("traffic", [])
        if (
            status.get("latestCreatedRevisionName") != revision
            or sum(
                entry.get("percent", 0)
                for entry in traffic
                if entry.get("revisionName") == revision
            )
            != 100
            or any(
                entry.get("percent", 0)
                for entry in traffic
                if entry.get("revisionName") != revision
            )
        ):
            raise RuntimeError("not all traffic reaches exact ready revision")
        self.event(
            "relay_profile",
            service=self.name,
            revision=revision,
            origin=origin,
            public=public,
            exact_profile=env.get("TRACE_SPIKE_RELAY_ORIGIN") == origin,
        )
        return origin

    def job_profile(self) -> None:
        """Verify the effective synthetic sandbox job before its single execution."""
        data = json.loads(
            self.cloud(
                "run",
                "jobs",
                "describe",
                self.name,
                "--region",
                REGION,
                "--format=json",
                stage="job_profile_verify",
            ).stdout
        )
        execution = data["spec"]["template"]
        tasks = execution["spec"]
        task_template = tasks["template"]
        task = task_template["spec"]
        annotations = execution.get("metadata", {}).get("annotations", {})
        if (
            data["metadata"]["name"] != self.name
            or annotations.get("run.googleapis.com/execution-environment") != "gen2"
            or task.get("serviceAccountName")
            != f"ge-dev-plugin-run@{PROJECT}.iam.gserviceaccount.com"
        ):
            raise RuntimeError("unexpected job execution profile")
        counts = (
            (tasks.get("parallelism"), 1),
            (tasks.get("taskCount"), 1),
            (task.get("maxRetries"), 0),
            (task.get("timeoutSeconds"), 900),
        )
        if any(
            type(actual) not in (int, str) or str(actual) != str(expected)
            for actual, expected in counts
        ):
            raise RuntimeError("unexpected job execution bounds")
        containers = task["containers"]
        if len(containers) != 1:
            raise RuntimeError("unexpected job container count")
        container = containers[0]
        if (
            container.get("image") != f"{self.repo}@{self.digest}"
            or container.get("command") != ["/usr/local/bin/python"]
            or container.get("args")
            != ["-m", "scripts.trace_studio_spike.phase2", "job"]
            or container.get("sandboxLauncher") is not True
        ):
            raise RuntimeError("unexpected job container profile")
        if (
            task.get("volumes")
            or container.get("volumeMounts")
            or container.get("envFrom")
            or any(
                "run.googleapis.com/secrets" in item.get("annotations", {})
                for item in (
                    data["metadata"],
                    execution.get("metadata", {}),
                    task_template.get("metadata", {}),
                )
            )
        ):
            raise RuntimeError("unexpected job mounts or secrets")
        entries = container["env"]
        expected = {
            "TRACE_SPIKE_RELAY_ORIGIN": self.origin,
            "TRACE_SPIKE_SESSION": self.name,
            "TRACE_SPIKE_LAUNCHER_TOKEN": self.launcher,
        }
        if (
            len(entries) != len(expected)
            or any(set(entry) != {"name", "value"} for entry in entries)
            or {entry["name"]: entry["value"] for entry in entries} != expected
        ):
            raise RuntimeError("unexpected job authority profile")
        self.event(
            "job_profile", job=self.name, image=container["image"], exact_profile=True
        )

    def no_public_iam(self) -> None:
        """Read only the owned service's policy and reject any broad IAM binding."""
        policy = json.loads(
            self.cloud(
                "run",
                "services",
                "get-iam-policy",
                self.name,
                "--region",
                REGION,
                "--format=json",
                stage="relay_iam_readonly",
            ).stdout
        )
        if any(
            member in {"allUsers", "allAuthenticatedUsers"}
            for binding in policy.get("bindings", [])
            for member in binding.get("members", [])
        ):
            raise RuntimeError("unexpected broad IAM binding")

    def temp_env(self, path: Path, data: dict) -> None:
        """Write only disposable fixture authority to a private temporary env file."""
        with open(
            path, "x", opener=lambda name, flags: os.open(name, flags, 0o600)
        ) as stream:
            stream.write(
                "\n".join(f'{key}: "{value}"' for key, value in data.items()) + "\n"
            )

    def perform(self) -> None:
        """Run the private, exact, public, isolation and browser stage gates once."""
        self.verify_source_image()
        number = self.cloud(
            "projects",
            "describe",
            PROJECT,
            "--format",
            "value(projectNumber)",
            stage="project_number",
        ).stdout.strip()
        if not number.isdecimal():
            raise RuntimeError("project number invalid")
        provisional = f"https://{self.name}-{number}.{REGION}.run.app"
        self.event(
            "owned_inventory",
            service=self.name,
            job=self.name,
            registry_tag=self.tag,
            source_commit=self.launch.source_commit,
            local_image=self.launch.image_id,
        )
        if not absent(self.describe("services", self.name)) or not absent(
            self.describe("jobs", self.name)
        ):
            raise RuntimeError("unique resource names not verified absent")
        for target in (self.tag,):
            result = self.cloud(
                "artifacts",
                "docker",
                "images",
                "describe",
                target,
                "--format",
                "value(image_summary.digest)",
                stage="unique_registry_path_check",
                check=False,
            )
            if not absent(result):
                raise RuntimeError("unique registry path not verified absent")
        self.pushed = True
        self.cmd(["docker", "tag", self.launch.image_id, self.tag], stage="local_tag")
        push = self.cmd(
            ["docker", "push", self.tag],
            stage="registry_push",
            timeout=600,
            check=False,
        )
        match = re.search(r"digest: (sha256:[a-f0-9]{64})", push.stdout)
        result = self.cloud(
            "artifacts",
            "docker",
            "images",
            "describe",
            self.tag,
            "--format",
            "value(image_summary.digest)",
            stage="registry_digest",
            check=False,
        )
        actual = result.stdout.strip()
        if (
            not push.returncode
            and match
            and not result.returncode
            and actual == match[1]
            and actual != self.base_digest
        ):
            self.digest = actual
        if push.returncode or not self.digest:
            raise RuntimeError("registry did not attest exact pushed digest")
        image = f"{self.repo}@{self.digest}"
        self.event("registry_image", image=image)
        # Explicit receipt-root scratch, not the OS default temp directory.
        with tempfile.TemporaryDirectory(
            prefix="authority-", dir=self.receipt_dir
        ) as temporary:
            scratch = Path(temporary)
            shared = {
                "TRACE_SPIKE_RELAY_ORIGIN": provisional,
                "TRACE_SPIKE_SESSION": self.name,
                "TRACE_SPIKE_LAUNCHER_TOKEN": self.launcher,
            }
            relay_env, job_env = scratch / "relay.yaml", scratch / "job.yaml"
            self.temp_env(
                relay_env, {**shared, "TRACE_SPIKE_BOOTSTRAP_TOKEN": self.bootstrap}
            )
            self.service_attempted = True
            self.service_start = time.monotonic()
            self.cloud(
                "run",
                "deploy",
                self.name,
                "--region",
                REGION,
                "--image",
                image,
                "--service-account",
                f"ge-review-runner@{PROJECT}.iam.gserviceaccount.com",
                "--invoker-iam-check",
                "--ingress",
                "all",
                "--timeout",
                "300s",
                "--min-instances",
                "0",
                "--max-instances",
                "1",
                "--cpu",
                "1",
                "--memory",
                "512Mi",
                "--execution-environment",
                "gen2",
                "--command",
                "/usr/local/bin/python",
                "--args=-m,scripts.trace_studio_spike.phase2,relay",
                "--env-vars-file",
                str(relay_env),
                stage="relay_create",
                timeout=600,
            )
            self.origin = self.profile(public=False)
            self.no_public_iam()
            self.cloud(
                "run",
                "services",
                "update",
                self.name,
                "--region",
                REGION,
                "--invoker-iam-check",
                "--update-env-vars",
                f"TRACE_SPIKE_RELAY_ORIGIN={self.origin}",
                stage="private_exact_profile_update",
                timeout=600,
            )
            self.profile(public=False, expected=self.origin)
            self.no_public_iam()
            self.cloud(
                "run",
                "services",
                "update",
                self.name,
                "--region",
                REGION,
                "--no-invoker-iam-check",
                stage="public_transport_enable",
                timeout=600,
            )
            self.profile(public=True, expected=self.origin)
            self.no_public_iam()
            if (
                self.status("/synthetic-tickets", {"Origin": APP_ORIGIN}) != 403
                or self.status("/synthetic-tickets", {}) != 403
            ):
                raise RuntimeError("missing authority not refused")
            self.event("auth_refusal", missing_bootstrap=403, missing_origin=403)
            shared["TRACE_SPIKE_RELAY_ORIGIN"] = self.origin
            self.temp_env(job_env, shared)
            self.job_attempted = True
            self.cloud(
                "beta",
                "run",
                "jobs",
                "create",
                self.name,
                "--region",
                REGION,
                "--image",
                image,
                "--service-account",
                f"ge-dev-plugin-run@{PROJECT}.iam.gserviceaccount.com",
                "--sandbox-launcher",
                "--execution-environment",
                "gen2",
                "--tasks",
                "1",
                "--parallelism",
                "1",
                "--max-retries",
                "0",
                "--task-timeout",
                "900s",
                "--cpu",
                "2",
                "--memory",
                "8Gi",
                "--command",
                "/usr/local/bin/python",
                "--args=-m,scripts.trace_studio_spike.phase2,job",
                "--env-vars-file",
                str(job_env),
                stage="job_create",
                timeout=600,
            )
            self.job_profile()
            self.job_start = time.monotonic()
            result = self.cloud(
                "run",
                "jobs",
                "execute",
                self.name,
                "--region",
                REGION,
                "--async",
                "--format",
                "value(metadata.name)",
                stage="single_job_execution",
            )
            candidate = result.stdout.strip()
            if not re.fullmatch(re.escape(self.name) + r"-[a-z0-9-]+", candidate):
                raise RuntimeError("owned execution name not verified")
            self.execution = candidate
            self.event("execution", name=self.execution)
            authority = {
                "Origin": APP_ORIGIN,
                "X-Trace-Studio-Bootstrap": self.bootstrap,
            }
            # The issuer waits for a launcher admitted after sandbox isolation proof.
            admission = self.status("/synthetic-tickets", authority, timeout=310)
            self.event(
                "isolation_admission", status=admission, admitted=admission == 200
            )
            if admission != 200:
                raise RuntimeError("positive isolation admission absent")
            self.run_browser()

    def run_browser(self) -> None:
        """Run only the reviewed host harness against the admitted owned relay."""
        origin = self.origin
        if origin is None:
            raise RuntimeError("Verified relay origin required")
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "TRACE_SPIKE_RELAY_ORIGIN": origin,
            "TRACE_SPIKE_BOOTSTRAP_TOKEN": self.bootstrap,
            "TRACE_SPIKE_SESSION": self.name,
            "STA279_WORKTREE": str(ROOT),
            "STA279_ASSET_ROOT": str(self.launch.asset_root),
            "STA279_PLAYWRIGHT_MODULE": str(self.launch.playwright_module),
            "STA279_CHROMIUM_EXECUTABLE": str(self.launch.chromium_executable),
            "STA279_AUTHORIZED_SYNTHETIC_LAUNCH": "1",
        }
        with (self.receipt_dir / "browser.jsonl").open("x") as trace:
            browser = subprocess.run(
                ["node", str(ROOT / SPIKE / "browser-phase2.cjs")],
                env=env,
                stdout=trace,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                timeout=780,
            )
        self.event("browser_result", returncode=browser.returncode)
        self.success = browser.returncode == 0

    def step(self, label: str, action: Callable) -> object:
        """Attempt each teardown action even if another action or receipt failed."""
        try:
            return action()
        except BaseException as error:
            self.cleanup_errors.append(label)
            with contextlib.suppress(BaseException):
                self.event(
                    "cleanup_step_failed",
                    operation=label,
                    exception=type(error).__name__,
                )
            return None

    def recover_execution(self) -> None:
        """Recover only executions listed beneath the exact owned disposable job."""
        if not self.execution:
            result = self.cloud(
                "run",
                "jobs",
                "executions",
                "list",
                "--job",
                self.name,
                "--region",
                REGION,
                "--format",
                "value(metadata.name)",
                stage="owned_execution_lookup",
                check=False,
            )
            names = [
                name
                for name in result.stdout.splitlines()
                if re.fullmatch(re.escape(self.name) + r"-[a-z0-9-]+", name)
            ]
            if len(names) == 1:
                self.execution = names[0]
        if not self.execution:
            return
        result = self.cloud(
            "run",
            "jobs",
            "executions",
            "describe",
            self.execution,
            "--region",
            REGION,
            "--format",
            "value(status.startTime,status.completionTime,status.succeededCount,status.failedCount)",
            stage="execution_outcome",
            check=False,
        )
        self.event(
            "execution_receipt", name=self.execution, status=result.stdout.strip()
        )
        logs = self.cloud(
            "logging",
            "read",
            'resource.type="cloud_run_job" '
            f'AND resource.labels.job_name="{self.name}" '
            f'AND labels."run.googleapis.com/execution_name"="{self.execution}" '
            "AND jsonPayload.fixture:*",
            "--limit",
            "20",
            "--format",
            "json(jsonPayload.fixture,jsonPayload.reason,jsonPayload.checks,jsonPayload.stage,jsonPayload.errno,jsonPayload.identity)",
            stage="sanitized_fixture_receipts",
            check=False,
        )
        if logs.returncode == 0:
            records = []
            for record in json.loads(logs.stdout):
                payload = record.get("jsonPayload", {})
                fixture = payload.get("fixture")
                if fixture in {"isolation_admitted", "isolation_refused"}:
                    proof = payload.get("checks", {})
                    sanitized = {
                        "fixture": fixture,
                        "checks": {
                            key: value
                            for key, value in proof.items()
                            if key in PROOF_KEYS and type(value) is bool
                        },
                    }
                    if fixture == "isolation_refused" and payload.get("reason") in {
                        "command_failed",
                        "shape_invalid",
                        "checks_failed",
                    }:
                        sanitized["reason"] = payload["reason"]
                        stage = payload.get("stage")
                        if isinstance(stage, str) and stage in REFUSAL_STAGES:
                            sanitized["stage"] = stage
                            errno_name = payload.get("errno")
                            if errno_name is None or (
                                isinstance(errno_name, str)
                                and errno_name in REFUSAL_ERRNO_NAMES
                            ):
                                sanitized["errno"] = errno_name
                            if (
                                stage == "identity_assert"
                                and payload["reason"] == "command_failed"
                            ):
                                identity = sanitized_identity(payload.get("identity"))
                                if identity is not None:
                                    sanitized["identity"] = identity
                    records.append(sanitized)
                elif fixture in {"sandbox_cleanup_completed", "sandbox_cleanup_failed"}:
                    records.append({"fixture": fixture})
            self.event("job_isolation_receipts", records=records)

    def recover_revisions(self) -> None:
        """Inventory revisions with an exact service filter and owned name prefix."""
        result = self.cloud(
            "run",
            "revisions",
            "list",
            "--service",
            self.name,
            "--region",
            REGION,
            "--format",
            "value(metadata.name)",
            stage="owned_revision_inventory",
            check=False,
        )
        self.revisions.update(
            name
            for name in result.stdout.splitlines()
            if re.fullmatch(re.escape(self.name) + r"-[a-z0-9-]+", name)
        )

    def recover_digest(self) -> str | None:
        """Confirm only the digest attested by this run's push receipt."""
        image = f"{self.repo}@{self.digest}" if self.digest else self.tag
        result = self.cloud(
            "artifacts",
            "docker",
            "images",
            "describe",
            image,
            "--format",
            "value(image_summary.digest)",
            stage="partial_registry_lookup",
            check=False,
        )
        if absent(result):
            self.verify_absent("image_absent", image, result)
            return None
        if (
            not self.digest
            or self.digest == self.base_digest
            or result.returncode
            or result.stdout.strip() != self.digest
        ):
            raise RuntimeError("no exact owned image digest")
        return image

    def verify_cleanup_ownership(self, kind: str) -> bool:
        """Require the unique image and run authority before any provider deletion."""
        result = self.cloud(
            "run",
            kind,
            "describe",
            self.name,
            "--region",
            REGION,
            "--format=json",
            stage=f"{kind}_cleanup_ownership",
            check=False,
        )
        if absent(result):
            self.verify_absent(
                "job_absent" if kind == "jobs" else "relay_absent", self.name, result
            )
            return False
        if result.returncode or not self.digest:
            raise RuntimeError("resource ownership unconfirmed")
        data = json.loads(result.stdout)
        spec = data["spec"]["template"]["spec"]
        job = kind == "jobs"
        if job:
            spec = spec["template"]["spec"]
        containers = spec["containers"]
        if len(containers) != 1:
            raise RuntimeError("resource ownership unconfirmed")
        container = containers[0]
        entries = container["env"]
        env = {entry["name"]: entry.get("value") for entry in entries}
        expected = {
            "TRACE_SPIKE_SESSION": self.name,
            "TRACE_SPIKE_LAUNCHER_TOKEN": self.launcher,
        }
        if not job:
            expected["TRACE_SPIKE_BOOTSTRAP_TOKEN"] = self.bootstrap
        if (
            data["metadata"]["name"] != self.name
            or container.get("image") != f"{self.repo}@{self.digest}"
            or container.get("command") != ["/usr/local/bin/python"]
            or container.get("args")
            != ["-m", "scripts.trace_studio_spike.phase2", "job" if job else "relay"]
            or len(entries) != len(env)
            or set(env) != set(expected) | {"TRACE_SPIKE_RELAY_ORIGIN"}
            or any(env.get(key) != value for key, value in expected.items())
        ):
            raise RuntimeError("resource ownership unconfirmed")
        return True

    def verify_absent(
        self, label: str, resource: str, result: subprocess.CompletedProcess
    ) -> None:
        """Record confirmed deletion and fail acceptance when absence is unverified."""
        verified = absent(result)
        self.event(label, resource=resource, verified=verified)
        if not verified:
            raise RuntimeError("owned resource cleanup unverified")

    def cleanup(self) -> None:
        """Run independent receipt, revoke, cancel, delete and verification actions."""
        if self.job_attempted and self.step(
            "verify_owned_job", lambda: self.verify_cleanup_ownership("jobs")
        ):
            self.step("execution_receipt", self.recover_execution)
            if self.execution:
                self.step(
                    "cancel_owned_execution",
                    lambda: self.cloud(
                        "run",
                        "jobs",
                        "executions",
                        "cancel",
                        self.execution,
                        "--region",
                        REGION,
                        stage="cancel_owned_execution",
                        check=False,
                    ),
                )
            self.step(
                "delete_owned_job",
                lambda: self.cloud(
                    "run",
                    "jobs",
                    "delete",
                    self.name,
                    "--region",
                    REGION,
                    stage="delete_owned_job",
                    check=False,
                ),
            )
            self.step(
                "verify_job_absent",
                lambda: self.verify_absent(
                    "job_absent", self.name, self.describe("jobs", self.name)
                ),
            )
            execution = self.execution
            if execution is not None:
                self.step(
                    "verify_execution_absent",
                    lambda: self.verify_absent(
                        "execution_absent",
                        execution,
                        self.cloud(
                            "run",
                            "jobs",
                            "executions",
                            "describe",
                            execution,
                            "--region",
                            REGION,
                            "--format",
                            "value(metadata.name)",
                            stage="execution_absence",
                            check=False,
                        ),
                    ),
                )
        if self.service_attempted and self.step(
            "verify_owned_relay", lambda: self.verify_cleanup_ownership("services")
        ):
            self.step(
                "revoke",
                lambda: self.status(
                    "/synthetic-revoke",
                    {"Origin": APP_ORIGIN, "X-Trace-Studio-Bootstrap": self.bootstrap},
                ),
            )
            self.step("revision_inventory", self.recover_revisions)
            self.step(
                "delete_owned_relay",
                lambda: self.cloud(
                    "run",
                    "services",
                    "delete",
                    self.name,
                    "--region",
                    REGION,
                    stage="delete_owned_relay",
                    check=False,
                ),
            )
            self.step(
                "verify_relay_absent",
                lambda: self.verify_absent(
                    "relay_absent", self.name, self.describe("services", self.name)
                ),
            )
            for revision in sorted(self.revisions):
                self.step(
                    "verify_revision_absent",
                    lambda owned=revision: self.verify_absent(
                        "revision_absent", owned, self.describe("revisions", owned)
                    ),
                )
        if self.pushed:
            image = self.step("recover_digest", self.recover_digest)
            if isinstance(image, str):
                self.step(
                    "delete_owned_image_digest",
                    lambda: self.cloud(
                        "artifacts",
                        "docker",
                        "images",
                        "delete",
                        image,
                        "--delete-tags",
                        stage="delete_owned_image_digest",
                        check=False,
                        timeout=600,
                    ),
                )
                self.step(
                    "verify_image_absent",
                    lambda: self.verify_absent(
                        "image_absent",
                        image,
                        self.cloud(
                            "artifacts",
                            "docker",
                            "images",
                            "describe",
                            image,
                            "--format",
                            "value(image_summary.digest)",
                            stage="image_absence",
                            check=False,
                        ),
                    ),
                )
            self.step(
                "local_tag_cleanup",
                lambda: self.cmd(
                    ["docker", "image", "rm", self.tag],
                    stage="local_tag_cleanup",
                    check=False,
                ),
            )
        self.success = (
            self.success and not self.cleanup_errors and not self.receipt_failed
        )
        self.event(
            "duration",
            relay_wall_seconds=round(time.monotonic() - self.service_start, 1)
            if self.service_start is not None
            else 0,
            job_wall_seconds=round(time.monotonic() - self.job_start, 1)
            if self.job_start is not None
            else 0,
            billing_export_not_measured=True,
        )
        self.finish_receipt()

    def run(self) -> int:
        """Always attempt teardown, and report failed receipts as failed acceptance."""
        try:
            self.perform()
        except BaseException as error:
            self.event("experiment_stopped", exception=type(error).__name__)
        finally:
            self.cleanup()
        return 0 if self.success and not self.receipt_failed else 1


def main(argv: Sequence[str] | None = None) -> int:
    """Require explicit launch authority before any filesystem or provider mutation."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--authorized-synthetic-launch", action="store_true")
    parser.add_argument("--source-commit")
    parser.add_argument("--image-id")
    parser.add_argument("--asset-root", type=Path)
    parser.add_argument("--playwright-module", type=Path)
    parser.add_argument("--chromium-executable", type=Path)
    parser.add_argument(
        "--receipt-root",
        type=Path,
        default=Path.home() / ".cache/ge-trace-studio/cloud-experiments",
    )
    args = parser.parse_args(argv)
    if not args.authorized_synthetic_launch or not all(
        (
            args.source_commit,
            args.image_id,
            args.asset_root,
            args.playwright_module,
            args.chromium_executable,
        )
    ):
        parser.error(
            "requires explicit authorized synthetic launch, source commit, image ID "
            "and installed browser inputs"
        )
    launch = Launch(
        args.source_commit,
        args.image_id,
        args.asset_root,
        args.playwright_module,
        args.chromium_executable,
        args.receipt_root,
    )
    launch.receipt_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    # The caller supplies an explicit root; default is the developer cache.
    receipt_dir = Path(tempfile.mkdtemp(prefix="experiment-", dir=launch.receipt_root))
    previous = {
        number: signal.signal(number, stop)
        for number in (signal.SIGTERM, signal.SIGINT)
    }
    try:
        return Experiment(launch, receipt_dir).run()
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


if __name__ == "__main__":
    raise SystemExit(main())
