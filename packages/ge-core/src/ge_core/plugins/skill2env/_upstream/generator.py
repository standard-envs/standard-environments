# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
# GE modification: verify staged bytes and bind execution to inspected image identity.

"""Containerized Codex runner for one-call task creation."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import random
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Protocol, TextIO, TypeVar
from uuid import uuid4

from ge_core.gcp_batch.egress import (
    VM_PLATFORM,
    sidecar_context_path,
    sidecar_local_name,
)
from ge_core.harbor.source_network import BuildNetwork, build_network_policy
from ge_core.layer_manifest import EXECUTABLE_MODE, REGULAR_MODE
from ge_core.scrubber import Scrubber, has_credential_shape, is_sensitive_key

from ..contracts import (
    DEFAULT_GENERATION_HOSTS,
    MAX_PROJECT_BYTES,
    MAX_PROJECT_FILES,
    GenerationOptions,
)
from ..project import ACQUIRE_SCRIPT, snapshot_digest, stage_project
from .axes import AxisPreference, valid_axis_label
from .models import (
    AssetRecommendation,
    AssetSource,
    ContractError,
    CreatorResult,
    FileRecord,
    SkillBundle,
    Workflow,
)
from .prompts import creator_prompt, workflow_analysis_prompt
from .task_config import ENVIRONMENT_CPUS, ENVIRONMENT_MEMORY_MB
from .tracker import RunTracker

DEFAULT_CODEX_VERSION = "0.146.0"
DEFAULT_MODEL = "gpt-5.6-sol"
DEFAULT_REASONING_EFFORT = "xhigh"
REASONING_EFFORTS = ("low", "medium", "high", "xhigh", "max")
MAX_WORKFLOWS = 8
DEFAULT_MAX_CODEX_ATTEMPTS = 5
DEFAULT_RETRY_BASE_DELAY_SEC = 15.0
RETRY_MAX_DELAY_SEC = 300.0
GENERATOR_IMAGE_REVISION = "assets2"
MAX_CONTROL_BYTES = 64 * 1024
ROOT_HOST_CREATOR_UID = 65532
DEFAULT_CREATOR_RESOURCE_LIMITS = (
    ("--cpus", str(ENVIRONMENT_CPUS)),
    ("--memory", f"{ENVIRONMENT_MEMORY_MB}m"),
    ("--pids-limit", "256"),
)

# Command permissions deny reads and writes to the shared native login state.
CONTAINER_CODEX_HOME = PurePosixPath("/skill2env-codex-home")


def _command_permission_args() -> list[str]:
    """Keep agent commands out of the native login while allowing workspace edits."""
    return [
        "--config",
        'default_permissions="skill2env"',
        "--config",
        'permissions.skill2env={extends=":workspace",filesystem={'
        f'"{CONTAINER_CODEX_HOME}"="deny"'
        "},network={enabled=true}}",
    ]


# Transient upstream failures worth retrying with backoff. The auth-refresh
# patterns cover the rotation race between concurrent containers sharing one
# auth.json: the loser fails once, then succeeds after re-reading the file the
# winner just rewrote.
_RETRYABLE_OUTPUT = re.compile(
    r"rate limit"
    r"|too many requests"
    r"|\b429\b"
    r"|usage limit"
    r"|refresh token was already used"
    r"|token could not be refreshed"
    r"|internal server error"
    r"|bad gateway"
    r"|service unavailable"
    r"|gateway timeout"
    r"|\boverloaded\b"
    r"|connection reset by peer"
    r"|stream disconnected",
    re.IGNORECASE,
)
_RETRYABLE_CODES = {"codex_failed"}

_T = TypeVar("_T")


def retryable_codex_error(exc: GeneratorError) -> bool:
    """Classify trusted CLI failures without interpreting the agent transcript."""
    return exc.code in _RETRYABLE_CODES and bool(
        _RETRYABLE_OUTPUT.search(exc.retry_output)
    )


def default_generator_image(codex_version: str) -> str:
    """Return a cache-busting tag for the bundled generator toolset."""
    return f"skill2env-codex:{codex_version}-{GENERATOR_IMAGE_REVISION}"


class GeneratorError(RuntimeError):
    """Carry private diagnostics separately from trusted retry classification."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retry_output: str | None = None,
        native_output: str = "",
    ):
        """Keep native error text as the sole retry authority when supplied."""
        super().__init__(message)
        self.code = code
        self.native_diagnostic = _safe_native_diagnostic(native_output)
        self.retry_output = message if retry_output is None else retry_output
        self.workspace: Path | None = None


@dataclass(frozen=True)
class CreationRun:
    """Creator result and temporary workspace retained for host validation."""

    workspace: Path
    task_dir: Path | None
    result: CreatorResult
    transcript: str
    prompt: str


class AgentRunner(Protocol):
    """Creator interface for preparation, workflow planning and task authoring."""

    model: str
    reasoning_effort: str
    codex_version: str
    image: str

    def prepare(self) -> None:
        """Prepare the configured creator execution environment before model calls."""
        ...

    def analyze(
        self,
        bundle: SkillBundle,
        *,
        state_dir: Path,
        max_workflows: int = MAX_WORKFLOWS,
    ) -> list[Workflow]:
        """Identify named skill workflows within the configured planning limit."""
        ...

    def create(
        self,
        bundle: SkillBundle,
        *,
        task_name: str,
        variant_index: int,
        state_dir: Path,
        axes: AxisPreference,
        workflow: Workflow | None = None,
    ) -> CreationRun:
        """Author one candidate and retain its workspace for host acceptance."""
        ...


