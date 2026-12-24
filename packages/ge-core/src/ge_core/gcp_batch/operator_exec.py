"""Own the attached Harbor operator on a single-attempt Batch VM."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import signal
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID

from ge_cli_core import harbor_telemetry_env
from ge_core.bundle import bundle_path
from ge_core.gcp_batch.manifest import (
    SOURCE_PATH_PLACEHOLDER,
    TASK_PATH_SCHEME,
    PhaseManifest,
)
from ge_core.harbor.evidence import LOCAL_EVIDENCE_SUBDIR, LOCAL_JOBS_SUBDIR
from ge_core.harbor.provider_liveness import docker_client_environment
from ge_core.harbor.source_approval import image_digest
from ge_core.models.sandbox_images import CENTRAL_REGISTRY_PLATFORM
from ge_core.pinned_clis import UPDATE_OFF, judge_minimum_env
from ge_core.ports.runner import TeamRegrade
from ge_core.thread_work import joined

if TYPE_CHECKING:
    from ge_core.gcp_batch.runner import HostedTeamImage
    from ge_core.ports.runner import JobSpec
    from ge_core.runner_images import TeamOperatorBinding

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OperatorLaunch:
    """The fixed executable and task for one already-created operator."""

    job_id: UUID
    executable: Path
    task: Path
    binding: TeamOperatorBinding

    def config(self, spec: JobSpec) -> dict[str, Any]:
        """Give the installed entry point one task and no host extension hooks."""
        team = self.binding.descriptor
        installed = self.binding.installed
        grader = isinstance(team, TeamRegrade)
        if (
            spec.job_id != self.job_id
            or spec.team_regrade != grader
            or (not grader and spec.team_execution != team)
        ):
            raise ValueError("operator launch does not match this job")
        config: dict[str, Any] = {
            "job_name": str(self.job_id),
            "jobs_dir": LOCAL_JOBS_SUBDIR,
            "tasks": [{"path": str(self.task)}],
            "environment": {"type": "docker"},
            "n_attempts": 1,
            "n_concurrent_trials": 1,
        }
        if installed:
            config["environment"] = {"import_path": installed.environment}
            config["verifier"] = {"import_path": installed.verifier}
        if isinstance(team, TeamRegrade):
            config["source_jobs"] = spec.harbor_job_config["source_jobs"]
        else:
            # Harbor runs the import path; the live view knows the trial by its name.
            entry = {"import_path": installed.agent} if installed else {}
            config["agents"] = [{"name": team.harness, **entry}]
        return config


def matches_operator(manifest: PhaseManifest, binding: TeamOperatorBinding) -> bool:
    """Match the one admitted trial and keep operator bytes out of image aliases."""
    team = binding.descriptor
    config = manifest.harbor_job_config
    digest = image_digest(binding.operator_image)
    if isinstance(team, TeamRegrade):
        valid = manifest.team_regrade == team and config == {
            "tasks": [{"path": TASK_PATH_SCHEME + team.task_digest}],
            "source_jobs": [
                {"action": "regrade", "type": "local", "path": SOURCE_PATH_PLACEHOLDER}
            ],
        }
    else:
        valid = (
            manifest.team_execution == team
            and not (
                config.keys()
                - {"tasks", "agents", "n_attempts", "debug", "n_concurrent_trials"}
            )
            and config.get("tasks") == [{"path": TASK_PATH_SCHEME + team.task_digest}]
            and config.get("agents") == [{"name": team.harness}]
            and config.get("n_attempts", 1) == 1
            and config.get("n_concurrent_trials", 1) == 1
        )
    return (
        valid
        and manifest.source_build_protocol == 3
        and not manifest.skill_overlay_digests
        and manifest.gateway_channel is None
        and manifest.model_route is None
        and not any(
            ref.endswith("@sha256:" + digest)
            for ref in (*manifest.images, *manifest.images.values())
        )
    )


async def _docker(*args: str) -> str:
    """Drain the CLI without sending its private registry diagnostics to the job."""
    child = await asyncio.create_subprocess_exec(
        "docker",
        *args,
        env=docker_client_environment(),
        start_new_session=True,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        stdout, _ = await child.communicate()
    except BaseException:
        with suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        await joined(asyncio.create_task(child.wait()))
        raise
    if child.returncode:
        raise RuntimeError(f"operator {args[0]} failed")
    return stdout.decode("ascii").strip()


def _label(job_id: UUID) -> str:
    """Scope recovery to this Batch job even if create lost its reply."""
    return f"ge.operator.job={job_id}"


def _private(work: Path, job_id: UUID) -> Path:
    """Keep transient launch material outside both the CAS output and build contexts."""
    return work / f".operator-{job_id}"


async def recover_operator(work: Path, job_id: UUID) -> None:
    """Remove this attempt's stopped or live containers before retiring its inputs."""
    private = _private(work, job_id)
    try:
        ids = await _docker(
            "ps",
            "--all",
            "--quiet",
            "--no-trunc",
            "--filter",
            f"label={_label(job_id)}",
        )
        if ids:
            await _docker("rm", "--force", "--volumes", *ids.splitlines())
    finally:
        if private.is_symlink():
            private.unlink()
        elif private.exists():
            shutil.rmtree(private)


