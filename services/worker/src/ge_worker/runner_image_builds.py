"""233c-2: run one pending runner-image build per tick, outside the Harbor
job-claim path; the digest-keyed partial unique index prevents duplicate builds."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Sequence
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import RunnerImageBuild
from ge_api.services.run_group_lanes import (
    CONTRACT_REASON_PREFIX,
    lane_readiness,
    requires_runner_rebuild,
)
from ge_api.services.runner_image_builds import (
    claim_next_pending_build,
    ensure_detected_runner_build,
    record_build_failed,
    record_build_succeeded,
    record_published_image,
    refresh_heartbeat,
    sweep_stale_running_builds,
)
from ge_core.adapters.aws_batch_runner import AwsBatchRunner
from ge_core.adapters.factory import Services
from ge_core.adapters.gcp_batch_runner import GcpBatchRunner
from ge_core.config import RunnerEnvironment
from ge_core.runner_contract import worker_runner_contract_digest
from ge_core.runner_image_build import RUNNER_IMAGE_BUILD_EXECUTORS

logger = logging.getLogger(__name__)

#: 233c-2 review finding 2: a running build's heartbeat must land comfortably
#: inside this window (four heartbeat intervals) before it is swept as lost.
RUNNER_IMAGE_BUILD_LEASE_SECONDS = 120.0
_HEARTBEAT_INTERVAL_SECONDS = 30.0
_HEARTBEAT_MAX_FAILURES = 3  # 90 s of failures, still inside the 120 s lease
_PERSIST_ATTEMPTS = 3
_PERSIST_BACKOFF_SECONDS = 1.0


def _bust_contract_caches(services: Services) -> None:
    """A successful build must flip readiness without a worker restart."""
    for environment in (
        RunnerEnvironment.GCPBATCH.value,
        RunnerEnvironment.AWSBATCH.value,
    ):
        runner = services.runner_for(environment)
        if isinstance(runner, (GcpBatchRunner, AwsBatchRunner)):
            runner.reset_contract_cache()


async def reconcile_runner_images(session: AsyncSession, services: Services) -> int:
    """Adopt builds and detect incompatible images without waiting for a run.

    426: with `runner_image_beast_build_enabled` off, CI is the publisher --
    no worker-initiated build is ever queued here; the live compatible image
    is recorded instead so stamped jobs can claim."""
    digest = await asyncio.to_thread(worker_runner_contract_digest)
    if digest is None:
        return 0
    if not services.settings.runner_image_beast_build_enabled:
        return await _record_ci_published_images(session, services, digest)
    touched = 0
    for status in await lane_readiness(services, session):
        if not requires_runner_rebuild(status.reasons):
            continue
        build = await ensure_detected_runner_build(
            session,
            contract_digest=digest,
            provider=status.lane.provider,
            executor=services.settings.runner_image_build_executor,
        )
        touched += int(build is not None)
    await session.commit()
    return touched


_IMAGE_LANES = ("gcpbatch", "awsbatch")


def _live_image_references(runner: object) -> list[str]:
    """The image reference(s) a runner last resolved: one for GCP; for AWS,
    whose readiness probe records none, each region's digest-pinned image."""
    info = getattr(runner, "runner_image_info", None)
    if isinstance(info, dict) and isinstance(info.get("digest"), str):
        return [info["digest"]]
    regions = getattr(runner, "regions", None)
    if isinstance(regions, dict):
        return sorted(
            {
                image
                for region in regions.values()
                if isinstance(image := getattr(region, "runner_image", None), str)
            }
        )
    return []


async def _record_ci_published_images(
    session: AsyncSession, services: Services, digest: str
) -> int:
    touched = 0
    for status in await lane_readiness(services, session):
        if status.lane.provider not in _IMAGE_LANES or any(
            reason.startswith(CONTRACT_REASON_PREFIX) for reason in status.reasons
        ):
            continue
        runner_for = getattr(services, "runner_for", None)
        runner = runner_for(status.lane.provider) if runner_for is not None else None
        for reference in _live_image_references(runner):
            if await record_published_image(
                session,
                contract_digest=digest,
                provider=status.lane.provider,
                pushed_digest=reference,
            ):
                touched += 1
    if touched:
        await session.commit()
    return touched


async def advance_runner_image_builds(
    session: AsyncSession,
    sessionmaker: async_sessionmaker[AsyncSession],
    services: Services,
    *,
    executors: Sequence[str],
    current_task: asyncio.Task[None] | None,
) -> tuple[int, asyncio.Task[None] | None]:
    """233c-2 review finding 1: never awaits the build itself -- launches it
    as a background task and returns immediately, one build at a time."""
    touched = await sweep_stale_running_builds(
        session, lease_seconds=RUNNER_IMAGE_BUILD_LEASE_SECONDS
    )
    if touched:
        await session.commit()
    if current_task is not None and not current_task.done():
        return touched, current_task
    if not services.settings.runner_image_beast_build_enabled:
        return touched, None  # 426: CI-managed; a queued row is never claimed here
    build = await claim_next_pending_build(session, executors=executors)
    if build is None:
        await session.rollback()  # round 3 #3: release the claim's advisory lock now
        return touched, None
    await session.commit()
    logger.info(
        "runner image build started: digest=%s executor=%s id=%s",
        build.contract_digest,
        build.executor,
        build.id,
    )
    task = asyncio.create_task(
        _run_runner_image_build(sessionmaker, build.id, services)
    )
    return touched + 1, task