class ContainerizedCodexRunner:
    """Run one isolated creator per task without exposing the host Docker daemon."""

    def __init__(
        self,
        *,
        auth_json: Path | None = None,
        model: str = DEFAULT_MODEL,
        reasoning_effort: str = DEFAULT_REASONING_EFFORT,
        codex_version: str = DEFAULT_CODEX_VERSION,
        image: str | None = None,
        creator_timeout_sec: int = 3600,
        tracker: RunTracker | None = None,
        max_parallel_workers: int | None = None,
        max_codex_attempts: int = DEFAULT_MAX_CODEX_ATTEMPTS,
        retry_base_delay_sec: float = DEFAULT_RETRY_BASE_DELAY_SEC,
        container_args: tuple[str, ...] = (),
        allowed_hosts: tuple[str, ...] = DEFAULT_GENERATION_HOSTS,
    ):
        """Validate creator settings and initialize shared cancellation and
        concurrency state."""
        if not model.strip():
            raise ValueError("a pinned Codex model is required")
        if reasoning_effort not in REASONING_EFFORTS:
            raise ValueError(f"reasoning effort must be one of {REASONING_EFFORTS!r}")
        if not codex_version.strip():
            raise ValueError("a pinned Codex CLI version is required")
        if max_parallel_workers is not None and max_parallel_workers < 1:
            raise ValueError("max_parallel_workers must be positive")
        if max_codex_attempts < 1:
            raise ValueError("max_codex_attempts must be positive")
        if retry_base_delay_sec <= 0:
            raise ValueError("retry_base_delay_sec must be positive")
        if auth_json is None:
            raise ValueError("auth_json is required")
        self.container_args = container_args
        self._network_policy = build_network_policy(
            {"mode": "allowlist", "allowed_hosts": list(allowed_hosts)}
        )
        self._creator_network: BuildNetwork | None = None
        self._network_lock = threading.Lock()
        self.model = model.strip()
        self.reasoning_effort = reasoning_effort
        self.auth_json = auth_json.expanduser().resolve()
        self.codex_version = codex_version.strip()
        self.image = image or default_generator_image(self.codex_version)
        self._external_image = image is not None
        self.creator_timeout_sec = creator_timeout_sec
        self.tracker = tracker
        self.max_codex_attempts = max_codex_attempts
        self.retry_base_delay_sec = retry_base_delay_sec
        self._shared_codex_home: Path | None = None
        self._shared_home_lock = threading.Lock()
        # Global cap on concurrent Codex agent containers (planner + creators),
        # regardless of how the calling thread pools are shaped.
        self._worker_slots = (
            threading.BoundedSemaphore(max_parallel_workers)
            if max_parallel_workers is not None
            else None
        )
        self._prepared = False
        self._active_processes: set[subprocess.Popen[str]] = set()
        self._active_lock = threading.Lock()
        self._cancelled = threading.Event()
        self.project_snapshot: Path | None = None
        self.generation_options: GenerationOptions | None = None

    def cancel_all(self) -> None:
        """Refuse queued launches and terminate active creator or planner processes."""
        with self._active_lock:
            self._cancelled.set()
            processes = list(self._active_processes)
        for process in processes:
            if process.poll() is None:
                process.terminate()

    def prepare(self) -> None:
        """Bind a verified sandbox probe and later execution to one image identity."""
        if self._prepared:
            return
        if shutil.which("docker") is None:
            raise GeneratorError("docker_unavailable", "docker is not on PATH")
        if not self.auth_json.is_file():
            raise GeneratorError(
                "auth_missing", f"Codex auth file not found: {self.auth_json}"
            )

        inspect = _host_command(["docker", "image", "inspect", self.image], timeout=60)
        if inspect.returncode != 0:
            if self._external_image:
                pull = _host_command(["docker", "pull", self.image], timeout=900)
                if pull.returncode != 0:
                    raise GeneratorError(
                        "generator_image_pull_failed", _bounded_output(pull, 8000)
                    )
            else:
                dockerfile = Path(__file__).with_name("generator.Dockerfile")
                build = _host_command(
                    [
                        "docker",
                        "build",
                        "--build-arg",
                        f"CODEX_VERSION={self.codex_version}",
                        "--tag",
                        self.image,
                        "--file",
                        str(dockerfile),
                        str(dockerfile.parent),
                    ],
                    timeout=900,
                )
                if build.returncode != 0:
                    raise GeneratorError(
                        "generator_image_build_failed", _bounded_output(build, 12000)
                    )

        identity = _host_command(
            ["docker", "image", "inspect", "--format", "{{.Id}}", self.image],
            timeout=60,
        )
        image_id = (identity.stdout or "").strip()
        if (
            identity.returncode != 0
            or re.fullmatch(r"sha256:[0-9a-f]{64}", image_id) is None
        ):
            raise GeneratorError(
                "generator_image_identity",
                "generator image has no immutable local identity",
            )
        self.image = image_id

        version = _host_command(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--entrypoint",
                "codex",
                self.image,
                "--version",
            ],
            timeout=60,
        )
        if version.returncode != 0:
            raise GeneratorError("codex_unavailable", _bounded_output(version, 4000))
        reported = (version.stdout or version.stderr).strip()
        if not self._external_image and self.codex_version not in reported:
            raise GeneratorError(
                "codex_version_mismatch",
                f"generator image reports {reported!r}, "
                f"expected {self.codex_version!r}",
            )
        if self._external_image:
            self.codex_version = reported or self.codex_version
        self._ensure_shared_codex_home()
        self._check_command_sandbox()
        self._prepared = True

    def _sandbox_container_args(self) -> list[str]:
        """Bound the creator and permit the nested sandbox's own restrictions."""
        # Docker default profiles prevent the nested Codex sandbox from starting.
        # The fake-login probe checks this local boundary, not every sandbox bypass.
        return [
            "--security-opt",
            "seccomp=unconfined",
            "--security-opt",
            "apparmor=unconfined",
            "--security-opt",
            "no-new-privileges",
            "--cap-drop",
            "ALL",
            *_docker_user_args(),
            *[
                part
                for flag, value in DEFAULT_CREATOR_RESOURCE_LIMITS
                if not any(
                    argument == flag or argument.startswith(flag + "=")
                    for argument in self.container_args
                )
                for part in (flag, value)
            ],
        ]

    def _check_command_sandbox(self) -> None:
        """Probe fake-login read denial before mounting native credentials."""
        probe_args = []
        skip_value = False
        for argument in self.container_args:
            if skip_value:
                skip_value = False
            elif argument == "--network":
                skip_value = True
            elif not argument.startswith("--network="):
                probe_args.append(argument)
        with tempfile.TemporaryDirectory(
            prefix="skill2env-sandbox-", dir=self._ensure_shared_codex_home()
        ) as temporary:
            root = Path(temporary)
            workspace, home = root / "workspace", root / "home"
            workspace.mkdir()
            home.mkdir()
            (home / "auth.json").write_text('{"canary":"NOT_A_CREDENTIAL"}')
            _prepare_container_mounts(workspace, home)
            probe = _host_command(
                [
                    "docker",
                    "run",
                    *probe_args,
                    "--rm",
                    "--network",
                    "none",
                    *self._sandbox_container_args(),
                    "--mount",
                    f"type=bind,src={workspace},dst=/workspace",
                    "--mount",
                    f"type=bind,src={home},dst={CONTAINER_CODEX_HOME}",
                    "--workdir",
                    "/workspace",
                    "--env",
                    "HOME=/workspace",
                    "--env",
                    f"CODEX_HOME={CONTAINER_CODEX_HOME}",
                    "--entrypoint",
                    "codex",
                    self.image,
                    "sandbox",
                    *_command_permission_args(),
                    "--",
                    "/bin/bash",
                    "-lc",
                    "touch /workspace/allowed || exit 4; "
                    "test ! -r /skill2env-codex-home/auth.json || exit 3",
                ],
                timeout=60,
            )
            workspace_written = (workspace / "allowed").is_file()
            if probe.returncode != 0 or not workspace_written:
                raise GeneratorError(
                    "command_sandbox_unavailable",
                    "command sandbox cannot enforce native credential isolation: "
                    f"exit={probe.returncode}, workspace_write={workspace_written}; "
                    + _bounded_output(probe, 2048),
                )

    def _ensure_shared_codex_home(self) -> Path:
        """Keep private CLI state beside the job-owned native credential file."""
        with self._shared_home_lock:
            if self._shared_codex_home is None:
                home = Path(
                    tempfile.mkdtemp(
                        prefix="skill2env-codex-home-", dir=self.auth_json.parent
                    )
                )
                try:
                    _prepare_container_mounts(home)
                except OSError:
                    shutil.rmtree(home)
                    raise
                self._shared_codex_home = home
            return self._shared_codex_home

    async def _network_command(self, *args: str, timeout: float = 120) -> str:
        """Adapt GE's network lifecycle to the bounded standalone Docker command."""
        result = _host_command(["docker", *args], timeout=timeout)
        if result.returncode:
            raise GeneratorError(
                "creator_network_failed", _bounded_output(result, 4000)
            )
        return result.stdout

    def _creator_network_args(self) -> list[str]:
        """Reuse an enforced container namespace or allocate one owned GE allowlist."""
        for index, value in enumerate(self.container_args):
            if value == "--network" and index + 1 < len(self.container_args):
                if self.container_args[index + 1].startswith("container:"):
                    return list(self.container_args)
                raise GeneratorError(
                    "creator_network_unsafe",
                    "creator requires an enforced container network",
                )
            if value.startswith("--network="):
                if value.removeprefix("--network=").startswith("container:"):
                    return list(self.container_args)
                raise GeneratorError(
                    "creator_network_unsafe",
                    "creator requires an enforced container network",
                )
        with self._network_lock:
            if self._creator_network is None:
                self._ensure_creator_network_image()
                home = self._ensure_shared_codex_home()
                root = Path(tempfile.mkdtemp(prefix="creator-network-", dir=home))
                network = BuildNetwork(root.name, root, self._network_policy)
                try:
                    asyncio.run(network.start(self._network_command))
                except BaseException:
                    try:
                        asyncio.run(network.close(self._network_command))
                    finally:
                        shutil.rmtree(root)
                    raise
                self._creator_network = network
            network = self._creator_network
            return [
                *self.container_args,
                "--network",
                f"container:{network.owner}",
                *[
                    part
                    for name, value in network.container_environment().items()
                    for part in ("--env", f"{name}={value}")
                ],
            ]

    def _ensure_creator_network_image(self) -> None:
        """Stage Harbor's trusted helper once before standalone namespace allocation."""
        name = sidecar_local_name()
        inspect = _host_command(["docker", "image", "inspect", name], timeout=60)
        if inspect.returncode == 0:
            return
        context = sidecar_context_path()
        build = _host_command(
            [
                "docker",
                "build",
                "--platform",
                VM_PLATFORM,
                "--tag",
                name,
                "--file",
                str(context / "Dockerfile"),
                str(context),
            ],
            timeout=900,
        )
        if build.returncode:
            raise GeneratorError(
                "creator_network_image_build_failed", _bounded_output(build, 8000)
            )

    def close(self) -> None:
        """Remove private CLI state after all generation processes have stopped."""
        try:
            with self._network_lock:
                if self._creator_network is not None:
                    asyncio.run(self._creator_network.close(self._network_command))
                    self._creator_network = None
        finally:
            with self._shared_home_lock:
                if self._shared_codex_home is not None:
                    shutil.rmtree(self._shared_codex_home)
                    self._shared_codex_home = None

    def acquire_project(self, options: GenerationOptions, destination: Path) -> Path:
        """Fetch exact public Git objects without mounting the model login."""
        project = options.project
        if project is None:
            raise ValueError("project acquisition requires a supplied project")
        destination.mkdir(parents=True)
        _prepare_container_mounts(destination)
        container = "skill2env-project-" + uuid4().hex
        try:
            result = _host_command(
                [
                    "docker",
                    "run",
                    *self._creator_network_args(),
                    "--rm",
                    "--name",
                    container,
                    *self._sandbox_container_args(),
                    "--mount",
                    f"type=bind,src={destination.resolve()},dst=/project-output",
                    "--tmpfs",
                    f"/project:rw,noexec,nosuid,nodev,size={2 * MAX_PROJECT_BYTES},"
                    f"nr_inodes={4 * MAX_PROJECT_FILES},mode=1777",
                    "--entrypoint",
                    "/bin/bash",
                    self.image,
                    "-c",
                    ACQUIRE_SCRIPT,
                    "skill2env-project",
                    project.repository_url,
                    project.commit,
                    project.comparison_commit or "",
                    str(MAX_PROJECT_FILES),
                    str(MAX_PROJECT_BYTES),
                ],
                timeout=900,
            )
        finally:
            _host_command(["docker", "rm", "--force", container], timeout=60)
        if result.returncode:
            raise GeneratorError(
                "project_acquisition_failed", _bounded_output(result, 4000)
            )
        snapshot = destination / "repository"
        snapshot_digest(snapshot)
        return snapshot

    def analyze(
        self,
        bundle: SkillBundle,
        *,
        state_dir: Path,
        max_workflows: int = MAX_WORKFLOWS,
    ) -> list[Workflow]:
        """Identify distinct Skill workflows in a host-owned pre-pass."""
        self.prepare()
        return self._retry_codex(
            lambda: self._analyze_once(
                bundle, state_dir=state_dir, max_workflows=max_workflows
            ),
            state_dir=state_dir,
            phase="analyst",
            variant_index=0,
        )

    def _analyze_once(
        self,
        bundle: SkillBundle,
        *,
        state_dir: Path,
        max_workflows: int,
    ) -> list[Workflow]:
        """Plan workflows from staged admitted bytes and always remove the planner
        workspace."""
        workspace = _new_workspace(state_dir, f"analyze-{_safe_name(bundle.id)}-")
        try:
            _stage_bundle(bundle, workspace / "source")
            if self.project_snapshot is not None:
                stage_project(self.project_snapshot, workspace)
            prompt = workflow_analysis_prompt(
                bundle=bundle,
                max_workflows=max_workflows,
                options=self.generation_options,
            )
            result_path = workspace / "workflows.json"
            self._run_codex(
                workspace=workspace,
                prompt=prompt,
                transcript_path=workspace / "analyst-transcript.jsonl",
                output_path=workspace / "analyst-last-message.txt",
                timeout=self.creator_timeout_sec,
                state_dir=state_dir,
                variant_index=0,
                phase="analyst",
            )
            try:
                data = _read_control_json(result_path)
            except (OSError, ValueError) as exc:
                raise GeneratorError("workflow_contract_failed", str(exc)) from exc
            return _parse_workflows(data, limit=max_workflows)
        finally:
            shutil.rmtree(workspace, ignore_errors=True)

    def create(
        self,
        bundle: SkillBundle,
        *,
        task_name: str,
        variant_index: int,
        state_dir: Path,
        axes: AxisPreference,
        workflow: Workflow | None = None,
    ) -> CreationRun:
        """Prepare the creator image and apply bounded retries to one candidate
        authoring call."""
        self.prepare()
        return self._retry_codex(
            lambda: self._create_once(
                bundle,
                task_name=task_name,
                variant_index=variant_index,
                state_dir=state_dir,
                axes=axes,
                workflow=workflow,
            ),
            state_dir=state_dir,
            phase="creator",
            variant_index=variant_index,
        )

    def _retry_codex(
        self,
        attempt_fn: Callable[[], _T],
        *,
        state_dir: Path,
        phase: str,
        variant_index: int,
    ) -> _T:
        """Discard failed output and retry transient errors in fresh workspaces."""
        delay = self.retry_base_delay_sec
        for attempt in range(1, self.max_codex_attempts + 1):
            try:
                return attempt_fn()
            except GeneratorError as exc:
                cancelled = self.tracker is not None and self.tracker.cancelled
                retryable = retryable_codex_error(exc)
                if cancelled or attempt >= self.max_codex_attempts or not retryable:
                    raise
                failed_workspace = getattr(exc, "workspace", None)
                if failed_workspace is not None:
                    shutil.rmtree(failed_workspace, ignore_errors=True)
                sleep_for = min(delay, RETRY_MAX_DELAY_SEC) * random.uniform(0.5, 1.5)
                self._note_retry(
                    state_dir=state_dir,
                    phase=phase,
                    variant_index=variant_index,
                    attempt=attempt,
                    sleep_for=sleep_for,
                    exc=exc,
                )
                if self._sleep_unless_cancelled(sleep_for):
                    raise
                delay *= 2
        raise AssertionError("unreachable")

    def _sleep_unless_cancelled(self, seconds: float) -> bool:
        """Sleep in small slices; return True if the run was cancelled meanwhile."""
        deadline = time.monotonic() + seconds
        while True:
            if self.tracker is not None and self.tracker.cancelled:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(remaining, 2.0))

    def _note_retry(
        self,
        *,
        state_dir: Path,
        phase: str,
        variant_index: int,
        attempt: int,
        sleep_for: float,
        exc: GeneratorError,
    ) -> None:
        """Record the next retry delay and bounded diagnostic in the matching tracker
        job."""
        if self.tracker is None:
            return
        job_id = self.tracker.job_id_for(state_dir, phase, variant_index)
        if job_id is None:
            return
        detail = " ".join(str(exc).split())[:200]
        self.tracker.update_job(
            job_id,
            status="running",
            stage="retrying",
            message=(
                f"[{exc.code}] retry {attempt}/{self.max_codex_attempts - 1} "
                f"in {sleep_for:.0f}s: {detail}"
            ),
        )

    def _create_once(
        self,
        bundle: SkillBundle,
        *,
        task_name: str,
        variant_index: int,
        state_dir: Path,
        axes: AxisPreference,
        workflow: Workflow | None = None,
    ) -> CreationRun:
        """Keep successful output; discard the allocation on every creator failure."""
        workspace = _new_workspace(state_dir, f"create-{_safe_name(bundle.id)}-")
        try:
            _stage_bundle(bundle, workspace / "source")
            if self.project_snapshot is not None:
                stage_project(self.project_snapshot, workspace)
            task_dir = workspace / task_name
            for relative in ("environment", "tests", "solution"):
                (task_dir / relative).mkdir(parents=True, exist_ok=True)
            prompt = creator_prompt(
                bundle=bundle,
                task_name=task_name,
                variant_index=variant_index,
                axes=axes,
                workflow=workflow,
                options=self.generation_options,
            )
            if self.project_snapshot is not None:
                shutil.copytree(
                    self.project_snapshot, task_dir / "environment" / "project"
                )
            transcript_path = workspace / "creator-transcript.jsonl"
            output_path = workspace / "creator-last-message.txt"
            result_path = workspace / "creator-result.json"
            transcript = self._run_codex(
                workspace=workspace,
                prompt=prompt,
                transcript_path=transcript_path,
                output_path=output_path,
                timeout=self.creator_timeout_sec,
                state_dir=state_dir,
                variant_index=variant_index,
            )
            try:
                result_data = _read_control_json(result_path)
                if not isinstance(result_data, dict):
                    raise ContractError("creator result must be an object")
                result = CreatorResult.from_dict(result_data)
            except (OSError, ValueError, ContractError, TypeError) as exc:
                raise GeneratorError("creator_contract_failed", str(exc)) from exc

            if result.status == "created" and not task_dir.is_dir():
                raise GeneratorError(
                    "task_missing",
                    f"creator did not create expected directory {task_name!r}",
                )
            if result.status == "skipped":
                if any(
                    path.is_file() or path.is_symlink() for path in task_dir.rglob("*")
                ):
                    raise GeneratorError(
                        "skip_left_task", "skipped creator result left task files"
                    )
                shutil.rmtree(task_dir, ignore_errors=True)
            return CreationRun(
                workspace=workspace,
                task_dir=task_dir if result.status == "created" else None,
                result=result,
                transcript=transcript,
                prompt=prompt,
            )
        except GeneratorError as exc:
            shutil.rmtree(workspace, ignore_errors=True)
            wrapped = GeneratorError(
                exc.code,
                f"{exc} (diagnostic workspace: {workspace})",
                retry_output=exc.retry_output,
            )
            wrapped.native_diagnostic = exc.native_diagnostic
            # Retain the allocation path for idempotent retry cleanup.
            wrapped.workspace = workspace
            raise wrapped from exc
        except BaseException:
            shutil.rmtree(workspace, ignore_errors=True)
            raise

    def _run_codex(
        self,
        *,
        workspace: Path,
        prompt: str,
        transcript_path: Path,
        output_path: Path,
        timeout: int,
        state_dir: Path,
        variant_index: int,
        phase: str = "creator",
    ) -> str:
        """Apply the global planner and creator semaphore to a native Codex
        invocation."""
        if self._worker_slots is None:
            return self._execute_codex(
                workspace=workspace,
                prompt=prompt,
                transcript_path=transcript_path,
                output_path=output_path,
                timeout=timeout,
                state_dir=state_dir,
                variant_index=variant_index,
                phase=phase,
            )
        with self._worker_slots:
            self._check_cancelled()
            return self._execute_codex(
                workspace=workspace,
                prompt=prompt,
                transcript_path=transcript_path,
                output_path=output_path,
                timeout=timeout,
                state_dir=state_dir,
                variant_index=variant_index,
                phase=phase,
            )

    def _check_cancelled(self) -> None:
        """Refuse execution once the runner or shared tracker is cancelled."""
        if self._cancelled.is_set() or (
            self.tracker is not None and self.tracker.cancelled
        ):
            raise GeneratorError("cancelled", "Codex invocation cancelled")

    def _execute_codex(
        self,
        *,
        workspace: Path,
        prompt: str,
        transcript_path: Path,
        output_path: Path,
        timeout: int,
        state_dir: Path,
        variant_index: int,
        phase: str = "creator",
    ) -> str:
        """Run native Codex in Docker with isolated login state and redacted durable
        streams."""
        self._check_cancelled()
        workspace = workspace.resolve()
        # Container-writable HOME: root hands mounts to the creator but can still write;
        # non-root hosts keep their existing ownership.
        home_dir = workspace / ".codex-home"
        home_dir.mkdir(parents=True, exist_ok=True)
        shared_codex_home = self._ensure_shared_codex_home()
        _prepare_container_mounts(workspace, self.auth_json)
        command = [
            "docker",
            "run",
            *self._creator_network_args(),
            "--rm",
            "--interactive",
            *self._sandbox_container_args(),
            "--mount",
            f"type=bind,src={workspace},dst={workspace}",
            "--mount",
            f"type=bind,src={shared_codex_home},dst={CONTAINER_CODEX_HOME}",
            # Native Codex uses this login; its command policy denies the native home.
            # The probe verifies one denial, not resistance to every sandbox bypass.
            "--mount",
            f"type=bind,src={self.auth_json},dst={CONTAINER_CODEX_HOME / 'auth.json'}",
            "--workdir",
            str(workspace),
            "--env",
            f"HOME={home_dir}",
            "--env",
            f"CODEX_HOME={CONTAINER_CODEX_HOME}",
            self.image,
            "--ask-for-approval",
            "never",
            "--search",
            "exec",
            "--model",
            self.model,
            "--config",
            f'model_reasoning_effort="{self.reasoning_effort}"',
            "--config",
            'service_tier="fast"',
            "--config",
            "features.fast_mode=true",
            *_command_permission_args(),
            "--ephemeral",
            "--skip-git-repo-check",
            "--json",
            "--output-last-message",
            str(output_path),
            "-",
        ]
        durable_stdout = None
        durable_stderr = None
        if self.tracker is not None:
            job_id = self.tracker.job_id_for(state_dir, phase, variant_index)
            if job_id is not None:
                durable_stdout, durable_stderr = self.tracker.log_paths(job_id)

        scrubber = _login_scrubber(self.auth_json)
        transcript_parts: list[str] = []
        stderr_parts: list[str] = []
        try:
            with self._active_lock:
                self._check_cancelled()
                process = subprocess.Popen(
                    command,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                )
                self._active_processes.add(process)
        except OSError as exc:
            raise GeneratorError(
                "docker_execution_failed", scrubber(str(exc))
            ) from None

        stdout_targets = [transcript_path]
        if durable_stdout is not None and durable_stdout != transcript_path:
            stdout_targets.append(durable_stdout)
        stderr_targets = [durable_stderr] if durable_stderr is not None else []
        drain_threads = [
            threading.Thread(
                target=_drain_stream,
                args=(process.stdout, stdout_targets, transcript_parts, scrubber),
                name="skill2env-creator-stdout",
                daemon=True,
            ),
            threading.Thread(
                target=_drain_stream,
                args=(process.stderr, stderr_targets, stderr_parts, scrubber),
                name="skill2env-creator-stderr",
                daemon=True,
            ),
        ]
        for thread in drain_threads:
            thread.start()

        try:
            if process.stdin is not None:
                process.stdin.write(prompt)
                process.stdin.close()
            returncode = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            raise GeneratorError(
                "codex_timeout", f"Codex timed out after {timeout}s"
            ) from exc
        except KeyboardInterrupt:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            raise
        except OSError as exc:
            process.kill()
            process.wait()
            raise GeneratorError(
                "docker_execution_failed", scrubber(str(exc))
            ) from None
        finally:
            for thread in drain_threads:
                thread.join(timeout=5)
            with self._active_lock:
                self._active_processes.discard(process)

        transcript = "".join(transcript_parts)
        stderr = "".join(stderr_parts)
        if returncode != 0:
            completed = subprocess.CompletedProcess(
                command, returncode, transcript, stderr
            )
            failure = _bounded_output(completed, 12000)
            native_output = _native_error_output(completed)
            retry_output = (
                "rate limit" if _RETRYABLE_OUTPUT.search(native_output) else ""
            )
            raise GeneratorError(
                "codex_failed",
                scrubber(failure),
                retry_output=retry_output,
                native_output=native_output,
            )
        if not output_path.is_file():
            raise GeneratorError(
                "codex_output_missing", "Codex produced no final response file"
            )
        return scrubber(transcript)


