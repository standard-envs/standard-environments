"""233c-2: execute runner-image builds, outside the Harbor job-claim/lease path.

One pending row is claimed per tick and run to completion in-process; the
digest-keyed partial unique index (migration `83da9f2883d8`) is what keeps two
workers from ever running the same build twice.
"""

from __future__ import annotations

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.runner_image_builds import (
    claim_next_pending_build,
    record_build_failed,
    record_build_succeeded,
)
from ge_core.adapters.aws_batch_runner import AwsBatchRunner
from ge_core.adapters.factory import Services
from ge_core.adapters.gcp_batch_runner import GcpBatchRunner
from ge_core.config import RunnerEnvironment
from ge_core.runner_image_build import RUNNER_IMAGE_BUILD_EXECUTORS

logger = logging.getLogger(__name__)


def _bust_contract_caches(services: Services) -> None:
    """A successful build must flip readiness without a worker restart."""
    for environment in (
        RunnerEnvironment.GCPBATCH.value,
        RunnerEnvironment.AWSBATCH.value,
    ):
        runner = services.runner_for(environment)
        if isinstance(runner, (GcpBatchRunner, AwsBatchRunner)):
            runner.reset_contract_cache()


async def poll_runner_image_builds(session: AsyncSession, services: Services) -> int:
    """Claim and run at most one pending build. Returns 1 if a row was
    touched, 0 otherwise -- matches the other simple per-tick maintenance
    steps in `JobService.tick()`."""
    build = await claim_next_pending_build(session)
    if build is None:
        return 0
    await session.commit()
    logger.info(
        "runner image build started: digest=%s executor=%s id=%s",
        build.contract_digest,
        build.executor,
        build.id,
    )
    executor = RUNNER_IMAGE_BUILD_EXECUTORS.get(build.executor)
    if executor is None:
        await record_build_failed(
            session,
            build,
            error=f"unknown runner image build executor: {build.executor}",
        )
        await session.commit()
        logger.info("runner image build failed: id=%s unknown executor", build.id)
        return 1
    try:
        outcome = await executor.build(build.contract_digest, services.settings)
    except Exception as exc:  # never let a bad build crash the tick loop
        await record_build_failed(session, build, error=f"{type(exc).__name__}: {exc}")
        await session.commit()
        logger.info("runner image build failed: id=%s %s", build.id, exc)
        return 1
    if outcome.error is not None:
        await record_build_failed(
            session,
            build,
            error=outcome.error,
            argv=outcome.argv,
            env_keys=outcome.env_keys,
        )
        await session.commit()
        logger.info("runner image build failed: id=%s %s", build.id, outcome.error)
        return 1
    assert outcome.pushed_digest is not None
    await record_build_succeeded(
        session,
        build,
        pushed_digest=outcome.pushed_digest,
        argv=outcome.argv,
        env_keys=outcome.env_keys,
    )
    await session.commit()
    _bust_contract_caches(services)
    logger.info(
        "runner image build finished: id=%s pushed=%s", build.id, outcome.pushed_digest
    )
    return 1


__all__ = ["poll_runner_image_builds"]
