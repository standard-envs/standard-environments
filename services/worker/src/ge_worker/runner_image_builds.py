"""233c-2: run one pending runner-image build per tick, outside the Harbor
job-claim path; the digest-keyed partial unique index prevents duplicate builds."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Sequence
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import RunnerImageBuild
from ge_api.services.runner_image_builds import (
    claim_next_pending_build,
    record_build_failed,
    record_build_succeeded,
    refresh_heartbeat,
    sweep_stale_running_builds,
)
from ge_core.adapters.aws_batch_runner import AwsBatchRunner
from ge_core.adapters.factory import Services
from ge_core.adapters.gcp_batch_runner import GcpBatchRunner
from ge_core.config import RunnerEnvironment
from ge_core.runner_image_build import RUNNER_IMAGE_BUILD_EXECUTORS

logger = logging.getLogger(__name__)

#: 233c-2 review finding 2: a running build's heartbeat must land comfortably
#: inside this window (four heartbeat intervals) before it is swept as lost.
RUNNER_IMAGE_BUILD_LEASE_SECONDS = 120.0
_HEARTBEAT_INTERVAL_SECONDS = 30.0


def _bust_contract_caches(services: Services) -> None:
    """A successful build must flip readiness without a worker restart."""
    for environment in (
        RunnerEnvironment.GCPBATCH.value,
        RunnerEnvironment.AWSBATCH.value,
    ):
        runner = services.runner_for(environment)
        if isinstance(runner, (GcpBatchRunner, AwsBatchRunner)):
            runner.reset_contract_cache()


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


async def _heartbeat_loop(
    sessionmaker: async_sessionmaker[AsyncSession], build_id: UUID
) -> None:
    """Proves the worker is still alive; cancelled once the build finishes."""
    while True:
        await asyncio.sleep(_HEARTBEAT_INTERVAL_SECONDS)
        try:
            async with sessionmaker() as session:
                await refresh_heartbeat(session, build_id)
        except Exception as exc:  # round 2: one DB blip must not end the lease
            logger.warning("runner image build %s heartbeat failed: %s", build_id, exc)


async def _run_runner_image_build(
    sessionmaker: async_sessionmaker[AsyncSession],
    build_id: UUID,
    services: Services,
) -> None:
    """Runs to completion on its own session -- the tick loop never awaits this."""
    heartbeat = asyncio.create_task(_heartbeat_loop(sessionmaker, build_id))
    try:
        await _build_and_record(sessionmaker, build_id, services)
    finally:
        heartbeat.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat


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
        digest, executor_name = build.contract_digest, build.executor
    executor = RUNNER_IMAGE_BUILD_EXECUTORS.get(executor_name)
    if executor is None:
        await _record_failure(
            sessionmaker,
            build_id,
            f"unknown runner image build executor: {executor_name}",
        )
        return
    try:
        outcome = await executor.build(digest, services.settings)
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
    async with sessionmaker() as session:
        build = await session.get(RunnerImageBuild, build_id)
        if build is None:
            return
        recorded = await record_build_succeeded(
            session,
            build,
            pushed_digest=outcome.pushed_digest,
            argv=outcome.argv,
            env_keys=outcome.env_keys,
        )
        await session.commit()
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
    async with sessionmaker() as session:
        build = await session.get(RunnerImageBuild, build_id)
        if build is None:
            return
        await record_build_failed(
            session, build, error=error, argv=argv, env_keys=env_keys
        )
        await session.commit()
    logger.info("runner image build failed: id=%s %s", build_id, error)


__all__ = ["RUNNER_IMAGE_BUILD_LEASE_SECONDS", "advance_runner_image_builds"]