MAX_AXIS_POOL_COMBOS = 5


def _read_control_json(path: Path, *, max_bytes: int = MAX_CONTROL_BYTES) -> object:
    """Read bounded JSON through a regular, single-link descriptor."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as handle:
        info = os.fstat(handle.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_size > max_bytes
        ):
            raise OSError(
                f"JSON file must be regular, single-link and at most {max_bytes} bytes"
            )
        raw = handle.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise OSError(f"JSON file exceeds {max_bytes} bytes")
    return json.loads(raw)


def _parse_workflows(data: object, *, limit: int) -> list[Workflow]:
    """Bound named workflows; malformed optional plans, assets and axis pools
    default to empty guidance rather than failing the run."""
    raw = data.get("workflows", []) if isinstance(data, dict) else data
    if not isinstance(raw, list):
        return []
    workflows: list[Workflow] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name", "")).strip()
        summary = str(item.get("summary", "")).strip()
        if name and summary:
            workflows.append(
                Workflow(
                    name=name,
                    summary=summary,
                    plan=_parse_plan(item.get("plan")),
                    asset_recommendations=_parse_asset_recommendations(
                        item.get("asset_recommendations")
                    ),
                    axis_pool=_parse_axis_pool(item.get("axis_pool")),
                )
            )
        if len(workflows) >= limit:
            break
    return workflows


def _parse_plan(value: object) -> dict:
    """Preserve nonempty planner keys from an optional advisory plan object."""
    if not isinstance(value, dict):
        return {}
    return {str(key): item for key, item in value.items() if str(key).strip()}


def _parse_asset_recommendations(value: object) -> tuple[AssetRecommendation, ...]:
    """Keep well-shaped planner guidance without validating remote availability."""
    if not isinstance(value, list):
        return ()
    recommendations: list[AssetRecommendation] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        purpose = _nonempty_text(item.get("purpose"))
        kind = _nonempty_text(item.get("kind"))
        composition = _nonempty_text(item.get("composition"))
        fallback = _nonempty_text(item.get("fallback"))
        if not all((purpose, kind, composition, fallback)):
            continue
        recommendations.append(
            AssetRecommendation(
                purpose=purpose,
                kind=kind,
                sources=_parse_asset_sources(item.get("sources")),
                composition=composition,
                fallback=fallback,
            )
        )
    return tuple(recommendations)


def _parse_asset_sources(value: object) -> tuple[AssetSource, ...]:
    """Keep described planner sources that supply a public URL or bundled path."""
    if not isinstance(value, list):
        return ()
    sources: list[AssetSource] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        description = _nonempty_text(item.get("description"))
        url = _nonempty_text(item.get("url"))
        path = _nonempty_text(item.get("path"))
        revision = _nonempty_text(item.get("revision"))
        if description and (url or path):
            sources.append(
                AssetSource(
                    description=description,
                    url=url or None,
                    path=path or None,
                    revision=revision or None,
                )
            )
    return tuple(sources)


def _nonempty_text(value: object) -> str:
    """Normalize an optional planner string, treating malformed values as empty."""
    return value.strip() if isinstance(value, str) and value.strip() else ""


def _parse_axis_pool(value: object) -> tuple:
    """Bound planner archetype combinations and discard malformed optional axis
    labels."""
    if not isinstance(value, list):
        return ()
    combos: list[dict[str, str]] = []
    for item in value:
        if not isinstance(item, dict) or not valid_axis_label(item.get("archetype")):
            continue
        combo = {"archetype": item["archetype"]}
        for key in ("primary_verifier_pattern", "persona"):
            if valid_axis_label(item.get(key)):
                combo[key] = item[key]
        combos.append(combo)
        if len(combos) >= MAX_AXIS_POOL_COMBOS:
            break
    return tuple(combos)


def _login_scrubber(auth: Path) -> Scrubber:
    """Register supplied native login values before diagnostic persistence."""
    scrubber = Scrubber()
    try:
        raw = auth.read_text(encoding="utf-8")
        parsed = json.loads(raw)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise GeneratorError(
            "auth_unreadable", "native login cannot be read for diagnostic masking"
        ) from exc
    if has_credential_shape(raw):
        scrubber.register(raw)

    def register(value: object, sensitive: bool = False) -> None:
        """Find safely maskable credential leaves under sensitive login keys."""
        if isinstance(value, dict):
            for key, child in value.items():
                register(child, sensitive or is_sensitive_key(str(key)))
        elif isinstance(value, list):
            for child in value:
                register(child, sensitive)
        elif sensitive and isinstance(value, str) and has_credential_shape(value):
            scrubber.register(value)

    register(parsed)
    return scrubber


def _drain_stream(
    stream: TextIO | None,
    targets: list[Path | None],
    capture: list[str],
    scrubber: Scrubber | None = None,
) -> None:
    """Persist masked diagnostics while keeping native retry parsing in memory."""
    if stream is None:
        return
    scrubber = scrubber or Scrubber()
    handles = []
    try:
        for path in targets:
            if path is None:
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            handles.append(path.open("a", encoding="utf-8"))
        for line in iter(stream.readline, ""):
            capture.append(line)
            for handle in handles:
                handle.write(scrubber(line))
                handle.flush()
    finally:
        for handle in handles:
            handle.close()
        stream.close()


def _stage_bundle(bundle: SkillBundle, destination: Path) -> None:
    """Stage admitted directory topology and files matching the source digest."""
    destination.mkdir(parents=True, exist_ok=False)
    if bundle.root.is_symlink():
        raise GeneratorError("source_changed", "source root became a directory link")
    root = bundle.root.resolve()

    for relative in bundle.directories:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        descriptor = os.open(root, flags)
        try:
            for part in PurePosixPath(relative).parts:
                child = os.open(part, flags, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = child
        except OSError as exc:
            raise GeneratorError(
                "source_changed", f"bundle directory changed: {relative}"
            ) from exc
        finally:
            os.close(descriptor)
        (destination / relative).mkdir(parents=True, exist_ok=True)

    admitted = {record.path for record in bundle.files}
    for record in bundle.files:
        with _admitted_source_file(root, record) as (handle, source):
            target = destination / record.path
            target.parent.mkdir(parents=True, exist_ok=True)
            if record.link_target is not None:
                if source.relative_to(root).as_posix() not in admitted:
                    raise GeneratorError(
                        "source_changed", "link target is not an admitted file"
                    )
                _stage_internal_symlink(root / record.path, target, root, destination)
            else:
                with target.open("xb") as staged_file:
                    shutil.copyfileobj(handle, staged_file)
                target.chmod(record.mode)
    for record in bundle.files:
        with _admitted_source_file(root, record) as (_, source):
            staged = destination / record.path
            if record.link_target is not None:
                expected = os.path.relpath(
                    destination / source.relative_to(root), start=staged.parent
                )
                if not staged.is_symlink() or os.readlink(staged) != expected:
                    raise GeneratorError("source_changed", "staged source link changed")
            mode = EXECUTABLE_MODE if staged.stat().st_mode & 0o111 else REGULAR_MODE
            with staged.open("rb") as handle:
                digest = hashlib.file_digest(handle, "sha256").hexdigest()
            if digest != record.sha256 or mode != record.mode:
                raise GeneratorError(
                    "source_changed",
                    f"bundle file digest or mode changed: {record.path}",
                )


@contextmanager
def _admitted_source_file(
    root: Path, record: FileRecord
) -> Iterator[tuple[BinaryIO, Path]]:
    """Open and verify one admitted source descriptor, rewound for copying."""
    source_path = root / record.path
    if any(
        parent.is_symlink()
        for parent in source_path.parents
        if parent != root and parent.is_relative_to(root)
    ):
        raise GeneratorError("source_changed", "source parent became a directory link")
    source = source_path.resolve()
    try:
        source.relative_to(root)
    except ValueError as exc:
        raise GeneratorError(
            "source_escape", f"bundle file escaped source root: {record.path}"
        ) from exc
    link_target = os.readlink(source_path) if source_path.is_symlink() else None
    if link_target != record.link_target:
        raise GeneratorError(
            "source_changed", f"bundle file link changed: {record.path}"
        )
    descriptor = os.open(source, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as handle:
        info = os.fstat(handle.fileno())
        mode = EXECUTABLE_MODE if info.st_mode & 0o111 else REGULAR_MODE
        if (
            not stat.S_ISREG(info.st_mode)
            or mode != record.mode
            or info.st_size != record.size
        ):
            raise GeneratorError(
                "source_changed", f"bundle file metadata changed: {record.path}"
            )
        if hashlib.file_digest(handle, "sha256").hexdigest() != record.sha256:
            raise GeneratorError(
                "source_changed", f"bundle file digest changed: {record.path}"
            )
        handle.seek(0)
        yield handle, source


def _stage_internal_symlink(
    source: Path, target: Path, source_root: Path, destination_root: Path
) -> None:
    """Recreate a source link relative to its equivalent admitted staged target."""
    resolved = source.resolve()
    try:
        resolved_relative = resolved.relative_to(source_root)
    except ValueError as exc:
        raise GeneratorError(
            "source_escape", f"bundle symlink escaped source root: {source}"
        ) from exc
    staged_target = destination_root / resolved_relative
    relative_target = os.path.relpath(staged_target, start=target.parent)
    target.symlink_to(relative_target, target_is_directory=resolved.is_dir())


def _new_workspace(state_dir: Path, prefix: str) -> Path:
    """Allocate a unique resolved creator workspace under the private run directory."""
    workspaces = state_dir / "workspaces"
    workspaces.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=prefix, dir=workspaces)).resolve()


def _docker_user_args() -> list[str]:
    """Keep local ownership and avoid root's capability-free uid-map failure."""
    getuid = getattr(os, "getuid", None)
    getgid = getattr(os, "getgid", None)
    if getuid is None or getgid is None:
        return []
    if getuid() == 0:
        return ["--user", f"{ROOT_HOST_CREATOR_UID}:{ROOT_HOST_CREATOR_UID}"]
    return ["--user", f"{getuid()}:{getgid()}"]


