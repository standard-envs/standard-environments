"""Server-owned readiness for benchmark execution lanes (Ticket 161.A).

EXECUTION_LANES is the one row per provider (rule 13, PR 248); API, CLI, web derive."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_core.config import RunnerEnvironment, StorageBackend
from ge_core.gcp_batch.manifest import GRADED_IN_PLACE, CasLocation
from ge_core.harbor.provider_liveness import docker_client_environment
from ge_core.lanes import RUNNER_IMAGE_LANES
from ge_core.models.sandbox_images import ImagePullPolicy
from ge_core.process_logging import info_line
from ge_core.runner_code import release_runs_teams
from ge_core.runner_images import repairable

# Every API test's conftest loads this module, and jobs, db.tables and the adapters
# package cost ~2 s to import, so only the functions that use them do (STA-749).
if TYPE_CHECKING:
    from ge_core.adapters.factory import Services

#: The contract-check line reaches the log under the API's WARNING root, as
#: sandbox's stage lines do.
_stage_line = info_line(f"{__name__}.stage")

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
    from ge_api.services.jobs import JobSubmissionRefused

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
    from ge_api.services.jobs import JobSubmissionRefused

    if services.runner_for(RunnerEnvironment.DOCKER.value) is None:
        raise JobSubmissionRefused(
            "Local Docker is unavailable: no worker serves Docker jobs"
        )
    await require_local_docker()


async def _docker_reasons(services: Services, session: AsyncSession) -> list[str]:
    """The docker lane's refusal as a reason, or none when it can run."""
    from ge_api.services.jobs import JobSubmissionRefused

    del session
    try:
        await require_docker_lane(services)
    except JobSubmissionRefused as exc:
        return [str(exc)]
    return []


async def _gcpbatch_reasons(services: Services, session: AsyncSession) -> list[str]:
    """Return configuration refusals or the completed check for the selected policy."""
    from ge_api.db.tables import RunnerContractCheck, RunnerPreparationPolicy
    from ge_core.adapters.gcp_batch_runner import GcpBatchRunner, preflight_reasons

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
    runner = services.runner_for(RunnerEnvironment.GCPBATCH.value)
    if reasons or not isinstance(runner, GcpBatchRunner):
        return reasons
    check, policy = RunnerContractCheck, RunnerPreparationPolicy
    verdict = (
        await session.execute(
            sa.select(check.reason)
            .join(
                policy,
                sa.and_(
                    policy.deployment == check.deployment,
                    policy.environment == check.environment,
                    policy.preparation_identity == check.preparation_identity,
                    policy.updated_at == check.policy_updated_at,
                ),
            )
            .where(
                check.deployment == settings.deployment,
                check.environment == RunnerEnvironment.GCPBATCH.value,
                check.checked_at.is_not(None),
                policy.configured_reference == runner.runner_image_reference,
            )
        )
    ).one_or_none()
    if verdict is None:
        return ["not ready: no check recorded"]
    reason = verdict[0]
    return [reason] if reason is not None else []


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
    #: True when a launch may pick STANDARD or SPOT (`sandbox.provisioning_model`).
    takes_provisioning_model: bool = False
    #: Read at request time: every lane runs teams once the release has their package.
    supports_team_harness: bool = False
    #: True when a run gets a machine of its own, which a version's start.sh controls.
    supports_start_sh: bool = False
    #: Sandbox kwargs admission derives per task, so a group's children may differ.
    per_task_kwargs: frozenset[str] = frozenset({"images", "resources"})


EXECUTION_LANES: tuple[ExecutionLane, ...] = (
    ExecutionLane(
        RunnerEnvironment.DOCKER.value,
        "Local Docker",
        "this worker (docker or gke)",
        readiness=_docker_reasons,
        images=ImagePullPolicy("environment_images", "docker_config", "none"),
        per_task_kwargs=frozenset({"images", "resources", "source_build_images"}),
    ),
    ExecutionLane(
        RunnerEnvironment.GCPBATCH.value,
        "GCP Batch",
        "GCP Batch (private VM pair)",
        readiness=_gcpbatch_reasons,
        images=ImagePullPolicy("environment_images", "gcp_identity", "gcp_identity"),
        sizes_boot_disk=True,
        takes_provisioning_model=True,
        supports_start_sh=True,
        # Each task's own task.toml decides whether its one phase grades in place
        # and which GPUs its VMs take; every child boots its own VMs.
        per_task_kwargs=frozenset(
            {"images", "resources", "gpus", GRADED_IN_PLACE, "host_kernel_min"}
        ),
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
    try:
        reasons = await lane.readiness(services, session)
    finally:
        _stage_line.info(
            "lane preflight stage=contract_check context=%s elapsed_ms=%d",
            lane.provider,
            round((time.monotonic() - started) * 1000),
        )
    return [] if LaneStatus(lane, reasons).can_prepare else reasons


def lane_providers() -> tuple[str, ...]:
    return tuple(lane.provider for lane in EXECUTION_LANES)


def _configured_lanes() -> tuple[ExecutionLane, ...]:
    """Apply the same release to discovery and admission."""
    if not release_runs_teams():
        return EXECUTION_LANES
    return tuple(replace(lane, supports_team_harness=True) for lane in EXECUTION_LANES)


def team_lane_refusal(provider: str) -> str | None:
    """Why a team launch cannot use this lane; one with no row runs no team."""
    if any(
        lane.provider == provider and lane.supports_team_harness
        for lane in _configured_lanes()
    ):
        return None
    return f"the {provider} lane cannot run team lineups yet"


def start_sh_lane_refusal(provider: str | None) -> str | None:
    """Why a version that starts its own agents cannot use this lane."""
    able = [lane.provider for lane in EXECUTION_LANES if lane.supports_start_sh]
    return None if provider in able else f"start.sh runs on {', '.join(able)} only"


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
        for lane in _configured_lanes()
    ]
