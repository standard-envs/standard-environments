"""Server-owned readiness for benchmark execution lanes (Ticket 161.A).

EXECUTION_LANES is the one row per provider (rule 13, PR 248); API, CLI, web derive."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.jobs import JobSubmissionRefused
from ge_core.adapters.factory import Services
from ge_core.adapters.gcp_batch_runner import GcpBatchRunner, preflight_reasons
from ge_core.config import Ec2Settings, RunnerEnvironment, StorageBackend
from ge_core.gcp_batch.manifest import CasLocation
from ge_core.harbor.provider_liveness import docker_client_environment
from ge_core.lanes import RUNNER_IMAGE_LANES
from ge_core.models.sandbox_images import ImagePullPolicy
from ge_core.runner_images import repairable

logger = logging.getLogger(__name__)

_DOCKER_TIMEOUT_SECONDS = 5.0
_DOCKER_REAP_SECONDS = 1.0


async def _stop_probe(process: asyncio.subprocess.Process) -> None:
    """Kill a probe that has not exited and wait, briefly, for it to go."""
    if process.returncode is not None:
        return
    process.kill()
    # Bounded: wait() also needs the pipes closed, and a child may hold them open.
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(process.wait(), timeout=_DOCKER_REAP_SECONDS)


async def require_local_docker() -> None:
    """Refuse unless the configured Docker client can reach its daemon."""
    environment = docker_client_environment()
    executable = shutil.which("docker", path=environment.get("PATH", os.defpath))
    if executable is None:
        raise JobSubmissionRefused(
            "Local Docker is unavailable: Docker CLI is not installed; "
            "install and start Docker"
        )
    try:
        process = await asyncio.create_subprocess_exec(
            executable,
            "info",
            "--format",
            "{{json .ServerVersion}}",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=environment,
        )
    except OSError as exc:
        raise JobSubmissionRefused(
            "Local Docker is unavailable: cannot start Docker CLI; "
            "reinstall or repair Docker"
        ) from exc
    try:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(), timeout=_DOCKER_TIMEOUT_SECONDS
        )
    # TimeoutError is an OSError, so the deadline is caught before it.
    except TimeoutError as exc:
        raise JobSubmissionRefused(
            "Local Docker is unavailable: Docker daemon did not respond; start Docker"
        ) from exc
    except OSError as exc:
        # The CLI started, so this is an I/O failure mid-probe, not a missing CLI.
        raise JobSubmissionRefused(
            "Local Docker is unavailable: lost the Docker CLI while it checked "
            "the daemon; try again"
        ) from exc
    finally:
        # A timeout, a failed read and a cancelled request all leave through here.
        await _stop_probe(process)
    if process.returncode != 0 or not stdout.strip():
        detail = stderr.decode(errors="replace").strip().splitlines()
        suffix = f" ({detail[-1][:160]})" if detail else ""
        raise JobSubmissionRefused(
            "Local Docker is unavailable: Docker daemon is not running or reachable; "
            f"start Docker{suffix}"
        )


async def require_docker_lane(services: Services) -> None:
    """The docker lane needs a worker serving it and a reachable daemon."""
    if services.runner_for(RunnerEnvironment.DOCKER.value) is None:
        raise JobSubmissionRefused(
            "Local Docker is unavailable: no worker serves Docker jobs"
        )
    await require_local_docker()


async def _docker_reasons(services: Services, session: AsyncSession) -> list[str]:
    del session
    try:
        await require_docker_lane(services)
    except JobSubmissionRefused as exc:
        return [str(exc)]
    return []


async def _gcpbatch_reasons(services: Services, session: AsyncSession) -> list[str]:
    settings = services.settings
    task_cas = (
        CasLocation(bucket=settings.storage.bucket, project=settings.storage.project)
        if settings.storage.backend is StorageBackend.GCS
        and settings.storage.bucket
        and settings.storage.project
        else None
    )
    reasons = preflight_reasons(
        settings.gcpbatch,
        task_cas=task_cas,
        environment_kwargs={
            "project_id": settings.gcpbatch.project,
            "region": settings.gcpbatch.region,
        },
    )
    # 233c: skip the live contract check when settings already refuse the
    # lane -- a readiness poll must not add a registry call to a dead lane.
    runner = services.runner_for(RunnerEnvironment.GCPBATCH.value)
    if (
        not reasons
        and isinstance(runner, GcpBatchRunner)
        and (reason := await runner.contract_reason()) is not None
    ):
        reasons.append(reason)
    return reasons


_EC2_READINESS_SECONDS = 10.0


async def _ec2_reasons(services: Services, session: AsyncSession) -> list[str]:
    """Why the EC2 lane cannot run now: settings, a worker, then the SSH admission."""
    del session
    settings = services.settings.ec2
    if missing := settings.missing():
        return [f"EC2 lane is not configured: set {', '.join(missing)}"]
    if services.runner_for(RunnerEnvironment.EC2.value) is None:
        return ["no worker serves EC2 jobs"]
    global _ec2_probe
    probe = _ec2_probe
    # Overlapping polls share the probe in flight; a finished one is never reused.
    if (
        probe is None
        or probe.done()
        or probe.get_loop() is not asyncio.get_running_loop()
    ):
        probe = _ec2_probe = asyncio.ensure_future(_ec2_admission(settings))
    return list(await asyncio.shield(probe))


#: The EC2 SSH-admission probe in flight, if any (a single flight, not a cache).
_ec2_probe: asyncio.Future[list[str]] | None = None


async def _ec2_admission(settings: Ec2Settings) -> list[str]:
    """One bounded STS + DescribeSecurityGroups check of this host's SSH admission."""
    from ge_core import aws_federation
    from ge_core.adapters import ec2_lane

    # `wait_for` cannot stop the thread, so every AWS call in it is bounded too.
    bounded = aws_federation.bounded_config()
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(
                ec2_lane.ssh_admission_reasons,
                settings,
                lambda: aws_federation.session(settings, sts_config=bounded),
                client_config=bounded,
            ),
            timeout=_EC2_READINESS_SECONDS,
        )
    except TimeoutError:
        return ["AWS did not answer the EC2 readiness check in time"]