def _prepare_container_mounts(*roots: Path) -> None:
    """Give a root host's private mounts to the creator without following links."""
    if getattr(os, "getuid", lambda: -1)() != 0:
        return
    for root in roots:
        os.chown(
            root, ROOT_HOST_CREATOR_UID, ROOT_HOST_CREATOR_UID, follow_symlinks=False
        )
        if root.is_symlink() or not root.is_dir():
            continue
        for directory, dirs, files in os.walk(root, followlinks=False):
            for name in dirs + files:
                os.chown(
                    Path(directory) / name,
                    ROOT_HOST_CREATOR_UID,
                    ROOT_HOST_CREATOR_UID,
                    follow_symlinks=False,
                )


def _safe_name(value: str) -> str:
    """Normalize a skill identifier for private workspace names."""
    cleaned = "".join(char if char.isalnum() or char in "-_" else "-" for char in value)
    cleaned = cleaned.strip("-") or "skill"
    if len(cleaned.encode("utf-8")) > 100:
        cleaned = (
            cleaned.encode("utf-8")[:80].decode("utf-8", errors="ignore")
            + "-"
            + hashlib.sha256(value.encode()).hexdigest()[:16]
        )
    return cleaned


def _native_error_output(result: subprocess.CompletedProcess[str]) -> str:
    """Read bounded stderr and JSON CLI error events, excluding agent and tool items."""
    messages = [(result.stderr or "")[-12000:]]
    for line in (result.stdout or "")[-12000:].splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "error" and isinstance(event.get("message"), str):
            messages.append(event["message"])
        elif event.get("type") == "turn.failed" and isinstance(
            event.get("error"), dict
        ):
            message = event["error"].get("message")
            if isinstance(message, str):
                messages.append(message)
    return "\n".join(messages)[-12000:]


