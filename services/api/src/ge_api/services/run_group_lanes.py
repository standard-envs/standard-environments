"""Server-owned readiness for benchmark execution lanes (Ticket 161.A).

EXECUTION_LANES is the one row per provider (rule 13, PR 248); API, CLI, web derive."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.jobs import JobSubmissionRefused
from ge_core.adapters.aws_batch_runner import AwsBatchRunner
from ge_core.adapters.factory import Services
from ge_core.adapters.gcp_batch_runner import GcpBatchRunner, preflight_reasons
from ge_core.config import RunnerEnvironment, Settings, StorageBackend
from ge_core.gcp_batch.manifest import CasLocation
from ge_core.harbor.provider_liveness import docker_client_environment
from ge_core.models.sandbox_images import ImagePullPolicy
from ge_core.runner_images import repairable

logger = logging.getLogger(__name__)

_DOCKER_TIMEOUT_SECONDS = 5.0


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
        stdout, stderr = await asyncio.wait_for(
            process.communicate(), timeout=_DOCKER_TIMEOUT_SECONDS
        )
    except OSError as exc:
        raise JobSubmissionRefused(
            "Local Docker is unavailable: cannot start Docker CLI; "
            "reinstall or repair Docker"
        ) from exc
    except TimeoutError as exc:
        process.kill()
        await process.communicate()
        raise JobSubmissionRefused(
            "Local Docker is unavailable: Docker daemon did not respond; start Docker"
        ) from exc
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


async def _awsbatch_reasons(services: Services, session: AsyncSession) -> list[str]:
    reasons = services.settings.awsbatch.missing()
    runner = services.runner_for(RunnerEnvironment.AWSBATCH.value)
    if not reasons and isinstance(runner, AwsBatchRunner):
        reasons.extend(await runner.contract_reasons())
    return reasons


@dataclass(frozen=True, slots=True)
class ExecutionLane:
    provider: str
    label: str
    description: str
    #: `run.parallelism` (explicit waves) is an AWS run-group control (229).
    supports_parallelism: bool
    readiness: Callable[[Services, AsyncSession], Awaitable[list[str]]]
    images: ImagePullPolicy
    #: Most physical executions one group may create; None leaves it to the worker caps.
    slot_ceiling: Callable[[Settings], int | None] = lambda settings: None
    #: False when the lane structurally refuses an unreviewed draft subject
    #: (229d) -- AWS Batch runs `ReviewState.ACCEPTED` tasks only.
    accepts_drafts: bool = True
    #: False while the lane's runner has no grader-only path over a retained
    #: `cas:` output (AwsBatchRunner.submit always starts an agent phase).
    grader_only_regrade: bool = True
    #: True when the lane boots a VM disk a launch may size (`sandbox.disk_gb`, 415).
    sizes_boot_disk: bool = False


EXECUTION_LANES: tuple[ExecutionLane, ...] = (
    ExecutionLane(
        RunnerEnvironment.DOCKER.value,
        "Local Docker",
        "this worker (docker or gke)",
        supports_parallelism=False,
        readiness=_docker_reasons,
        images=ImagePullPolicy("environment_images", "docker_config", "none"),
    ),
    ExecutionLane(
        RunnerEnvironment.GCPBATCH.value,
        "GCP Batch",
        "GCP Batch (private VM pair)",
        supports_parallelism=False,
        readiness=_gcpbatch_reasons,
        images=ImagePullPolicy("environment_images", "gcp_identity", "gcp_identity"),
        sizes_boot_disk=True,
    ),
    ExecutionLane(
        RunnerEnvironment.AWSBATCH.value,
        "AWS Batch",
        "AWS Batch (private host pair)",
        supports_parallelism=True,
        readiness=_awsbatch_reasons,
        images=ImagePullPolicy(
            "environment_images", "aws_phase_wif", "registry_secret"
        ),
        slot_ceiling=lambda settings: settings.awsbatch.max_group_slots,
        accepts_drafts=False,
        grader_only_regrade=False,
    ),
)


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
        return repairable(self.reasons)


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