@dataclass(frozen=True, slots=True)
class ExecutionLane:
    provider: str
    label: str
    description: str
    readiness: Callable[[Services, AsyncSession], Awaitable[list[str]]]
    images: ImagePullPolicy
    #: False when the lane structurally refuses an unreviewed draft subject (229d).
    accepts_drafts: bool = True
    #: True when the lane boots a VM disk a launch may size (`sandbox.disk_gb`, 415).
    sizes_boot_disk: bool = False
    #: Sandbox kwargs admission derives per task, so a group's children may differ.
    per_task_kwargs: frozenset[str] = frozenset({"images", "resources"})


EXECUTION_LANES: tuple[ExecutionLane, ...] = (
    ExecutionLane(
        RunnerEnvironment.DOCKER.value,
        "Local Docker",
        "this worker (docker or gke)",
        readiness=_docker_reasons,
        images=ImagePullPolicy("environment_images", "docker_config", "none"),
    ),
    ExecutionLane(
        RunnerEnvironment.GCPBATCH.value,
        "GCP Batch",
        "GCP Batch (private VM pair)",
        readiness=_gcpbatch_reasons,
        images=ImagePullPolicy("environment_images", "gcp_identity", "gcp_identity"),
        sizes_boot_disk=True,
    ),
    ExecutionLane(
        RunnerEnvironment.EC2.value,
        "AWS EC2",
        "AWS EC2 (a fresh VM per trial environment)",
        readiness=_ec2_reasons,
        images=ImagePullPolicy("environment_images", "registry_puller", "none"),
        # Each task is sized onto its own instance row and disk (`_ec2_sandbox`).
        per_task_kwargs=frozenset({"images", "resources", "machine_type", "disk_gb"}),
    ),
)


async def remote_lane_reasons(
    provider: str, services: Services, session: AsyncSession
) -> list[str]:
    """Submission refusals exclude image repairs that the worker can prepare."""
    # gke has no lane row: the docker runner serves it and it reports no readiness.
    if provider == RunnerEnvironment.DOCKER.value or provider not in lane_providers():
        return []
    lane = lane_for(provider)
    started = time.monotonic()
    reasons = await lane.readiness(services, session)
    logger.info(
        "lane preflight stage=contract_check context=%s elapsed_ms=%d",
        lane.provider,
        round((time.monotonic() - started) * 1000),
    )
    return [] if LaneStatus(lane, reasons).can_prepare else reasons


def lane_providers() -> tuple[str, ...]:
    return tuple(lane.provider for lane in EXECUTION_LANES)


def lane_for(provider: str) -> ExecutionLane:
    for lane in EXECUTION_LANES:
        if lane.provider == provider:
            return lane
    raise KeyError(provider)


@dataclass(frozen=True, slots=True)
class LaneStatus:
    lane: ExecutionLane
    reasons: list[str]

    @property
    def ready(self) -> bool:
        return not self.reasons

    @property
    def can_prepare(self) -> bool:
        """Only runner-image refusals allow the worker's preparation hold."""
        return self.lane.provider in RUNNER_IMAGE_LANES and repairable(self.reasons)


async def lane_readiness(services: Services, session: AsyncSession) -> list[LaneStatus]:
    """Every registered lane with the reasons it cannot run right now."""
    return [
        LaneStatus(
            lane,
            [refusal]
            if (refusal := services.settings.runner.lane_refusal(lane.provider))
            else await lane.readiness(services, session),
        )
        for lane in EXECUTION_LANES
    ]