def _safe_native_diagnostic(output: str) -> str:
    """Reduce native error text to fixed labels and a numeric HTTP failure status."""
    output = output[-12000:]
    status = re.search(
        r"\b(?:HTTP(?:/\d(?:\.\d)?)?|status(?: code)?)\s*[:=]?\s*([45]\d\d)\b",
        output,
        re.IGNORECASE,
    )
    fields = [f"http_status={status[1]}"] if status else []
    if re.search(
        r"\bunsupported model\b|\bmodel\b[^\n]{0,80}\bnot supported\b",
        output,
        re.IGNORECASE,
    ):
        fields.append("classification=unsupported_model")
    elif status:
        classification = {
            401: "authentication",
            403: "authorization",
            429: "rate_limit",
        }.get(
            int(status[1]), "server_error" if int(status[1]) >= 500 else "request_error"
        )
        fields.append(f"classification={classification}")
    return " ".join(fields)


def _bounded_output(result: subprocess.CompletedProcess[str], limit: int) -> str:
    """Return a bounded native command diagnostic or its empty-output exit status."""
    value = (result.stdout or "") + (result.stderr or "")
    return value[-limit:] or f"command exited {result.returncode} without output"


def _host_command(
    command: list[str], *, timeout: float
) -> subprocess.CompletedProcess[str]:
    """Run a bounded host command and classify Docker timeout or launch failures."""
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise GeneratorError(
            "docker_timeout",
            f"Docker command timed out after {timeout}s: {command[:3]!r}",
        ) from exc
    except OSError as exc:
        raise GeneratorError("docker_execution_failed", str(exc)) from exc