class HeartbeatLost(RuntimeError):
    """Raised after `_HEARTBEAT_MAX_FAILURES` consecutive heartbeat failures."""


async def _heartbeat_loop(
    sessionmaker: async_sessionmaker[AsyncSession], build_id: UUID
) -> None:
    """Proves the worker is still alive; gives up (round 4) before the lease
    would expire so the build is stopped rather than swept mid-publish."""
    failures = 0
    while True:
        await asyncio.sleep(_HEARTBEAT_INTERVAL_SECONDS)
        try:
            async with sessionmaker() as session:
                await refresh_heartbeat(session, build_id)
            failures = 0
        except Exception as exc:  # one DB blip must not end the lease (round 2)
            failures += 1
            logger.warning("runner image build %s heartbeat failed: %s", build_id, exc)
            if failures >= _HEARTBEAT_MAX_FAILURES:
                raise HeartbeatLost(
                    f"{failures} consecutive heartbeat failures"
                ) from exc


async def _run_runner_image_build(
    sessionmaker: async_sessionmaker[AsyncSession],
    build_id: UUID,
    services: Services,
) -> None:
    """Build and heartbeat race: a lost heartbeat cancels the build (round 4)
    and the terminal write is retried while the heartbeat still runs."""
    heartbeat = asyncio.create_task(_heartbeat_loop(sessionmaker, build_id))
    work = asyncio.create_task(_build_and_record(sessionmaker, build_id, services))
    try:
        done, _ = await asyncio.wait(
            {work, heartbeat}, return_when=asyncio.FIRST_COMPLETED
        )
        if work in done:
            work.result()
            return
        work.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await work
        error = f"heartbeat lost: {heartbeat.exception()}"
        logger.error("runner image build %s stopped: %s", build_id, error)
        await _record_failure(sessionmaker, build_id, error)
    finally:
        heartbeat.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await heartbeat


async def _persist(
    sessionmaker: async_sessionmaker[AsyncSession],
    build_id: UUID,
    apply: Callable[[AsyncSession, RunnerImageBuild], Awaitable[bool]],
) -> bool | None:
    """Fenced terminal write with bounded retries on a fresh session each time
    (round 4); None when the row is gone."""
    delay = _PERSIST_BACKOFF_SECONDS
    for attempt in range(1, _PERSIST_ATTEMPTS + 1):
        try:
            async with sessionmaker() as session:
                build = await session.get(RunnerImageBuild, build_id)
                if build is None:
                    return None
                recorded = await apply(session, build)
                await session.commit()
                return recorded
        except Exception as exc:
            if attempt == _PERSIST_ATTEMPTS:
                raise
            logger.warning(
                "runner image build %s terminal write failed (attempt %d): %s",
                build_id,
                attempt,
                exc,
            )
            await asyncio.sleep(delay)
            delay *= 2
    return None


async def _build_and_record(
    sessionmaker: async_sessionmaker[AsyncSession],
    build_id: UUID,
    services: Services,
) -> None:
    """Round 3 #4: read the inputs, close the session, build with no connection
    held, then fence and record on a fresh session."""
    async with sessionmaker() as session:
        build = await session.get(RunnerImageBuild, build_id)
        if build is None:
            return
        digest, executor_name, provider = (
            build.contract_digest,
            build.executor,
            build.provider,
        )
    executor = RUNNER_IMAGE_BUILD_EXECUTORS.get(executor_name)
    if executor is None:
        await _record_failure(
            sessionmaker,
            build_id,
            f"unknown runner image build executor: {executor_name}",
        )
        return
    try:
        outcome = await executor.build(digest, services.settings, provider)
    except Exception as exc:  # never let a bad build crash the background task
        await _record_failure(sessionmaker, build_id, f"{type(exc).__name__}: {exc}")
        return
    if outcome.error is not None:
        await _record_failure(
            sessionmaker,
            build_id,
            outcome.error,
            argv=outcome.argv,
            env_keys=outcome.env_keys,
        )
        return
    assert outcome.pushed_digest is not None
    pushed = outcome.pushed_digest

    async def _succeed(session: AsyncSession, build: RunnerImageBuild) -> bool:
        return await record_build_succeeded(
            session,
            build,
            pushed_digest=pushed,
            argv=outcome.argv,
            env_keys=outcome.env_keys,
        )

    recorded = await _persist(sessionmaker, build_id, _succeed)
    if not recorded:  # swept as lost meanwhile: a replacement owns the digest now
        logger.warning(
            "runner image build %s finished after its lease expired", build_id
        )
        return
    _bust_contract_caches(services)
    logger.info(
        "runner image build finished: id=%s pushed=%s", build_id, outcome.pushed_digest
    )


async def _record_failure(
    sessionmaker: async_sessionmaker[AsyncSession],
    build_id: UUID,
    error: str,
    *,
    argv: list[str] | None = None,
    env_keys: list[str] | None = None,
) -> None:
    async def _fail(session: AsyncSession, build: RunnerImageBuild) -> bool:
        return await record_build_failed(
            session, build, error=error, argv=argv, env_keys=env_keys
        )

    await _persist(sessionmaker, build_id, _fail)
    logger.info("runner image build failed: id=%s %s", build_id, error)


__all__ = ["RUNNER_IMAGE_BUILD_LEASE_SECONDS", "advance_runner_image_builds"]
