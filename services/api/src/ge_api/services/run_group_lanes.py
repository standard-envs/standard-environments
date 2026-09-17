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
from ge_api.services.runner_image_builds import (
    build_status_note,
    latest_succeeded_build,
    latest_succeeded_finished_at,
)
from ge_core.adapters.aws_batch_runner import AwsBatchRunner
from ge_core.adapters.factory import Services
from ge_core.adapters.gcp_batch_runner import GcpBatchRunner, preflight_reasons
from ge_core.config import RunnerEnvironment, Settings, StorageBackend
from ge_core.gcp_batch.manifest import CasLocation
from ge_core.harbor.provider_liveness import docker_client_environment
from ge_core.models.sandbox_images import ImagePullPolicy
from ge_core.runner_contract import worker_runner_contract_digest
from ge_core.runner_image_build import runner_image_reference, valid_build_reference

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


#: 233c-2b: public so the launch-path hook (`run_groups.create_run_group`) can
#: tell a behind-contract reason apart from every other refusal, without a
#: second copy of the literal string.
CONTRACT_REASON_PREFIX = "runner_image_behind_contract"


def requires_runner_rebuild(reasons: list[str]) -> bool:
    """Only image incompatibility may defer launch through the rebuild queue."""
    return bool(reasons) and all(r.startswith(CONTRACT_REASON_PREFIX) for r in reasons)


#: 426: appended when CI, not a worker-initiated build, is expected to fix
#: a behind-contract lane -- names the missing publish instead of a rebuild.
_CI_MANAGED_NOTE = (
    " (CI publishes this image on merge to main when its inputs change; "
    "no automatic rebuild is queued)"
)


async def _annotate_contract_reason(
    session: AsyncSession, reason: str, services: Services, provider: str = "gcpbatch"
) -> str:
    """233c-2 review adjustment 1: append rebuild-in-progress/last-failed
    news from `runner_image_builds` to the readiness reason -- read-only,
    fails open like the rest of readiness by leaving the reason unchanged."""
    if not reason.startswith(CONTRACT_REASON_PREFIX):
        return reason
    if not services.settings.runner_image_beast_build_enabled:
        return reason + _CI_MANAGED_NOTE
    digest = await asyncio.to_thread(worker_runner_contract_digest)
    if digest is None:
        return reason
    try:
        note = await build_status_note(session, digest, provider)
    except Exception as exc:  # review finding 8: a DB error must not 500 readiness
        logger.warning(
            "runner image build status note failed: %s: %s", type(exc).__name__, exc
        )
        return reason
    return reason if note is None else reason + note


async def _docker_reasons(services: Services, session: AsyncSession) -> list[str]:
    del session
    try:
        await require_docker_lane(services)
    except JobSubmissionRefused as exc:
        return [str(exc)]
    return []


async def _reset_if_rebuilt(
    runner: GcpBatchRunner | AwsBatchRunner,
    session: AsyncSession,
    services: Services | None = None,
    provider: str = "gcpbatch",
) -> None:
    """The API process never sees the worker's cache bust: when the newest
    succeeded build differs from the one last applied here, reset (round 3/4)."""
    # 426: in CI-managed mode GCP's configured tag stays authoritative -- a
    # recorded build only clears the cached verdict; AWS still adopts its digest.
    tag_authoritative = (
        provider == "gcpbatch"
        and services is not None
        and not services.settings.runner_image_beast_build_enabled
    )
    try:
        digest = await asyncio.to_thread(worker_runner_contract_digest)
        if digest is None:
            return
        finished = await latest_succeeded_finished_at(session, digest, provider)
        if services is not None and not tag_authoritative:
            build = await latest_succeeded_build(session, digest, provider)
            if (
                build is not None
                and build.pushed_digest
                and build.finished_at != runner.contract_cache_marker
            ):
                if not valid_build_reference(
                    build.pushed_digest,
                    runner_image_reference(services.settings, provider),
                ):
                    raise ValueError(
                        "stored runner build has an invalid or foreign image reference"
                    )
                runner.adopt_runner_image(build.pushed_digest)
                runner.contract_cache_marker = build.finished_at
            return
    except Exception as exc:  # readiness must not 500 on this lookup
        logger.warning("rebuild lookup failed: %s: %s", type(exc).__name__, exc)
        return
    # Equality, not ordering: clock skew between worker and API cannot hide a build.
    if finished is not None and finished != runner.contract_cache_marker:
        runner.reset_contract_cache()
        runner.contract_cache_marker = finished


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
    if not reasons and isinstance(runner, GcpBatchRunner):
        await _reset_if_rebuilt(runner, session, services, "gcpbatch")
    if (
        not reasons
        and isinstance(runner, GcpBatchRunner)
        and (reason := await runner.contract_reason()) is not None
    ):
        reasons.append(await _annotate_contract_reason(session, reason, services))
    return reasons


async def _awsbatch_reasons(services: Services, session: AsyncSession) -> list[str]:
    reasons = services.settings.awsbatch.missing()
    runner = services.runner_for(RunnerEnvironment.AWSBATCH.value)
    if not reasons and isinstance(runner, AwsBatchRunner):
        await _reset_if_rebuilt(runner, session, services, "awsbatch")
        reasons.extend(
            [
                await _annotate_contract_reason(session, reason, services, "awsbatch")
                for reason in await runner.contract_reasons()
            ]
        )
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
    def rebuild_required(self) -> bool:
        return requires_runner_rebuild(self.reasons)

    @property
    def ready(self) -> bool:
        return not self.reasons


async def lane_readiness(services: Services, session: AsyncSession) -> list[LaneStatus]:
    """Every registered lane with the reasons it cannot run right now."""
    return [
        LaneStatus(lane, await lane.readiness(services, session))
        for lane in EXECUTION_LANES
    ]