def _mount(source: Path, *, target: str | None = None, readonly: bool = False) -> str:
    """Only the output and evidence directories need writable binds."""
    if not source.is_absolute() or "," in str(source) or source.resolve() != source:
        raise ValueError("unsafe operator mount path")
    return f"type=bind,src={source},dst={target or source}" + (
        ",readonly" if readonly else ""
    )


def _judge_cli_env(judge: str) -> dict[str, str]:
    """Hold a CLI judge to its pinned release. Unset pins are sent empty because the
    operator's verifier replaces the Harbor step that would blank them."""
    from harbor.verifier.verifier import JUDGE_PIN_ENV

    # Review (pre-push), shown invalid: LITELLM_DROP_PARAMS is not missing here. The
    # operator's verifier sets it itself on every judge's environment.
    env = {**dict.fromkeys(sorted(JUDGE_PIN_ENV), ""), **judge_minimum_env(judge)}
    for switch in UPDATE_OFF.values():
        env.update(switch)
    return env


async def _create(
    work: Path,
    binding: TeamOperatorBinding,
    spec: JobSpec,
    image: HostedTeamImage,
) -> OperatorLaunch:
    """Pin the supervisor's executable to the created container ID."""
    from ge_core.adapters.local_runner import LocalHarborRunner
    from ge_core.gcp_batch.manifest import BatchPhase, SecretPayload

    job_id = spec.job_id
    job = work / "runner" / str(job_id)
    task = bundle_path(work / "bundles", binding.descriptor.task_digest)
    private = _private(work, job_id)
    private.mkdir(mode=0o700)
    inputs = private / "inputs"
    inputs.mkdir(mode=0o700)
    roles = spec.team_roles
    if (roles is None) != spec.team_regrade:
        raise ValueError("operator role files do not match phase")
    judge = SecretPayload.for_phase(spec, BatchPhase.GRADER)
    request: dict[str, Any] = {
        "job_id": str(job_id),
        "verifier_images": image.verifier_images,
        "extra_env": spec.extra_env,
        "judge_cli_env": _judge_cli_env(spec.extra_env.get("REWARDKIT_JUDGE", "")),
    }
    if spec.team_regrade:
        request["team_regrade"] = binding.descriptor.model_dump(mode="json")
    else:
        request["team_execution"] = binding.descriptor.model_dump(mode="json")
        request["image_id"] = image.image_id
        if spec.team_contract:
            request["contract"] = json.loads(spec.team_contract)
    write = LocalHarborRunner._write_private_file
    write(inputs / "request.json", json.dumps(request).encode())
    if roles is not None:
        write(inputs / "seats.json", roles.model_dump_json().encode())
    write(inputs / "judge.json", judge.model_dump_json().encode())
    mounts = [
        _mount(task, readonly=True),
        _mount(inputs, target="/run/ge-operator", readonly=True),
        "type=bind,src=/var/run/docker.sock,dst=/var/run/docker.sock,readonly",
    ]
    if spec.team_regrade:
        mounts.append(_mount(work / "source", readonly=True))
    for subdir in (LOCAL_JOBS_SUBDIR, LOCAL_EVIDENCE_SUBDIR):
        target = job / subdir
        target.mkdir(mode=0o700, parents=True, exist_ok=True)
        mounts.append(_mount(target))
    container = await joined(
        asyncio.create_task(
            _docker(
                "create",
                "--interactive",
                "--pull=never",
                "--platform",
                CENTRAL_REGISTRY_PLATFORM,
                "--label",
                _label(job_id),
                "--read-only",
                "--tmpfs",
                "/tmp:rw,nosuid,nodev",
                "--log-driver=none",
                # The image's `harbor run` inherits nothing from this machine.
                *(f"--env={k}={v}" for k, v in harbor_telemetry_env().items()),
                "--workdir",
                str(job),
                *(arg for mount in mounts for arg in ("--mount", mount)),
                binding.operator_image,
            )
        )
    )
    if not re.fullmatch("[0-9a-f]{64}", container):
        raise RuntimeError("invalid operator container ID")
    # The supervisor supplies 'run -c <pipe>'. Attached Docker proxies INT/TERM
    # and returns the container's exit status. Only the pipe crosses on stdin.
    executable = private / "attach"
    write(
        executable,
        (
            "#!/bin/sh\n"
            f"exec docker start --attach --interactive {container} "
            '< "$3" >/dev/null 2>&1\n'
        ).encode(),
    )
    executable.chmod(0o700)
    return OperatorLaunch(job_id, executable, task, binding)


@asynccontextmanager
async def operator_container(
    work: Path,
    binding: TeamOperatorBinding,
    spec: JobSpec,
    image: HostedTeamImage,
) -> AsyncIterator[OperatorLaunch]:
    """Recover even a partially created container, preserving a primary failure."""
    completed = False
    try:
        yield await _create(work, binding, spec, image)
        completed = True
    finally:
        try:
            await joined(asyncio.create_task(recover_operator(work, spec.job_id)))
        except Exception:
            if completed:
                raise
            logger.exception("operator cleanup failed during error handling")


async def pull_operator(binding: TeamOperatorBinding) -> None:
    """Fetch the installed operator separately from the public staging map."""
    await _docker(
        "pull",
        "--quiet",
        "--platform",
        CENTRAL_REGISTRY_PLATFORM,
        binding.operator_image,
    )
